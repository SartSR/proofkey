"""Read the focused text field of any app and replace its text.

Strategy (chosen for reach and safety, not elegance):
- READ via the Accessibility API (AXUIElement): selected text if any, otherwise
  the whole field value. Non-destructive and tells us if it is a password field.
  Electron apps (Slack, Teams, VS Code...) only expose their AX tree after the
  AXManualAccessibility attribute is set, so we set it when the focus is missing.
- If AX cannot reach a focused element at all, fall back to the clipboard:
  Cmd+C (or Cmd+A, Cmd+C) and read the pasteboard.
- WRITE always by pasting (Cmd+V). Setting AXValue directly bypasses web apps'
  input events (React editors in Teams/Slack ignore it) and breaks Undo; a paste
  is handled by every app like user input and can be undone with Cmd+Z.
- The user's clipboard is saved and restored. Our temporary content is marked
  transient/concealed so clipboard managers ignore it.
- Before pasting we re-check the app and the text: if the user switched apps or
  kept typing while the model was working, nothing is replaced.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Any

import ApplicationServices as AS
import Quartz
from AppKit import NSPasteboard, NSPasteboardItem, NSPasteboardTypeString, NSWorkspace
from Foundation import NSData

KEY_A, KEY_C, KEY_V = 0, 8, 9
OBJECT_REPLACEMENT_CHAR = "￼"  # embedded mention/image/attachment in rich text
_TRANSIENT_TYPES = ("org.nspasteboard.TransientType", "org.nspasteboard.ConcealedType")
_MODIFIER_MASK = (
    Quartz.kCGEventFlagMaskCommand
    | Quartz.kCGEventFlagMaskAlternate
    | Quartz.kCGEventFlagMaskControl
    | Quartz.kCGEventFlagMaskShift
)
_SECURE_ROLES = {"AXSecureTextField"}
# Terminals and code editors: they expose whole scrollbacks or source files
# (hosts, keys, tokens) as a text area, and pasting there can run commands or
# corrupt code. Never read or write in them.
_EXCLUDED_BUNDLES = {
    "com.apple.Terminal": "Terminal",
    "com.googlecode.iterm2": "iTerm2",
    "com.microsoft.VSCode": "VS Code",
    "com.microsoft.VSCodeInsiders": "VS Code Insiders",
}
# Clipboard flavours that mean the copied content holds more than plain text;
# re-pasting plain text over it would drop the images.
_MEDIA_TYPES = {"public.png", "public.tiff", "public.jpeg", "public.heic", "public.image", "public.file-url"}
_HTML_TYPE = "public.html"


class TextAccessError(Exception):
    """Expected, user-facing failure (shown in the menu bar, nothing was changed)."""


@dataclass
class Target:
    pid: int
    element: Any | None  # AXUIElement, or None when only the clipboard worked
    text: str
    whole_field: bool  # True: replace the whole field; False: only the selection
    app_name: str = ""
    marker_start: int | None = None
    copied_selection: bool = False

    @property
    def via(self) -> str:
        return "AX" if self.element is not None else "clipboard"

    @property
    def mode(self) -> str:
        return "whole field" if self.whole_field else "selection"


# ------------------------------------------------------------------ permissions


def is_trusted(prompt: bool = False) -> bool:
    """Accessibility permission (needed for AX reads and synthetic key presses)."""
    return bool(AS.AXIsProcessTrustedWithOptions({AS.kAXTrustedCheckOptionPrompt: prompt}))


# ------------------------------------------------------------------------- AX


def _ax_get(element: Any, attribute: str) -> Any:
    err, value = AS.AXUIElementCopyAttributeValue(element, attribute, None)
    return value if err == AS.kAXErrorSuccess else None


def _ax_parameter(element: Any, attribute: str, argument: Any) -> Any:
    err, value = AS.AXUIElementCopyParameterizedAttributeValue(element, attribute, argument, None)
    return value if err == AS.kAXErrorSuccess else None


def _marker_text(element: Any) -> tuple[str, int] | None:
    """Read the focused editor and its starting index through AX text markers."""
    if _ax_get(element, "AXSelectedTextMarkerRange") is None:
        return None
    span = _ax_parameter(element, "AXTextMarkerRangeForUIElement", element)
    if span is None:
        return None
    start = AS.AXTextMarkerRangeCopyStartMarker(span)
    index = _ax_parameter(element, "AXIndexForTextMarker", start)
    if index is None or index < 0:
        return None
    text = _ax_parameter(element, "AXStringForTextMarkerRange", span)
    if isinstance(text, str) and text.strip():
        return str(text), int(index)
    return None


def _frontmost_pid() -> int:
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return int(app.processIdentifier()) if app else -1


def _frontmost_name() -> str:
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return str(app.localizedName() or "") if app else ""


def _frontmost_bundle_id() -> str:
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return str(app.bundleIdentifier() or "") if app else ""


def _focused_element(pid: int) -> Any | None:
    app = AS.AXUIElementCreateApplication(pid)
    element = _ax_get(app, AS.kAXFocusedUIElementAttribute)
    if element is None:
        # Electron/Chromium apps build their AX tree only on request.
        AS.AXUIElementSetAttributeValue(app, "AXManualAccessibility", True)
        time.sleep(0.1)
        element = _ax_get(app, AS.kAXFocusedUIElementAttribute)
    return element


def _is_secure(element: Any) -> bool:
    role = _ax_get(element, AS.kAXRoleAttribute)
    subrole = _ax_get(element, AS.kAXSubroleAttribute)
    return role in _SECURE_ROLES or subrole in _SECURE_ROLES


# ------------------------------------------------------------------- keyboard


def _wait_modifiers_released(timeout: float = 2.0) -> None:
    """The user may still hold the hotkey modifiers; they would corrupt Cmd+V."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not Quartz.CGEventSourceFlagsState(Quartz.kCGEventSourceStateHIDSystemState) & _MODIFIER_MASK:
            return
        time.sleep(0.02)


