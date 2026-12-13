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


def capture() -> Target:
    """Grab the text to correct from the focused field of the frontmost app."""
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
        if _is_secure(element):
            raise TextAccessError(f"{name}: password field, skipped")
        selected = _ax_get(element, AS.kAXSelectedTextAttribute)
        if isinstance(selected, str) and selected.strip():
            return Target(pid, element, str(selected), whole_field=False, app_name=name)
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
