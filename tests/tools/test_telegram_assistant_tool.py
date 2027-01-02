"""Assistant-account button tools: gating and deferral contract."""
from tools import telegram_assistant_tool as tat
from tools.deferral import is_deferrable_tool_name


def test_not_activated_without_session_or_api(monkeypatch):
    monkeypatch.setattr(tat, "assistant_activation",
                        lambda: {"activated": False, "missing": ["x"]})
    assert tat._check() is False
    out = tat._run(tat._read, {"chat": "x"})
    assert "not activated" in out


def test_tools_are_deferrable():
    for name in ("assistant_press_button", "assistant_read_chat",
                 "assistant_start_chat"):
        assert is_deferrable_tool_name(name) is True


def test_buttons_extraction():
    class B:
        text, data, url = "Go", b"go:1", None
    class M:
        buttons = [[B()]]
    assert tat._buttons(M()) == [{"text": "Go", "data": "go:1", "url": None, "_data_bytes": b"go:1"}]