def _press_cmd(keycode: int) -> None:
    source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
    for down in (True, False):
        event = Quartz.CGEventCreateKeyboardEvent(source, keycode, down)
        Quartz.CGEventSetFlags(event, Quartz.kCGEventFlagMaskCommand)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
        time.sleep(0.01)


# ------------------------------------------------------------------ clipboard


class _Clipboard:
    def __init__(self) -> None:
        self.pb = NSPasteboard.generalPasteboard()
        self._saved: list[list[tuple[str, Any]]] = []
        self._our_change_count: int | None = None
        self.copied_media = False  # last copy_selection() held images/files

    def save(self) -> None:
        self._saved = []
        for item in self.pb.pasteboardItems() or []:
            entry = []
            for type_ in item.types():
                data = item.dataForType_(type_)
                if data is not None:
                    entry.append((type_, data))
            self._saved.append(entry)

    def restore(self) -> None:
        # Do not clobber something the user copied while we were working.
        if self._our_change_count is not None and self.pb.changeCount() != self._our_change_count:
            return
        self.pb.clearContents()
        items = []
        for entry in self._saved:
            item = NSPasteboardItem.alloc().init()
            for type_, data in entry:
                item.setData_forType_(data, type_)
            items.append(item)
        if items:
            self.pb.writeObjects_(items)

    def put_text(self, text: str) -> None:
        self.pb.declareTypes_owner_([NSPasteboardTypeString, *_TRANSIENT_TYPES], None)
        self.pb.setString_forType_(text, NSPasteboardTypeString)
        for type_ in _TRANSIENT_TYPES:
            self.pb.setData_forType_(NSData.data(), type_)
        self._our_change_count = self.pb.changeCount()

    def copy_selection(self, timeout: float = 0.5) -> str | None:
        before = self.pb.changeCount()
        _press_cmd(KEY_C)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.pb.changeCount() != before:
                self._our_change_count = self.pb.changeCount()
                self.copied_media = self._has_media()
                return self.pb.stringForType_(NSPasteboardTypeString)
            time.sleep(0.02)
        return None  # nothing was selected

    def _has_media(self) -> bool:
        types = {str(t) for t in (self.pb.types() or [])}
        if types & _MEDIA_TYPES:
            return True
        html = self.pb.stringForType_(_HTML_TYPE) if _HTML_TYPE in types else None
        return bool(html) and "<img" in str(html).lower()


# ---------------------------------------------------------------------- public


