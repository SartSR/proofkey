from unittest.mock import Mock

import pytest

pytest.importorskip("AppKit")

from grammar_fix import app, text_access
from grammar_fix.ollama_client import OllamaClient, OllamaError


def test_translate_sends_only_selection_to_ollama(monkeypatch):
    client = OllamaClient(model="local")
    request = Mock(return_value={"message": {"content": " рахунок "}})
    monkeypatch.setattr(client, "_request", request)
    assert client.translate("faktura") == "рахунок"
    method, path, payload = request.call_args.args
    assert (method, path) == ("POST", "/api/chat")
    system, selected = payload["messages"]
    assert "Ukrainian" in system["content"]
    assert selected == {"role": "user", "content": "faktura"}


@pytest.mark.parametrize("reply", [{"done_reason": "length"}, {"message": {"content": " "}}])
def test_unusable_translation(monkeypatch, reply):
    client = OllamaClient()
    monkeypatch.setattr(client, "_request", Mock(return_value=reply))
    with pytest.raises(OllamaError):
        client.translate("faktura")


@pytest.mark.parametrize("available, expected", [(True, "selection"), (False, "field")])
def test_translation_uses_word_or_field_bounds(monkeypatch, available, expected):
    target = text_access.Target(1, object(), "faktura", False)
    monkeypatch.setattr(text_access, "_frontmost_pid", lambda: 1)
    monkeypatch.setattr(text_access, "_focused_element", lambda pid: target.element)
    monkeypatch.setattr(text_access, "_selected_text", lambda el: target.text)
    monkeypatch.setattr(text_access, "_ax_frame", lambda el: (5, 5, 500, 60))
    monkeypatch.setattr(text_access, "_ax_get", lambda el, attr: object())
    api = text_access.AS
    bounds = ((15, 15), (50, 16)) if available else ((5, 5), (500, 60))
    monkeypatch.setattr(text_access, "_ax_parameter", lambda *args: api.AXValueCreate(api.kAXValueCGRectType, bounds))
    assert text_access.translation_anchor(target)[1] == expected
    monkeypatch.setattr(text_access, "_selected_text", lambda el: "different")
    with pytest.raises(text_access.TextAccessError, match="Selection changed"):
        text_access.translation_anchor(target)


def test_no_selection_never_reads_or_copies_whole_field(monkeypatch):
    monkeypatch.setattr(text_access, "_wait_modifiers_released", lambda: None)
    monkeypatch.setattr(text_access, "_frontmost_pid", lambda: 1)
    monkeypatch.setattr(text_access, "_frontmost_name", lambda: "Mail")
    monkeypatch.setattr(text_access, "_frontmost_bundle_id", lambda: "com.apple.mail")
    monkeypatch.setattr(text_access, "_focused_element", lambda pid: object())

    def attribute(el, attr):
        assert attr != "AXValue"
        return None

    monkeypatch.setattr(text_access, "_ax_get", attribute)
    monkeypatch.setattr(text_access, "_capture_via_clipboard", lambda *args: pytest.fail("clipboard read"))
    with pytest.raises(text_access.TextAccessError, match="Select a word"):
        text_access.capture(selection_only=True)


def test_translation_worker_shows_result_without_applying_text(monkeypatch):
    watcher = Mock()
    watcher.cfg.max_chars = 100
    watcher.client.translate.return_value = "рахунок"
    target = text_access.Target(1, object(), "faktura", False)
    capture = Mock(return_value=target)
    monkeypatch.setattr(text_access, "capture", capture)
    monkeypatch.setattr(text_access, "translation_anchor", lambda target: ((1, 2, 30, 12), "selection"))
    monkeypatch.setattr(text_access, "apply", lambda *args: pytest.fail("changed original"))
    app.GrammarFixApp._run_translation(watcher)
    capture.assert_called_once_with(selection_only=True)
    watcher.client.translate.assert_called_once_with("faktura")
    watcher._ui.assert_called_once_with(watcher.hud.show, "рахунок", (1, 2, 30, 12), "selection", 6.0)
    watcher._busy.release.assert_called_once()


def test_slack_translation_copies_only_selection_and_checks_it_again(monkeypatch):
    element = object()
    monkeypatch.setattr(text_access, "_wait_modifiers_released", lambda: None)
    monkeypatch.setattr(text_access, "_frontmost_pid", lambda: 1)
    monkeypatch.setattr(text_access, "_frontmost_name", lambda: "Slack")
    monkeypatch.setattr(text_access, "_frontmost_bundle_id", lambda: "com.tinyspeck.slackmacgap")
    monkeypatch.setattr(text_access, "_focused_element", lambda pid: element)
    monkeypatch.setattr(text_access, "_ax_frame", lambda el: (5, 5, 500, 60))
    monkeypatch.setattr(text_access, "_ax_get", lambda *args: None)
    clipboard = Mock(copied_media=False)
    clipboard.copy_selection.side_effect = ["invoice", "invoice", "different", None]
    monkeypatch.setattr(text_access, "_Clipboard", lambda: clipboard)
    monkeypatch.setattr(text_access, "_press_cmd", lambda key: pytest.fail("unexpected shortcut"))
    target = text_access.capture(selection_only=True)
    assert target.text == "invoice" and target.copied_selection
    assert text_access.translation_anchor(target) == ((5, 5, 500, 60), "field")
    with pytest.raises(text_access.TextAccessError, match="Selection changed"):
        text_access.translation_anchor(target)
    with pytest.raises(text_access.TextAccessError, match="Select a word"):
        text_access.capture(selection_only=True)
    assert clipboard.restore.call_count == clipboard.save.call_count == 4
