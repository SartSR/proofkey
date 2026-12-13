import pytest

pytest.importorskip("AppKit")

from grammar_fix import spelling, text_access


def test_utf16_offsets_across_lines(monkeypatch):
    monkeypatch.setattr(spelling.lang, "detect", lambda text: ("en", 1.0))
    assert spelling.misspellings("🙂 Good.\nzzqxxv zzqxxv", ["en"]) == [(9, 6), (16, 6)]


def test_disabled_language(monkeypatch):
    monkeypatch.setattr(spelling.lang, "detect", lambda text: ("uk", 1.0))
    assert spelling.misspellings("zzqxxv", ["en"]) == []


@pytest.mark.parametrize("element", [None, object()])
def test_underlining_skips_inaccessible_fields(monkeypatch, element):
    monkeypatch.setattr(text_access, "_wait_modifiers_released", lambda: None)
    monkeypatch.setattr(text_access, "_frontmost_pid", lambda: 1)
    monkeypatch.setattr(text_access, "_frontmost_name", lambda: "Mail")
    monkeypatch.setattr(text_access, "_frontmost_bundle_id", lambda: "com.apple.mail")
    monkeypatch.setattr(text_access, "_focused_element", lambda pid: element)
    monkeypatch.setattr(text_access, "_ax_get", lambda *args: None)
    monkeypatch.setattr(text_access, "_capture_via_clipboard", lambda *args: pytest.fail("clipboard read"))
    with pytest.raises(text_access.TextAccessError, match="no accessible"):
        text_access.capture(for_underlines=True)


def test_only_visible_words_in_original_field(monkeypatch):
    element = object()
    target = text_access.Target(1, element, "word word", True)
    monkeypatch.setattr(text_access, "_frontmost_pid", lambda: 1)
    monkeypatch.setattr(text_access, "_focused_element", lambda pid: element)
    monkeypatch.setattr(text_access, "_current_text", lambda target: target.text)
    monkeypatch.setattr(text_access, "_ax_frame", lambda element: (10, 10, 100, 30))
    api = text_access.AS
    boxes = iter([((12, 12), (32, 16)), ((12, 45), (32, 16))])

    def bounds(element, attribute, value, out):
        return api.kAXErrorSuccess, api.AXValueCreate(api.kAXValueCGRectType, next(boxes))

    monkeypatch.setattr(api, "AXUIElementCopyParameterizedAttributeValue", bounds)
    ranges = [(0, 4), (5, 4)]
    assert text_access.underline_rects(target, ranges) == [(12, 12, 32, 16)]
    monkeypatch.setattr(text_access, "_focused_element", lambda pid: object())
    assert text_access.underline_rects(target, ranges) == []


@pytest.mark.parametrize("separator", [" ", ".", ",", "\n"])
def test_word_is_checked_after_a_separator(separator):
    assert spelling.completed_text("zzqxxv", 6)[0].strip() == ""
    text = "zzqxxv" + separator
    assert spelling.completed_text(text, 7)[0] == text


def test_editing_inside_word_preserves_utf16_positions():
    text, start, shift = spelling.completed_text("🙂 cat zzqxxv", 5)
    assert text == "🙂   zzqxxv"
    assert start == 3
    assert shift == 2
    assert len(text.split("zzqxxv")[0].encode("utf-16-le")) // 2 + shift == 7


@pytest.mark.parametrize("selection, expected", [((0, 0), 0), ((9, 0), 9), ((9, 2), None)])
def test_caret_offset_from_ax_range(monkeypatch, selection, expected):
    api = text_access.AS
    value = api.AXValueCreate(api.kAXValueCFRangeType, selection)
    monkeypatch.setattr(text_access, "_ax_get", lambda element, attribute: value)
    target = text_access.Target(1, object(), "some sample text", True)
    assert text_access.caret_offset(target) == expected