def capture(*, for_underlines: bool = False, hotkey_field: tuple | None = None,
            selection_only: bool = False) -> Target:
    """Grab the text to correct from the focused field of the frontmost app."""
    if not for_underlines:
        _wait_modifiers_released()
    pid = _frontmost_pid()
    name = _frontmost_name()
    if pid <= 0 or pid == os.getpid():
        raise TextAccessError("No target app in focus")
    excluded = _EXCLUDED_BUNDLES.get(_frontmost_bundle_id())
    if excluded:
        raise TextAccessError(f"{excluded}: excluded app (terminal or code editor), nothing read")

    element = _focused_element(pid)
    if element is not None:
        if for_underlines and hotkey_field == (pid, element):
            raise TextAccessError(f"{name}: hotkey only for this field")
        if _is_secure(element):
            raise TextAccessError(f"{name}: password field, skipped")
        if for_underlines:
            value = _ax_get(element, AS.kAXValueAttribute)
            if isinstance(value, str) and value.strip():
                return Target(pid, element, str(value), whole_field=True, app_name=name)
            if _frontmost_bundle_id() == "com.apple.mail":
                content = _marker_text(element)
                if content is not None:
                    text, start = content
                    return Target(pid, element, text, whole_field=True, app_name=name, marker_start=start)
            raise TextAccessError(f"{name}: no accessible text to underline")
        selected = _selected_text(element) if selection_only else _ax_get(element, AS.kAXSelectedTextAttribute)
        if isinstance(selected, str) and selected.strip():
            return Target(pid, element, str(selected), whole_field=False, app_name=name)
        if selection_only:
            if name == "Slack" and _frontmost_pid() == pid and _focused_element(pid) == element:
                selected = _copy_word_selection()
                if selected:
                    return Target(pid, element, selected, whole_field=False, app_name=name, copied_selection=True)
            raise TextAccessError("Select a word to translate")
        value = _ax_get(element, AS.kAXValueAttribute)
        if isinstance(value, str):
            if not value.strip():
                # WebKit editors (Mail's message body) report "" for AXValue and
                # no AXSelectedText even when they hold text: ask via Cmd+C. A
                # truly empty field copies nothing and fails with "no text found".
                return _capture_via_clipboard(pid, name)
            if OBJECT_REPLACEMENT_CHAR in value:
                # Re-pasting plain text would destroy mentions/images in rich editors.
                raise TextAccessError(f"{name}: field has mentions/attachments, select the text to fix")
            return Target(pid, element, str(value), whole_field=True, app_name=name)
        # Focus is on something that is not a text field (a button, a list...):
        # Cmd+A there could select files or a whole page, so do not fall back.
        role = _ax_get(element, AS.kAXRoleAttribute)
        raise TextAccessError(f"{name}: focused element ({role}) is not a text field")

    if selection_only:
        raise TextAccessError("No accessible selection to translate")
    if for_underlines:
        raise TextAccessError(f"{name}: no accessible field to underline")
    return _capture_via_clipboard(pid, name)


def _capture_via_clipboard(pid: int, name: str) -> Target:
    clipboard = _Clipboard()
    clipboard.save()
    try:
        text = clipboard.copy_selection()
        whole = False
        if not text:
            _press_cmd(KEY_A)
            time.sleep(0.05)
            text = clipboard.copy_selection()
            whole = True
    finally:
        clipboard.restore()
    if clipboard.copied_media:
        # The plain-text flavour shows an image as a caption ("image"); pasting
        # the corrected text back would replace the picture with that word.
        raise TextAccessError(f"{name}: text contains images, select only the text to fix")
    if not text or not text.strip():
        raise TextAccessError(f"{name}: no text found in the focused field")
    return Target(pid, None, text, whole_field=whole, app_name=name)


def _current_text(target: Target) -> Any:
    attr = AS.kAXValueAttribute if target.whole_field else AS.kAXSelectedTextAttribute
    return _ax_get(target.element, attr)


def apply(target: Target, new_text: str) -> None:
    """Replace the captured text with `new_text` by pasting it."""
    _wait_modifiers_released()
    if _frontmost_pid() != target.pid:
        raise TextAccessError("You switched apps: nothing replaced")
    if target.element is not None and _current_text(target) != target.text:
        raise TextAccessError("Text changed while checking: nothing replaced")

    clipboard = _Clipboard()
    clipboard.save()
    try:
        if target.whole_field:
            _press_cmd(KEY_A)
            time.sleep(0.05)
        clipboard.put_text(new_text)
        _press_cmd(KEY_V)
        _wait_paste_consumed(target)
    finally:
        clipboard.restore()


def _wait_paste_consumed(target: Target, timeout: float = 2.0) -> None:
    """Restoring the clipboard too early would paste the OLD clipboard content.

    With AX we wait until the field actually changed; without AX a fixed delay
    is the best we can do.
    """
    if target.element is None:
        time.sleep(0.5)
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _current_text(target) != target.text:
            time.sleep(0.05)
            return
        time.sleep(0.03)


