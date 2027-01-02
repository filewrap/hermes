"""Digest (Beta) settings screen: badge, time line, buttons, edit flow."""
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from gateway.digest import digest_time, set_digest_time
from plugins.platforms.telegram.personal_settings_ui import TelegramPersonalSettingsUI


@dataclass(frozen=True)
class Source:
    chat_id: str = "123"
    user_id: str = "123"
    user_name: str = "Owner"
    thread_id: str | None = None
    chat_type: str = "dm"
    profile: str | None = None


class FakeAdapter:
    def __init__(self):
        self._client = object()
        self.edits = []

    def _peer_for(self, chat_id):
        return chat_id

    async def _mtproto_rich_request(self, request):
        self.edits.append(request)
        return SimpleNamespace(id=99)

    @staticmethod
    def _sent_message_id(response):
        return str(response.id)


def _ui(tmp_path):
    (tmp_path / "config.yaml").write_text("digest: {}\n")
    adapter = FakeAdapter()
    adapter.gateway_runner = SimpleNamespace(
        _resolve_profile_home_for_source=lambda _source: tmp_path)
    ui = TelegramPersonalSettingsUI(adapter)
    state = ui._new_state(Source(), tmp_path, message_id=55)
    state["is_owner"] = True
    state["user_name"] = "Owner"
    captured = {}

    async def fake_edit(state, text, markup, **kwargs):
        captured["text"] = text
        captured["markup"] = markup

    ui._edit = fake_edit
    return ui, state, captured


def _button_labels(markup):
    return [getattr(getattr(w, "button", w), "text", "")
            for row in markup.rows for w in row.buttons]


@pytest.mark.asyncio
async def test_digest_screen_disabled_then_enabled(tmp_path):
    ui, state, captured = _ui(tmp_path)
    await ui._show_digest(state)
    assert "Disabled" in captured["text"]
    assert "Not set" in captured["text"]
    assert "/digest" in captured["text"]
    assert _button_labels(captured["markup"]) == [
        "Edit time", "Log summary now", "‹ Back", "Close"]

    set_digest_time(tmp_path, "09:00")
    await ui._show_digest(state)
    assert "● Enabled" in captured["text"] and "9:00 AM" in captured["text"] and "09:00" not in captured["text"]
    assert _button_labels(captured["markup"]) == [
        "Disable", "Edit time", "Log summary now", "‹ Back", "Close"]


@pytest.mark.asyncio
async def test_digest_edit_time_message_flow(tmp_path, monkeypatch):
    ui, state, captured = _ui(tmp_path)
    synced = []

    async def fake_sync(state):
        synced.append(digest_time(tmp_path))

    ui._sync_digest_job = fake_sync
    await ui._edit_digest_time(state, Source())
    labels = _button_labels(captured["markup"])
    assert "9:00 AM" in labels and "9:00 PM" in labels and "Enter time" in labels
    rows = [[getattr(getattr(w, "button", w), "text", "") for w in row.buttons]
            for row in captured["markup"].rows]
    assert ["‹ Back", "Close"] in rows
    await ui._set_digest_preset(state, "21:00")
    assert digest_time(tmp_path) == "21:00"
    await ui._enter_digest_time(state, Source())
    assert state["pending_mode"] == "digest-time"
    event = SimpleNamespace(message=None)
    assert await ui.handle_message(event, Source(), "daily 9pm") is True
    assert digest_time(tmp_path) == "21:00"
    assert synced == ["21:00", "21:00"]
    assert "● Enabled" in captured["text"] and "9:00 PM" in captured["text"]


@pytest.mark.asyncio
async def test_digest_home_row_beta(tmp_path):
    ui, state, _captured = _ui(tmp_path)
    text, _markup = ui._home_view(state)
    assert "Digest" in text and "beta" in text


def test_shared_time_parser_and_clock_format():
    from plugins.platforms.telegram.time_picker import (
        format_clock_time, parse_time_input)
    assert parse_time_input("daily 9pm") == "21:00"
    assert parse_time_input("9 pm") == "21:00"
    assert parse_time_input("9:30 AM") == "09:30"
    assert parse_time_input("21:00") == "21:00"
    assert parse_time_input("every day at 9") == "09:00"
    assert parse_time_input("DAILY 12PM") == "12:00"
    assert parse_time_input("12am") == "00:00"
    assert parse_time_input("25:00") is None
    assert parse_time_input("13pm") is None
    assert parse_time_input("9:75") is None
    assert parse_time_input("0am") is None
    assert format_clock_time("09:00") == "9:00 AM"
    assert format_clock_time("21:05") == "9:05 PM"
    assert format_clock_time("00:00") == "12:00 AM"