def test_live_spelling_logs_only_changed_marks(monkeypatch, caplog):
    from unittest.mock import Mock

    from grammar_fix import app

    target = text_access.Target(1, object(), "zzqxxv ", True, "TextEdit")
    watcher = Mock()
    watcher._underline_bounds = app.GrammarFixApp._underline_bounds.__get__(watcher)
    watcher._busy.locked.return_value = False
    watcher.cfg.max_chars = 100
    ticks = iter(range(3))
    monkeypatch.setattr(app.time, "sleep", lambda _: next(ticks))
    monkeypatch.setattr(text_access, "is_trusted", lambda: True)
    monkeypatch.setattr(text_access, "capture", lambda **kwargs: target)
    monkeypatch.setattr(text_access, "caret_offset", lambda target: 7)
    monkeypatch.setattr(spelling, "misspellings", lambda *args: [(0, 6)])
    marks = [(10, 10, 30, 12)]
    frames = iter([marks, marks, []])
    monkeypatch.setattr(text_access, "underline_rects", lambda *args: next(frames))
    with caplog.at_level("DEBUG", logger=app.log.name), pytest.raises(StopIteration):
        app.GrammarFixApp._watch_spelling(watcher)
    assert caplog.messages == [
        "TextEdit | live spelling | 1 visible underline(s)",
        "Live spelling | underlines cleared",
    ]

@pytest.mark.parametrize("name", ["Mail", "Slack"])
def test_marker_text_caret_and_bounds(monkeypatch, name):
    element = object()
    api = text_access.AS
    monkeypatch.setattr(text_access, "_frontmost_pid", lambda: 1)
    monkeypatch.setattr(text_access, "_frontmost_name", lambda: name)
    monkeypatch.setattr(text_access, "_frontmost_bundle_id", lambda: "com.apple.mail" if name == "Mail" else "com.tinyspeck.slackmacgap")
    monkeypatch.setattr(text_access, "_focused_element", lambda pid: element)
    monkeypatch.setattr(text_access, "_ax_frame", lambda element: (0, 0, 100, 100))
    def attribute(el, attr):
        if attr == "AXSelectedTextMarkerRange":
            return (25, 25) if name == "Mail" else None
        if name == "Slack":
            if attr == "AXValue":
                return "🙂 zzqxxv "
            if attr == "AXSelectedTextRange":
                return api.AXValueCreate(api.kAXValueCFRangeType, (10, 0))
        return ""

    monkeypatch.setattr(text_access, "_ax_get", attribute)
    monkeypatch.setattr(api, "AXTextMarkerRangeCopyStartMarker", lambda span: span[0])
    monkeypatch.setattr(api, "AXTextMarkerRangeCreate", lambda allocator, start, end: (start, end))
    raw = "🙂 zzqxxv ".encode("utf-16-le")

    def parameter(el, attr, arg):
        if attr == "AXBoundsForRange":
            return None
        if attr == "AXTextMarkerRangeForUIElement":
            return (15, 25)
        if attr == "AXNextWordEndTextMarkerForTextMarker":
            return 24
        if attr == "AXPreviousWordStartTextMarkerForTextMarker":
            return 18
        if attr in ("AXIndexForTextMarker", "AXTextMarkerForIndex"):
            assert name == "Mail", "Slack document indices resolve to a different word"
            return arg
        if attr == "AXLengthForTextMarkerRange":
            return arg[1] - arg[0]
        if attr == "AXStringForTextMarkerRange":
            result = raw[(arg[0] - 15) * 2:(arg[1] - 15) * 2].decode("utf-16-le")
            if name == "Slack":
                return result.replace(" ", "\u00a0") + ("\n" if arg == (15, 25) else "")
            return result
        assert attr == "AXBoundsForTextMarkerRange" and arg == (18, 24)
        return api.AXValueCreate(api.kAXValueCGRectType, ((10, 10), (40, 16)))

    monkeypatch.setattr(text_access, "_ax_parameter", parameter)
    target = text_access.capture(for_underlines=True)
    assert target.text == "🙂 zzqxxv "
    assert text_access.caret_offset(target) == 10
    assert text_access.underline_rects(target, [(3, 6)]) == [(10, 10, 40, 16)]


def test_slack_live_spelling_reports_blocked_stage(monkeypatch, caplog):
    from unittest.mock import Mock

    from grammar_fix import app

    target = text_access.Target(1, object(), "zzqxxv ", True, "Slack")
    watcher = Mock()
    watcher._underline_bounds = app.GrammarFixApp._underline_bounds.__get__(watcher)
    watcher._busy.locked.return_value = False
    watcher.cfg.max_chars = 100
    ticks = iter(range(5))
    monkeypatch.setattr(app.time, "sleep", lambda _: next(ticks))
    monkeypatch.setattr(text_access, "is_trusted", lambda: True)
    monkeypatch.setattr(text_access, "capture", Mock(side_effect=[
        text_access.TextAccessError("Slack: no accessible text to underline"),
        target, target, target, target,
    ]))
    monkeypatch.setattr(text_access, "caret_offset", Mock(side_effect=[None, None, 7, 5]))
    monkeypatch.setattr(spelling, "misspellings", Mock(side_effect=[[(0, 6)], []]))
    monkeypatch.setattr(text_access, "underline_rects", lambda *args: [])
    with caplog.at_level("DEBUG", logger=app.log.name), pytest.raises(StopIteration):
        app.GrammarFixApp._watch_spelling(watcher)
    assert caplog.messages == [
        "Slack | live spelling | no accessible text to underline",
        "Slack | live spelling | no insertion point",
        "Slack | live spelling | no visible word bounds",
        "Slack | live spelling | no spelling ranges for completed text",
    ]