# ----------------------------------------------------------- notice placement

Rect = tuple[float, float, float, float]  # x, y, width, height
_AX_POINT, _AX_SIZE, _AX_RECT = (getattr(AS, n, d) for n, d in (
    ("kAXValueCGPointType", 1), ("kAXValueCGSizeType", 2), ("kAXValueCGRectType", 3)))


def hud_anchor() -> tuple[Rect | None, str]:
    """Where to show a notice, best first: text caret, field, window, else the mouse.

    Returns a rect in AX screen coordinates (origin top-left of the primary
    screen) and its kind: "caret" | "field" | "window" | "mouse" (rect None).
    Read-only AX queries; call off the main thread.
    """
    try:
        pid = _frontmost_pid()
        if pid <= 0 or pid == os.getpid():
            return None, "mouse"
        app = AS.AXUIElementCreateApplication(pid)
        element = _ax_get(app, AS.kAXFocusedUIElementAttribute)
        if element is None:
            # Some Electron apps answer the system-wide query but not the app one.
            element = _ax_get(AS.AXUIElementCreateSystemWide(), AS.kAXFocusedUIElementAttribute)
            if element is not None and _element_pid(element) != pid:
                element = None
        if element is not None:
            text_range = _ax_get(element, "AXSelectedTextRange")
            if text_range is not None:
                err, bounds = AS.AXUIElementCopyParameterizedAttributeValue(
                    element, "AXBoundsForRange", text_range, None)
                rect = _ax_numbers(bounds, _AX_RECT, 4) if err == AS.kAXErrorSuccess else None
                if _usable(rect, allow_zero_width=True):
                    return tuple(rect), "caret"
            rect = _ax_frame(element)
            if _usable(rect):
                return tuple(rect), "field"
        rect = _ax_frame(_ax_get(app, "AXFocusedWindow"))
        if _usable(rect):
            return tuple(rect), "window"
    except Exception:  # placement is cosmetic: never fail the notice because of it
        pass
    return None, "mouse"


def _copy_word_selection() -> str | None:
    clipboard = _Clipboard()
    clipboard.save()
    try:
        text = clipboard.copy_selection()
        if text and text.strip() and not clipboard.copied_media:
            return str(text)
    finally:
        clipboard.restore()
    return None


def _selected_text(element: Any) -> str | None:
    text = _ax_get(element, AS.kAXSelectedTextAttribute)
    if isinstance(text, str) and text.strip():
        return text
    span = _ax_get(element, "AXSelectedTextMarkerRange")
    if span is not None:
        return _ax_parameter(element, "AXStringForTextMarkerRange", span)
    return None


def translation_anchor(target: Target) -> tuple[Rect, str]:
    element = target.element
    if _frontmost_pid() != target.pid or _focused_element(target.pid) != element or _is_secure(element):
        raise TextAccessError("Focused field changed while translating")
    selected = _selected_text(element)
    if not selected and target.copied_selection:
        selected = _copy_word_selection()
    if selected != target.text:
        raise TextAccessError("Selection changed while translating")
    frame = _ax_frame(element)
    for attribute, query in (("AXSelectedTextRange", "AXBoundsForRange"),
                             ("AXSelectedTextMarkerRange", "AXBoundsForTextMarkerRange")):
        span = _ax_get(element, attribute)
        if span is None:
            continue
        bounds = _ax_parameter(element, query, span)
        rect = _ax_numbers(bounds, _AX_RECT, 4)
        if _usable(rect) and rect[2] <= rect[3] * len(target.text.strip()):
            if not _usable(frame) or (rect[2] < frame[2] - 2 and _visible_word_rect(bounds, frame, None, query)):
                return tuple(rect), "selection"
    if _usable(frame):
        return frame, "field"
    raise TextAccessError("No screen position available for the selection or field")


def _element_pid(element: Any) -> int:
    err, pid = AS.AXUIElementGetPid(element, None)
    return int(pid) if err == AS.kAXErrorSuccess else -1


def _ax_frame(element: Any) -> Rect | None:
    if element is None:
        return None
    position = _ax_numbers(_ax_get(element, "AXPosition"), _AX_POINT, 2)
    size = _ax_numbers(_ax_get(element, "AXSize"), _AX_SIZE, 2)
    return (*position, *size) if position and size else None


