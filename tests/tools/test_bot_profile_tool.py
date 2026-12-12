"""The dedicated bot-profile tool routes to the bot's own profile operations."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json

import pytest

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.session_context import set_session_vars, clear_session_vars


def _adapter(home):
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="-10042", chat_type="group",
                           user_id="100", thread_id="77")
    adapter = SimpleNamespace(
        _client=object(), build_source=lambda *_a, **_kw: source,
        _settings_home=lambda _s: home, _authorized=lambda _s: True,
        _is_owner_user=lambda _u, **_kw: True,
        request_telegram_operation=AsyncMock(return_value={"name": "Isha", "has_photo": True}),
    )
    return source, adapter


def _dispatch(monkeypatch, tmp_path, args, **session):
    import tools.send_message_senders as senders
    from model_tools import handle_function_call
    source, adapter = _adapter(tmp_path)
    runner = SimpleNamespace(_gateway_loop=None, _get_cached_session_source=lambda _k: source)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(senders, "_live_adapter", lambda _platform: (runner, adapter))
    fields = dict(platform="telegram", chat_id="-10042", chat_type="group", user_id="100",
                  thread_id="77", session_key="test-session")
    fields.update(session)
    tokens = set_session_vars(**fields)
    try:
        result = json.loads(handle_function_call("bot_profile", args))
    finally:
        clear_session_vars(tokens)
    return result, source, adapter


def test_get_reads_the_bots_own_profile(monkeypatch, tmp_path):
    result, source, adapter = _dispatch(monkeypatch, tmp_path, {"action": "get"})
    assert result == {"name": "Isha", "has_photo": True}
    adapter.request_telegram_operation.assert_awaited_once_with(source, "bot_profile", {})


def test_update_sends_only_the_fields_given(monkeypatch, tmp_path):
    result, source, adapter = _dispatch(
        monkeypatch, tmp_path, {"action": "update", "name": "Isha", "about": "chai"})
    assert result == {"name": "Isha", "has_photo": True}
    adapter.request_telegram_operation.assert_awaited_once_with(
        source, "bot_profile_update", {"name": "Isha", "about": "chai"})


def test_update_with_no_fields_never_calls_transport(monkeypatch, tmp_path):
    result, _source, adapter = _dispatch(monkeypatch, tmp_path, {"action": "update"})
    assert "error" in result
    adapter.request_telegram_operation.assert_not_awaited()


def test_set_photo_sends_the_host_file(monkeypatch, tmp_path):
    result, source, adapter = _dispatch(
        monkeypatch, tmp_path, {"action": "set_photo", "file": "/data/home/images/isha-avatar.jpg"})
    assert result == {"name": "Isha", "has_photo": True}
    adapter.request_telegram_operation.assert_awaited_once_with(
        source, "bot_profile_photo_set", {"file": "/data/home/images/isha-avatar.jpg"})


def test_set_photo_without_a_file_never_calls_transport(monkeypatch, tmp_path):
    result, _source, adapter = _dispatch(monkeypatch, tmp_path, {"action": "set_photo"})
    assert "error" in result
    adapter.request_telegram_operation.assert_not_awaited()


def test_remove_photo_deletes_the_current_photo(monkeypatch, tmp_path):
    result, source, adapter = _dispatch(monkeypatch, tmp_path, {"action": "remove_photo"})
    assert result == {"name": "Isha", "has_photo": True}
    adapter.request_telegram_operation.assert_awaited_once_with(
        source, "bot_profile_photo_remove", {})


def test_unknown_action_never_calls_transport(monkeypatch, tmp_path):
    result, _source, adapter = _dispatch(monkeypatch, tmp_path, {"action": "rename_everyone"})
    assert "error" in result
    adapter.request_telegram_operation.assert_not_awaited()


def test_non_telegram_session_never_calls_transport(monkeypatch, tmp_path):
    result, _source, adapter = _dispatch(
        monkeypatch, tmp_path, {"action": "get"}, platform="discord")
    assert "error" in result
    adapter.request_telegram_operation.assert_not_awaited()


def test_tool_is_in_the_telegram_toolsets_and_not_in_core():
    from toolsets import get_toolset, _HERMES_CORE_TOOLS
    assert "bot_profile" in get_toolset("hermes-telegram")["tools"]
    assert "bot_profile" in get_toolset("telegram_admin")["tools"]
    assert "bot_profile" not in _HERMES_CORE_TOOLS