def test_slack_bounds_reports_both_failed_queries(monkeypatch):
    target = text_access.Target(1, object(), "zzqxxv ", True, "Slack")
    monkeypatch.setattr(text_access, "_frontmost_pid", lambda: target.pid)
    monkeypatch.setattr(text_access, "_focused_element", lambda pid: target.element)
    monkeypatch.setattr(text_access, "_current_text", lambda target: target.text)
    monkeypatch.setattr(text_access, "_ax_frame", lambda element: (10, 10, 100, 30))
    monkeypatch.setattr(text_access, "_ax_parameter", lambda *args: None)
    details = set()
    assert text_access.underline_rects(target, [(0, 6)], details) == []
    assert details == {"AXBoundsForRange empty or unavailable", "AXTextMarkerRangeForUIElement unavailable"}


@pytest.mark.parametrize("precise", [True, False])
def test_slack_field_wide_word_bounds(monkeypatch, precise):
    api = text_access.AS
    target = text_access.Target(1, object(), "I typed incrorrt ", True, "Slack")
    frame = (12, 40, 810, 22)
    monkeypatch.setattr(text_access, "_frontmost_pid", lambda: target.pid)
    monkeypatch.setattr(text_access, "_focused_element", lambda pid: target.element)
    monkeypatch.setattr(text_access, "_current_text", lambda target: target.text)
    monkeypatch.setattr(text_access, "_ax_frame", lambda element: frame)

    def bounds(element, attr, value):
        if attr == "AXTextMarkerRangeForUIElement":
            return None
        assert attr == "AXBoundsForRange"
        _, (index, length) = api.AXValueGetValue(value, api.kAXValueCFRangeType, None)
        x, y, w, h = frame
        if precise and length == 0:
            x, w = {8: 75, 15: 125}[index], 1
        return api.AXValueCreate(api.kAXValueCGRectType, ((x, y), (w, h)))

    monkeypatch.setattr(text_access, "_ax_parameter", bounds)
    assert text_access.underline_rects(target, [(8, 7)]) == ([(75, 40, 50, 22)] if precise else [])

def test_slack_imprecise_bounds_switch_only_that_field_to_hotkey(monkeypatch):
    from types import SimpleNamespace
    from grammar_fix.app import GrammarFixApp

    element = object()
    target = text_access.Target(1, element, "word ", True, "Slack")
    watcher = SimpleNamespace(_hotkey_field=None)

    def imprecise(target, ranges, details):
        details.add("word bounds too wide; no precise caret bounds")
        return []

    monkeypatch.setattr(text_access, "underline_rects", imprecise)
    with pytest.raises(text_access.TextAccessError, match="hotkey only"):
        GrammarFixApp._underline_bounds(watcher, target, [(0, 4)], set())
    monkeypatch.setattr(text_access, "_frontmost_pid", lambda: target.pid)
    monkeypatch.setattr(text_access, "_frontmost_name", lambda: "Slack")
    monkeypatch.setattr(text_access, "_frontmost_bundle_id", lambda: "com.tinyspeck.slackmacgap")
    monkeypatch.setattr(text_access, "_focused_element", lambda pid: element)
    monkeypatch.setattr(text_access, "_ax_get", lambda *args: pytest.fail("read skipped field"))
    with pytest.raises(text_access.TextAccessError, match="hotkey only"):
        text_access.capture(for_underlines=True, hotkey_field=watcher._hotkey_field)
    monkeypatch.setattr(text_access, "_wait_modifiers_released", lambda: None)
    monkeypatch.setattr(text_access, "_ax_get", lambda el, attr: "word " if attr == "AXValue" else None)
    assert text_access.capture().text == "word "
    monkeypatch.setattr(text_access, "_focused_element", lambda pid: object())
    assert text_access.capture(for_underlines=True, hotkey_field=watcher._hotkey_field).text == "word "