def _ax_numbers(value: Any, ax_type: int, count: int) -> list[float] | None:
    """Unpack an AXValue (CGPoint/CGSize/CGRect) into a flat list of floats."""
    if value is None:
        return None
    try:
        ok, data = AS.AXValueGetValue(value, ax_type, None)
        if ok:
            flat = _flatten(data)
            if len(flat) == count:
                return flat
    except Exception:
        pass
    # Fallback: the CF description, e.g. "{value = x:10.0 y:20.0 w:30.0 h:40.0 ...}".
    found = re.findall(r"\b[xywh]:(-?\d+(?:\.\d+)?)", str(value))
    return [float(n) for n in found] if len(found) == count else None


def _flatten(data: Any) -> list[float]:
    if hasattr(data, "origin") and hasattr(data, "size"):
        return [*_flatten(data.origin), *_flatten(data.size)]
    if hasattr(data, "x") and hasattr(data, "y"):
        return [float(data.x), float(data.y)]
    if hasattr(data, "width") and hasattr(data, "height"):
        return [float(data.width), float(data.height)]
    if isinstance(data, (tuple, list)):
        return [n for part in data for n in _flatten(part)]
    return [float(data)]


def _usable(rect: Any, allow_zero_width: bool = False) -> bool:
    if not rect:
        return False
    x, y, w, h = rect
    if x == 0 and y == 0 and w == 0 and h == 0:
        return False  # "unknown" in many apps
    return h > 0 and (w > 0 or allow_zero_width)  # a caret is 0 wide


def underline_rects(target: Target, ranges: list[tuple[int, int]], details: set[str] | None = None) -> list[Rect]:
    """Screen bounds for visible misspellings in the original, still-focused field."""
    if _frontmost_pid() != target.pid or _focused_element(target.pid) != target.element:
        if details is not None:
            details.add("focused element changed")
        return []
    if target.marker_start is not None:
        if _marker_text(target.element) != (target.text, target.marker_start):
            return []
    elif _current_text(target) != target.text:
        if details is not None:
            details.add("field text changed")
        return []
    frame = _ax_frame(target.element)
    if not _usable(frame):
        if details is not None:
            details.add("field frame unavailable")
        return []
    slack_ranges = []
    rects = []
    for location, length in ranges:
        if target.marker_start is None:
            value = AS.AXValueCreate(AS.kAXValueCFRangeType, (location, length))
            bounds = _ax_parameter(target.element, "AXBoundsForRange", value)
            rect = _visible_word_rect(bounds, frame, details, "AXBoundsForRange")
            if rect and target.app_name == "Slack":
                def caret_bounds(index):
                    caret = AS.AXValueCreate(AS.kAXValueCFRangeType, (index, 0))
                    return _ax_parameter(target.element, "AXBoundsForRange", caret)

                rect = _slack_word_geometry(rect, frame, length, caret_bounds, location, location + length, details)
            if rect:
                rects.append(rect)
            elif target.app_name == "Slack":
                slack_ranges.append((location, length))
            continue
        index = target.marker_start + location
        start = _ax_parameter(target.element, "AXTextMarkerForIndex", index)
        end = _ax_parameter(target.element, "AXTextMarkerForIndex", index + length)
        if start is None or end is None:
            if details is not None:
                details.add("AXTextMarkerForIndex unavailable")
            continue
        span = AS.AXTextMarkerRangeCreate(None, start, end)
        word = target.text.encode("utf-16-le")[2 * location:2 * (location + length)]
        if _ax_parameter(target.element, "AXStringForTextMarkerRange", span) != word.decode("utf-16-le"):
            if details is not None:
                details.add("marker word mismatch")
            continue
        bounds = _ax_parameter(target.element, "AXBoundsForTextMarkerRange", span)
        rect = _visible_word_rect(bounds, frame, details, "AXBoundsForTextMarkerRange")
        if rect:
            rects.append(rect)
    if slack_ranges:
        rects.extend(_slack_word_rects(target, slack_ranges, frame, details))
    return rects


