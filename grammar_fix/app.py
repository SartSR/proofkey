"""Menu bar app: global hotkey -> grab focused field -> Ollama -> paste back.

Hotkey: Carbon RegisterEventHotKey via ctypes. Chosen over pynput / event taps
because it needs no Input Monitoring permission, does not observe every
keystroke system-wide, and swallows the combo so it never reaches the target app.
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from collections.abc import Callable

import objc
import rumps
from AppKit import NSApplication, NSApplicationActivationPolicyAccessory, NSBeep
from PyObjCTools import AppHelper

from . import lang, spelling, text_access
from .config import Config, Hotkey, load_config, parse_hotkey
from .core import correct_text
from .hud import Hud, Underlines
from .ollama_client import OllamaClient, OllamaError
from .prompts import LANGUAGES
from .text_access import TextAccessError

log = logging.getLogger("grammar_fix")

ICON_IDLE, ICON_BUSY, ICON_OK, ICON_WARN = "✎", "…", "✓", "⚠"
RESULT_ICON_SECONDS = 2.5


# ------------------------------------------------------------- Carbon hotkey

_carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")


class _EventTypeSpec(ctypes.Structure):
    _fields_ = [("eventClass", ctypes.c_uint32), ("eventKind", ctypes.c_uint32)]


class _EventHotKeyID(ctypes.Structure):
    _fields_ = [("signature", ctypes.c_uint32), ("id", ctypes.c_uint32)]


_HandlerProc = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)

_carbon.GetEventDispatcherTarget.restype = ctypes.c_void_p
_carbon.InstallEventHandler.argtypes = [
    ctypes.c_void_p, _HandlerProc, ctypes.c_uint32, ctypes.POINTER(_EventTypeSpec),
    ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
]
_carbon.InstallEventHandler.restype = ctypes.c_int32
_carbon.RegisterEventHotKey.argtypes = [
    ctypes.c_uint32, ctypes.c_uint32, _EventHotKeyID, ctypes.c_void_p,
    ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
]
_carbon.RegisterEventHotKey.restype = ctypes.c_int32


def _fourcc(code: str) -> int:
    return int.from_bytes(code.encode("ascii"), "big")


_carbon.GetEventParameter.argtypes = [
    ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p,
]
_carbon.GetEventParameter.restype = ctypes.c_int32


class GlobalHotKeys:
    def __init__(self, bindings: list[tuple[Hotkey, Callable[[], None]]]):
        def handler(_call_ref, event, _user_data):
            key = _EventHotKeyID()
            status = _carbon.GetEventParameter(event, _fourcc("----"), _fourcc("hkid"), None,
                                               ctypes.sizeof(key), None, ctypes.byref(key))
            if status or key.signature != _fourcc("GFIX") or not 1 <= key.id <= len(bindings):
                return -9874  # eventNotHandledErr
            try:
                bindings[key.id - 1][1]()
            except Exception:
                log.exception("Hotkey callback failed")
            return 0

        self._handler = _HandlerProc(handler)  # keep a reference: C holds the pointer
        target = _carbon.GetEventDispatcherTarget()
        spec = _EventTypeSpec(_fourcc("keyb"), 5)  # kEventClassKeyboard, kEventHotKeyPressed
        self._handler_ref = ctypes.c_void_p()
        status = _carbon.InstallEventHandler(
            target, self._handler, 1, ctypes.byref(spec), None, ctypes.byref(self._handler_ref)
        )
        if status != 0:
            raise RuntimeError(f"InstallEventHandler failed: {status}")
        self._hotkey_refs = []
        for key_id, (hotkey, _) in enumerate(bindings, 1):
            ref = ctypes.c_void_p()
            status = _carbon.RegisterEventHotKey(
                hotkey.keycode, hotkey.modifiers, _EventHotKeyID(_fourcc("GFIX"), key_id),
                target, 0, ctypes.byref(ref),
            )
            if status:
                raise RuntimeError(f"Hotkey {hotkey.label} is taken by another app (status {status})")
            self._hotkey_refs.append(ref)


# ------------------------------------------------------------------ the app


class GrammarFixApp(rumps.App):
    def __init__(self, cfg: Config):
        super().__init__("Grammar Fix", title=ICON_IDLE, quit_button=None)
        unsupported = [x for x in cfg.languages if x not in LANGUAGES]
        if unsupported:
            raise ValueError(
                f"No prompt for language(s) {unsupported} in config.toml; supported: {', '.join(LANGUAGES)}"
            )
        self.cfg = cfg
        self.hotkey = parse_hotkey(cfg.hotkey)
        translate_key = parse_hotkey(cfg.translate_hotkey)
        self.client = OllamaClient(cfg.ollama_url, cfg.model, cfg.timeout_s, cfg.keep_alive)
        self._busy = threading.Lock()
        self.hud = Hud()
        self.underlines = Underlines()
        self.live_underlines = Underlines()
        self._hotkey_field = None

        self.status_item = rumps.MenuItem("Starting…")
        self.model_menu = rumps.MenuItem("Model")
        self.model_menu.add(rumps.MenuItem(cfg.model))
        self.menu = [
            rumps.MenuItem(f"Fix text   {self.hotkey.label}", callback=lambda _: self.trigger()),
            rumps.MenuItem(f"Translate to Ukrainian   {translate_key.label}", callback=lambda _: self.trigger(translate=True)),
            rumps.MenuItem("Underline typos", callback=lambda _: self._underline_typos()),
            self.model_menu,
            None,
            self.status_item,
            rumps.MenuItem("Accessibility permission…", callback=lambda _: self._check_permission(True)),
            None,
            rumps.MenuItem("Quit", callback=lambda _: rumps.quit_application()),
        ]
        self._hotkeys = GlobalHotKeys([(self.hotkey, self.trigger), (translate_key, lambda: self.trigger(translate=True))])
        log.info("Hotkey %s registered", self.hotkey.label)
        threading.Thread(target=self._startup, daemon=True).start()
        threading.Thread(target=self._watch_spelling, daemon=True).start()

    # ---------------------------------------------------------------- ui
    def _ui(self, fn: Callable, *args) -> None:
        AppHelper.callAfter(fn, *args)  # AppKit must be touched on the main thread

    def _set_status(self, icon: str, message: str, reset: bool = False) -> None:
        def update():
            self.title = icon
            self.status_item.title = message
            if reset:
                AppHelper.callLater(RESULT_ICON_SECONDS, self._reset_icon)

        self._ui(update)

    def _warn(self, message: str) -> None:
        """A requested fix did not happen: beep, ⚠ in the menu bar and a HUD by the text.

        Called from the worker thread: the AX lookup of the caret happens here,
        so a slow app never blocks the main thread.
        """
        anchor, kind = text_access.hud_anchor()
        log.debug("  HUD anchor: %s %s", kind, anchor or "")

        def show():
            NSBeep()
            self.hud.show(f"{ICON_WARN} {message}", anchor, kind)

        self._ui(show)
        self._set_status(ICON_WARN, message, reset=True)

    def _reset_icon(self) -> None:
        if not self._busy.locked():
            self.title = ICON_IDLE

    def _check_permission(self, prompt: bool) -> bool:
        ok = text_access.is_trusted(prompt=prompt)
        if not ok:
            self._set_status(ICON_WARN, "Grant Accessibility: System Settings → Privacy & Security")
        return ok

    # ----------------------------------------------------------- startup
    def _startup(self) -> None:
        if self._check_permission(prompt=True):
            log.info("Accessibility: granted")
        else:
            log.error(
                "Accessibility: NOT granted. Enable the app that runs this process "
                "(Terminal, iTerm...) in System Settings → Privacy & Security → Accessibility, then restart"
            )
        try:
            models = self.client.list_models()
        except OllamaError as e:
            log.error("%s", e)
            self._set_status(ICON_WARN, str(e))
            return
        log.info("Ollama %s: %d models available", self.cfg.ollama_url, len(models))
        self._ui(self._fill_models, models)
        if self.cfg.model not in models:
            log.error("Model %s not found in Ollama. Available: %s", self.cfg.model, ", ".join(models))
            self._set_status(ICON_WARN, f"Model {self.cfg.model} not found in Ollama")
            return
        self._warm_up(self.cfg.model)

    def _warm_up(self, model: str) -> None:
        self._set_status(ICON_BUSY, f"Loading {model}…")
        log.info("Loading %s…", model)
        started = time.perf_counter()
        try:
            self.client.warm_up()
        except OllamaError as e:
            log.error("Loading %s failed: %s", model, e)
            self._set_status(ICON_WARN, str(e))
            return
        log.info("Ready: %s (loaded in %.1f s). Press %s in any text field", model,
                 time.perf_counter() - started, self.hotkey.label)
        self._set_status(ICON_IDLE, f"Ready: {model}")

    def _fill_models(self, models: list[str]) -> None:
        self.model_menu.clear()
        for name in models:
            item = rumps.MenuItem(name, callback=self._select_model)
            item.state = int(name == self.client.model)
            self.model_menu.add(item)

    def _select_model(self, item: rumps.MenuItem) -> None:
        log.info("Model switched to %s (this session only; default is in config.toml)", item.title)
        self.client.model = item.title
        for other in self.model_menu.values():
            other.state = int(other.title == item.title)
        threading.Thread(target=self._warm_up, args=(item.title,), daemon=True).start()

    # ------------------------------------------------------------ action
    def _underline_bounds(self, target, positions, details):
        rects = text_access.underline_rects(target, positions, details)
        if (target.app_name == "Slack" and not rects and details
                and "word bounds too wide; no precise caret bounds" in details):
            self._hotkey_field = (target.pid, target.element)
            raise TextAccessError("Slack: hotkey only for this field")
        return rects

    def _watch_spelling(self) -> None:
        checked = None
        ranges = []
        visible = []
        diagnostic_apps = ("Mail", "Slack")
        last_status = None
        while True:
            time.sleep(0.4)
            rects = []
            status = None
            with objc.autorelease_pool():
                try:
                    if text_access.is_trusted() and not self._busy.locked():
                        target = text_access.capture(for_underlines=True, hotkey_field=self._hotkey_field)
                        caret = text_access.caret_offset(target)
                        if target.app_name in diagnostic_apps:
                            if caret is None:
                                status = (target.app_name, "no insertion point")
                            elif len(target.text) > self.cfg.max_chars:
                                status = (target.app_name, "field exceeds max_chars")
                        if caret is not None and len(target.text) <= self.cfg.max_chars:
                            text, start, shift = spelling.completed_text(target.text, caret)
                            if text != checked:
                                ranges = spelling.misspellings(text, self.cfg.languages)
                                checked = text
                            positions = [(pos + shift if pos > start else pos, size)
                                         for pos, size in ranges]
                            if positions:
                                details = set() if target.app_name == "Slack" else None
                                rects = self._underline_bounds(target, positions, details)
                                if target.app_name in diagnostic_apps and not rects:
                                    reason = ", ".join(sorted(details)) if details else "no visible word bounds"
                                    status = (target.app_name, reason)
                            elif target.app_name in diagnostic_apps:
                                status = (target.app_name, "no spelling ranges for completed text")
                except TextAccessError as e:
                    name, _, reason = str(e).partition(": ")
                    if name in diagnostic_apps:
                        status = (name, reason)
                    checked = None
                except Exception:
                    log.debug("Live spelling check failed", exc_info=True)
                if status != last_status:
                    if status:
                        log.debug("%s | live spelling | %s", *status)
                    last_status = status
                if rects != visible:
                    if rects:
                        log.debug("%s | live spelling | %d visible underline(s)", target.app_name, len(rects))
                    else:
                        log.debug("Live spelling | underlines cleared")
                    self._ui(self.live_underlines.draw, rects)
                    visible = rects

    def _underline_typos(self) -> None:
        self.underlines.hide()
        try:
            target = text_access.capture(for_underlines=True, hotkey_field=self._hotkey_field)
            if len(target.text) > self.cfg.max_chars:
                raise TextAccessError(f"Text is longer than {self.cfg.max_chars} chars: skipped")
            ranges = spelling.misspellings(target.text, self.cfg.languages)
            if not ranges:
                self._set_status(ICON_OK, "No spelling issues found", reset=True)
                return
            def bounds():
                try:
                    return self._underline_bounds(target, ranges, set() if target.app_name == "Slack" else None)
                except TextAccessError as e:
                    self._set_status(ICON_WARN, str(e), reset=True)
                    return []

            if not self.underlines.show(bounds):
                if self._hotkey_field != (target.pid, target.element):
                    raise TextAccessError("No visible word bounds available")
        except TextAccessError as e:
            self._set_status(ICON_WARN, str(e), reset=True)

    def trigger(self, *, translate: bool = False) -> None:
        if not self._busy.acquire(blocking=False):
            return  # a correction is already running
        self.title = ICON_BUSY
        threading.Thread(target=self._run_translation if translate else self._run_fix, daemon=True).start()

    def _run_translation(self) -> None:
        try:
            target = text_access.capture(selection_only=True)
            if len(target.text) > self.cfg.max_chars:
                raise TextAccessError("Selection is too long to translate")
            result = self.client.translate(target.text)
            anchor, kind = text_access.translation_anchor(target)
            log.debug("%s | translation | selection via %s | HUD at %s", target.app_name,
                      "clipboard" if target.copied_selection else "AX", kind)
            self._ui(self.hud.show, result, anchor, kind, 6.0)
            self._set_status(ICON_OK, "Translated to Ukrainian", reset=True)
        except (TextAccessError, OllamaError) as e:
            log.debug("Translation skipped: %s", e)
            self._set_status(ICON_WARN, str(e), reset=True)
        except Exception:
            log.exception("Translation failed")
            self._set_status(ICON_WARN, "Translation failed", reset=True)
        finally:
            self._busy.release()

    def _run_fix(self) -> None:
        started = time.perf_counter()
        where = "?"
        try:
            target = text_access.capture()
            where = f"{target.app_name} | {target.mode} via {target.via} | {len(target.text)} chars"
            if len(target.text) > self.cfg.max_chars:
                raise TextAccessError(f"Text is longer than {self.cfg.max_chars} chars: skipped")

            model_started = time.perf_counter()
            result = correct_text(
                target.text, self.client.correct, self.cfg.max_workers,
                detect=lang.detect, languages=self.cfg.languages,
            )
            model_s = time.perf_counter() - model_started
            for chunk in result.chunks:
                if chunk.status.startswith("rejected"):
                    log.warning("  chunk [%s] %s (left unchanged)", chunk.lang, chunk.status)
                # Text goes to the log only in debug mode (GRAMMAR_FIX_DEBUG=1).
                log.debug("  [%s] %s: %r -> %r", chunk.lang, chunk.status, chunk.original, chunk.result)
            counts = (f"{'/'.join(result.languages) or '-'} | {len(result.chunks)} chunk(s): "
                      f"{result.changed_count} fixed, {result.rejected_count} rejected")
            if result.skipped_count:
                skipped = sorted({c.status.split(":", 1)[1] for c in result.chunks if c.status.startswith("skipped")})
                counts += f", {result.skipped_count} skipped ({'/'.join(skipped)})"

            if result.text == target.text:
                if result.chunks and not result.languages:  # nothing was in an enabled language
                    log.info("%s | %s | not corrected", where, counts)
                    self._warn(f"Language not enabled ({'/'.join(self.cfg.languages)} only)")
                    return
                log.info("%s | %s | no issues | model %.2f s", where, counts, model_s)
                self._set_status(ICON_OK, "No issues found", reset=True)
                return
            text_access.apply(target, result.text)
            log.info("%s | %s | model %.2f s, total %.2f s", where, counts, model_s,
                     time.perf_counter() - started)
            self._set_status(ICON_OK, f"Fixed {result.changed_count} fragment(s)", reset=True)
        except (TextAccessError, OllamaError) as e:
            log.warning("%s | %s", where, e)
            self._warn(str(e))
        except Exception as e:
            log.exception("%s | unexpected error", where)
            self._warn(f"Error: {e}")
        finally:
            self._busy.release()


def main() -> None:
    debug = os.environ.get("GRAMMAR_FIX_DEBUG") == "1"
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    cfg = load_config()
    log.info("Grammar Fix starting: model %s, languages %s, Ollama %s%s", cfg.model,
             "/".join(cfg.languages), cfg.ollama_url, " (DEBUG: text is logged)" if debug else "")
    # Accessory: no Dock icon and never steals focus from the app being edited.
    NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    GrammarFixApp(cfg).run()


if __name__ == "__main__":
    main()
