"""Small floating notice next to the mouse pointer (HUD).

Why: the menu bar icon is easy to miss (it can hide behind the notch), and we
never draw inside the app being edited. A borderless non-activating panel shows
the message without taking focus from that app, ignores clicks and hides itself.
Unlike system notifications it needs no .app bundle and no permission.

AppKit: call show() on the main thread only.
"""

from __future__ import annotations

import time
from typing import Any

from AppKit import (
    NSAppearance,
    NSAppearanceNameDarkAqua,
    NSBackingStoreBuffered,
    NSColor,
    NSEvent,
    NSFont,
    NSPanel,
    NSScreen,
    NSStatusWindowLevel,
    NSTextField,
    NSVisualEffectBlendingModeBehindWindow,
    NSVisualEffectMaterialHUDWindow,
    NSVisualEffectStateActive,
    NSVisualEffectView,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowCollectionBehaviorStationary,
    NSWindowStyleMaskBorderless,
    NSWindowStyleMaskNonactivatingPanel,
)
from Foundation import NSMakePoint, NSMakeRect, NSPointInRect
from PyObjCTools import AppHelper

SHOW_SECONDS = 3.0
_PADDING_X, _PADDING_Y = 14, 9
_MAX_TEXT_WIDTH = 420
_GAP = 6  # distance between the notice and what it points at
# Mouse fallback: up and to the right of the pointer tip (the arrow points
# down-right, so the notice sits just above it without covering it).
_POINTER_DX, _POINTER_DY = 8, 6
_WINDOW_BOTTOM_INSET = 8  # just below a compose box at the window bottom, not over its text


class Hud:
    def __init__(self) -> None:
        self._panel: Any | None = None
        self._generation = 0  # a newer message must not be hidden by an older timer

    def show(self, message: str, anchor: tuple | None = None, kind: str = "mouse",
             seconds: float = SHOW_SECONDS) -> None:
        """anchor: (x, y, w, h) in AX coordinates from text_access.hud_anchor()."""
        label = NSTextField.wrappingLabelWithString_(message)
        label.setFont_(NSFont.systemFontOfSize_(13))
        label.setTextColor_(NSColor.whiteColor())
        label.setPreferredMaxLayoutWidth_(_MAX_TEXT_WIDTH)
        size = label.fittingSize()
        width = size.width + 2 * _PADDING_X
        height = size.height + 2 * _PADDING_Y
        label.setFrame_(NSMakeRect(_PADDING_X, _PADDING_Y, size.width, size.height))

        background = NSVisualEffectView.alloc().initWithFrame_(NSMakeRect(0, 0, width, height))
        background.setMaterial_(NSVisualEffectMaterialHUDWindow)
        background.setBlendingMode_(NSVisualEffectBlendingModeBehindWindow)
        background.setState_(NSVisualEffectStateActive)
        background.setWantsLayer_(True)
        background.layer().setCornerRadius_(10)
        background.layer().setMasksToBounds_(True)
        background.addSubview_(label)

        panel = self._ensure_panel()
        panel.setContentView_(background)
        panel.setFrame_display_(_place(width, height, anchor, kind), True)
        panel.orderFrontRegardless()  # shows it without activating our app

        self._generation += 1
        AppHelper.callLater(seconds, self._hide, self._generation)

    def _hide(self, generation: int) -> None:
        if generation == self._generation and self._panel is not None:
            self._panel.orderOut_(None)

    def _ensure_panel(self) -> Any:
        if self._panel is None:
            panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                NSMakeRect(0, 0, 100, 30),
                NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel,
                NSBackingStoreBuffered,
                False,
            )
            panel.setLevel_(NSStatusWindowLevel)
            panel.setOpaque_(False)
            panel.setBackgroundColor_(NSColor.clearColor())
            panel.setHasShadow_(True)
            panel.setIgnoresMouseEvents_(True)
            # Panels hide when their app is inactive, and ours never activates.
            panel.setHidesOnDeactivate_(False)
            panel.setReleasedWhenClosed_(False)
            panel.setCollectionBehavior_(
                NSWindowCollectionBehaviorCanJoinAllSpaces
                | NSWindowCollectionBehaviorFullScreenAuxiliary
                | NSWindowCollectionBehaviorStationary
            )
            panel.setAppearance_(NSAppearance.appearanceNamed_(NSAppearanceNameDarkAqua))
            self._panel = panel
        return self._panel


def _place(width: float, height: float, anchor: tuple | None, kind: str) -> Any:
    """Frame of the notice in AppKit coordinates (origin bottom-left, y grows up).

    caret:  up-right of the text cursor / selection
    field:  just above the field's top-left corner
    window: bottom centre of the window, over a typical compose box
    mouse:  up-right of the pointer tip
    """
    if anchor is None or kind == "mouse":
        mouse = NSEvent.mouseLocation()
        x, y = mouse.x + _POINTER_DX, mouse.y + _POINTER_DY
    else:
        ax, ay, aw, ah = anchor
        # AX origin is the top-left of the primary screen; AppKit's is bottom-left.
        primary_height = NSScreen.screens()[0].frame().size.height
        bottom, top = primary_height - ay - ah, primary_height - ay
        if kind == "caret":
            x, y = ax + aw + _GAP, top + _GAP
        elif kind == "selection":
            x, y = ax + (aw - width) / 2, top + _GAP
        elif kind == "field":
            x, y = ax, top + _GAP
        else:  # window
            x, y = ax + (aw - width) / 2, bottom + _WINDOW_BOTTOM_INSET
    return _clamp_to_screen(x, y, width, height)


def _clamp_to_screen(x: float, y: float, width: float, height: float) -> Any:
    point = NSMakePoint(x, y)
    screens = NSScreen.screens() or []
    screen = next((s for s in screens if NSPointInRect(point, s.frame())), None) or NSScreen.mainScreen()
    visible = screen.visibleFrame()
    left, bottom = visible.origin.x, visible.origin.y
    right, top = left + visible.size.width, bottom + visible.size.height
    x = min(max(x, left), right - width)
    y = min(max(y, bottom), top - height)
    return NSMakeRect(x, y, width, height)


class Underlines:
    """Temporary click-through marks. Drop them when their field or geometry changes."""

    def __init__(self) -> None:
        self._panels = []
        self._generation = 0

    def hide(self) -> None:
        self._generation += 1
        for panel in self._panels:
            panel.orderOut_(None)
        self._panels.clear()

    def show(self, bounds) -> bool:
        rects = bounds()
        if not rects:
            return False
        self.draw(rects)

        generation = self._generation
        deadline = time.monotonic() + SHOW_SECONDS

        def check():
            if generation != self._generation:
                return
            if time.monotonic() >= deadline or bounds() != rects:
                self.hide()
            else:
                AppHelper.callLater(0.2, check)

        AppHelper.callLater(0.2, check)
        return True

    def draw(self, rects) -> None:
        self.hide()
        primary_height = NSScreen.screens()[0].frame().size.height
        for x, y, width, height in rects:
            frame = NSMakeRect(x, primary_height - y - height, width, 2)
            panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                frame, NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel,
                NSBackingStoreBuffered, False)
            panel.setLevel_(NSStatusWindowLevel)
            panel.setHasShadow_(False)
            panel.setIgnoresMouseEvents_(True)
            panel.setHidesOnDeactivate_(False)
            panel.setBackgroundColor_(NSColor.systemRedColor())
            panel.orderFrontRegardless()
            self._panels.append(panel)