def _slack_word_rects(target: Target, ranges: list[tuple[int, int]], frame: Rect,
                      details: set[str] | None) -> list[Rect]:
    """Navigate from the editor's own marker. Chromium indices can refer to the document."""
    element = target.element
    field = _ax_parameter(element, "AXTextMarkerRangeForUIElement", element)
    if field is None:
        if details is not None:
            details.add("AXTextMarkerRangeForUIElement unavailable")
        return []
    origin = AS.AXTextMarkerRangeCopyStartMarker(field)
    cursor = origin
    text = target.text.replace("\u00a0", " ").encode("utf-16-le")
    words = {pos + size: text[2 * pos:2 * (pos + size)] for pos, size in ranges}
    last = max(words)
    offset = 0
    rects = []
    while offset < last:
        cursor = _ax_parameter(element, "AXNextWordEndTextMarkerForTextMarker", cursor)
        if cursor is None:
            break
        prefix_span = AS.AXTextMarkerRangeCreate(None, origin, cursor)
        prefix = _ax_parameter(element, "AXStringForTextMarkerRange", prefix_span)
        if not isinstance(prefix, str):
            break
        raw = prefix.replace("\u00a0", " ").encode("utf-16-le")
        end = len(raw) // 2
        if end <= offset or not text.startswith(raw):
            break
        offset = end
        if end not in words:
            continue
        start = _ax_parameter(element, "AXPreviousWordStartTextMarkerForTextMarker", cursor)
        if start is None:
            continue
        span = AS.AXTextMarkerRangeCreate(None, start, cursor)
        if _ax_parameter(element, "AXStringForTextMarkerRange", span) != words[end].decode("utf-16-le"):
            continue
        bounds = _ax_parameter(element, "AXBoundsForTextMarkerRange", span)
        rect = _visible_word_rect(bounds, frame, details, "AXBoundsForTextMarkerRange")
        if rect:
            def caret_bounds(marker):
                caret = AS.AXTextMarkerRangeCreate(None, marker, marker)
                return _ax_parameter(element, "AXBoundsForTextMarkerRange", caret)

            rect = _slack_word_geometry(rect, frame, len(words[end]) // 2, caret_bounds, start, cursor, details)
        if rect:
            rects.append(rect)
    if not rects and details is not None:
        details.add("no matching visible field-relative word range")
    return rects


def _slack_word_geometry(rect, frame, length, caret_bounds, start, end, details) -> Rect | None:
    """Chromium may return the entire editor or line for a short word."""
    _, _, width, height = rect
    if width < frame[2] - 2 and width <= height * length:
        return rect
    # Ask for the two insertion points without moving the actual cursor.
    first = _ax_numbers(caret_bounds(start), _AX_RECT, 4)
    last = _ax_numbers(caret_bounds(end), _AX_RECT, 4)
    if _usable(first, allow_zero_width=True) and _usable(last, allow_zero_width=True):
        x1, y1, w1, h1 = first
        x2, y2, w2, h2 = last
        low, high = sorted((x1, x2))
        if (w1 <= 2 and w2 <= 2 and abs(y1 - y2) <= 1 and abs(h1 - h2) <= 1
                and 0 < high - low <= h1 * length and frame[0] <= low < high <= frame[0] + frame[2]
                and frame[1] <= y1 and y1 + h1 <= frame[1] + frame[3]):
            return low, y1, high - low, h1
    if details is not None:
        details.add("word bounds too wide; no precise caret bounds")
    return None


def _visible_word_rect(bounds: Any, frame: Rect, details: set[str] | None, attribute: str) -> Rect | None:
    rect = _ax_numbers(bounds, _AX_RECT, 4)
    if _usable(rect):
        x, y, width, height = frame
        left, top, w, h = rect
        if x <= left and left + w <= x + width and y <= top and top + h <= y + height:
            return tuple(rect)
        if details is not None:
            details.add(f"{attribute} outside field")
    elif details is not None:
        details.add(f"{attribute} empty or unavailable")
    return None


def caret_offset(target: Target) -> int | None:
    """Insertion point in UTF-16 units, only for a collapsed selection."""
    if target.marker_start is not None:
        span = _ax_get(target.element, "AXSelectedTextMarkerRange")
        if span is None or _ax_parameter(target.element, "AXLengthForTextMarkerRange", span) != 0:
            return None
        marker = AS.AXTextMarkerRangeCopyStartMarker(span)
        index = _ax_parameter(target.element, "AXIndexForTextMarker", marker)
        if index is not None and 0 <= index - target.marker_start <= len(target.text.encode("utf-16-le")) // 2:
            return int(index - target.marker_start)
        return None
    value = _ax_get(target.element, "AXSelectedTextRange")
    if value is not None:
        ok, selected = AS.AXValueGetValue(value, AS.kAXValueCFRangeType, None)
        if ok:
            location, length = selected
            if length == 0:
                return location
    return None
