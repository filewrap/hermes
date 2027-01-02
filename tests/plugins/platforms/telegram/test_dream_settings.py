"""Dream Mode (Beta) settings screen: badge, time line, buttons, flows."""
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from gateway.dream import (
    append_lessons, dream_settings, lessons_path, set_dream_enabled)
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
    (tmp_path / "config.yaml").write_text("dream: {}\n")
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
    synced = []

    async def fake_sync(state):
        synced.append(dream_settings(tmp_path))

    ui._sync_dream_job = fake_sync
    return ui, state, captured, synced


def _button_labels(markup):
    return [getattr(getattr(w, "button", w), "text", "")
            for row in markup.rows for w in row.buttons]


@pytest.mark.asyncio
async def test_dream_screen_default_off_then_enabled(tmp_path):
    ui, state, captured, _synced = _ui(tmp_path)
    await ui._show_dream(state)
    assert "Disabled" in captured["text"]
    assert "3:00 AM" in captured["text"] and "03:00" not in captured["text"]
    assert _button_labels(captured["markup"]) == [
        "Enable", "Edit time", "View lessons", "‹ Back", "Close"]

    set_dream_enabled(tmp_path, True)
    await ui._show_dream(state)
    assert "● Enabled" in captured["text"] and "3:00 AM" in captured["text"]
    assert _button_labels(captured["markup"]) == [
        "Disable", "Edit time", "View lessons", "‹ Back", "Close"]


@pytest.mark.asyncio
async def test_dream_enable_disable_two_way(tmp_path):
    ui, state, captured, synced = _ui(tmp_path)
    await ui._set_dream_enabled(state, True)
    assert dream_settings(tmp_path) == (True, "03:00")
    assert "Enabled" in captured["text"]
    await ui._set_dream_enabled(state, False)
    assert dream_settings(tmp_path) == (False, "03:00")
    assert "Disabled" in captured["text"]
    assert synced == [(True, "03:00"), (False, "03:00")]


@pytest.mark.asyncio
async def test_dream_edit_time_message_flow(tmp_path):
    ui, state, captured, synced = _ui(tmp_path)
    await ui._edit_dream_time(state, Source())
    labels = _button_labels(captured["markup"])
    assert "11:00 PM" in labels and "3:00 AM" in labels and "Enter time" in labels
    await ui._enter_dream_time(state, Source())
    assert state["pending_mode"] == "dream-time"
    event = SimpleNamespace(message=None)
    assert await ui.handle_message(event, Source(), "daily 2:30am") is True
    assert dream_settings(tmp_path) == (False, "02:30")
    assert synced == [(False, "02:30")]
    assert "2:30 AM" in captured["text"]


@pytest.mark.asyncio
async def test_dream_lessons_view_and_delete(tmp_path):
    ui, state, captured, _synced = _ui(tmp_path)
    await ui._show_dream_lessons(state)
    assert "No lessons yet" in captured["text"]
    assert _button_labels(captured["markup"]) == ["‹ Back", "Close"]

    append_lessons(tmp_path, "Patterns: verify first.", when=1766640000)
    await ui._show_dream_lessons(state)
    assert "Patterns: verify first." in captured["text"]
    assert _button_labels(captured["markup"]) == [
        "Delete lessons", "‹ Back", "Close"]

    await ui._confirm_delete_dream_lessons(state)
    assert "permanently" in captured["text"]
    await ui._delete_dream_lessons(state)
    assert not lessons_path(tmp_path).exists()
    assert "Lessons deleted." in captured["text"]


@pytest.mark.asyncio
async def test_dream_home_row_beta(tmp_path):
    ui, state, _captured, _synced = _ui(tmp_path)
    text, _markup = ui._home_view(state)
    assert "Dream Mode" in text and "beta" in text


@pytest.mark.asyncio
async def test_dream_screen_rows_collapsibles_and_no_token_cap(tmp_path):
    ui, state, captured, _synced = _ui(tmp_path)
    await ui._show_dream(state)
    rows = [[getattr(getattr(w, "button", w), "text", "") for w in row.buttons]
            for row in captured["markup"].rows]
    assert rows == [["Enable", "Edit time", "View lessons"], ["‹ Back", "Close"]]
    assert "<details><summary>How it works</summary>" in captured["text"]
    assert "<details><summary>Limits</summary>" in captured["text"]
    assert "250,000" not in captured["text"] and "250k" not in captured["text"]
    assert "24 review steps, 15 minutes" in captured["text"]
