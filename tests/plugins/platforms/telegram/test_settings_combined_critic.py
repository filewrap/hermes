"""Critic regressions for combined settings screens and the time picker."""
from __future__ import annotations

import re
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.platforms.telegram.personal_settings_ui import TelegramPersonalSettingsUI


@dataclass(frozen=True)
class Source:
    chat_id: str = "123"
    user_id: str = "123"
    user_name: str = "Owner"
    thread_id: str | None = None
    chat_type: str = "dm"
    profile: str | None = None


class Event:
    def __init__(self, message_id=55):
        self.message_id = message_id
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text or "")


class FakeAdapter:
    def __init__(self, home):
        self._client = object()
        self.gateway_runner = SimpleNamespace(
            _resolve_profile_home_for_source=lambda _source: home)

    def _peer_for(self, chat_id):
        return chat_id

    async def _mtproto_rich_request(self, request):
        return SimpleNamespace(id=99)

    @staticmethod
    def _sent_message_id(response):
        return str(response.id)


def _ui(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "platforms:\n  telegram:\n    footer_badges: true\n")
    ui = TelegramPersonalSettingsUI(FakeAdapter(tmp_path))
    state = ui._new_state(Source(), tmp_path, message_id=55)
    state["is_owner"] = True
    state["user_name"] = "Owner"
    captured = []

    async def fake_edit(state, text, markup, **kwargs):
        captured.append((text, markup))

    ui._edit = fake_edit
    ui._sync_digest_job = AsyncMock()
    ui._sync_dream_job = AsyncMock()
    return ui, state, captured


def _labels(markup):
    return [getattr(getattr(w, "button", w), "text", "")
            for row in markup.rows for w in row.buttons]


def _row_labels(text):
    return re.findall(r"<td><b>([^<]+)</b>", text)


def test_home_badge_order_is_data_driven_and_subrows_stay_with_parents(tmp_path):
    ui, state, _ = _ui(tmp_path)
    for no_buttons in (False, True):
        text, markup = ui._home_view(state, no_buttons=no_buttons)
        labels = _row_labels(text)
        # none -> new -> beta, stable inside each group.
        assert labels.index("File downloads") < labels.index("Triggers")
        assert labels.index("Compression engine") < labels.index("Streaming response")
        # Sub-rows inherit the parent group and sit directly below it.
        assert labels[labels.index("Autonomous mode") + 1] == "Autonomous badges"
        assert labels[labels.index("Footer badges") + 1] == "New style"
        if no_buttons:
            assert markup is None
            assert ">new</tg-button>" not in text
            assert ">beta</tg-button>" not in text


def test_order_helper_ignores_badge_words_inside_html():
    from plugins.platforms.telegram.personal_settings_ui import _order_home_rows

    entries = [
        ("beta", ("Beta row", "x", "", ">new<")),
        (None, ("Plain >beta< row", ">new<", "", ">beta<")),
        ("new", ("New row", "x", "", ">beta<")),
        (None, ("Plain two", "x", "")),
    ]
    assert [row[0] for row in _order_home_rows(entries)] == [
        "Plain >beta< row", "Plain two", "New row", "Beta row"]


def test_time_parser_nightly_trailing_schedule_and_dot_rejection():
    from plugins.platforms.telegram.time_picker import parse_time_input

    assert parse_time_input("nightly 11") == "23:00"
    assert parse_time_input("nightly 11:30") == "23:30"
    assert parse_time_input("11 nightly") == "23:00"
    assert parse_time_input("every night at 12") == "00:00"
    assert parse_time_input("nightly 3") == "03:00"
    assert parse_time_input("9pm daily") == "21:00"
    assert parse_time_input("9:30 PM daily") == "21:30"
    assert parse_time_input("at 9pm every day") == "21:00"
    assert parse_time_input("daily 9") == "09:00"
    # A dot is not a time separator here: 9.30 could be a decimal/date.
    assert parse_time_input("9.30") is None
    assert parse_time_input("9.30pm") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["digest", "dream"])
async def test_enter_time_cancel_callback_clears_pending(tmp_path, kind):
    ui, state, captured = _ui(tmp_path)
    source = Source()
    assert await ui.handle_callback(Event(), source, f"ps:{state['id']}:{kind}-enter-time")
    assert state["pending_mode"] == f"{kind}-time"
    assert ui._pending
    # The Cancel button on the Enter-time screen points at the kind screen.
    assert await ui.handle_callback(Event(), source, f"ps:{state['id']}:{kind}")
    assert state["pending_mode"] is None
    assert not ui._pending
    # A later plain message is not swallowed as a time.
    assert await ui.handle_message(SimpleNamespace(message=None), source, "9pm") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("action,needle", [
    ("learnings", "<h1>Learnings</h1>"),
    ("learning", "<h1>Learnings</h1>"),
    ("overview", "<h1>Learnings</h1>"),
    ("your-data", "# Your data"),
    ("export", "# Your data"),
    ("digest-enter-time", "# Digest time"),
    ("dream-enter-time", "# Dream Mode time"),
])
async def test_callback_dispatch_combined_and_enter_time(tmp_path, action, needle):
    ui, state, captured = _ui(tmp_path)
    assert await ui.handle_callback(Event(), Source(), f"ps:{state['id']}:{action}")
    assert needle in captured[-1][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,value", [("digest", "21:00"), ("dream", "23:00")])
async def test_callback_dispatch_time_presets(tmp_path, kind, value):
    ui, state, captured = _ui(tmp_path)
    assert await ui.handle_callback(
        Event(), Source(), f"ps:{state['id']}:{kind}-time-set:{value}")
    assert value in (tmp_path / "config.yaml").read_text()


@pytest.mark.asyncio
async def test_learnings_toggle_stays_on_learnings(tmp_path):
    ui, state, captured = _ui(tmp_path)
    assert await ui.handle_callback(Event(), Source(), f"ps:{state['id']}:learnings")
    assert await ui.handle_callback(Event(), Source(), f"ps:{state['id']}:learning-toggle")
    assert "<h1>Learnings</h1>" in captured[-1][0]
    assert "<td><b>Self-learning</b></td><td>Off</td>" in captured[-1][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("action,needle,canonical", [
    ("overview", "<h1>Learnings</h1>", "learnings"),
    ("learning", "<h1>Learnings</h1>", "learnings"),
    ("learnings", "<h1>Learnings</h1>", "learnings"),
    ("export", "# Your data", "your-data"),
    ("your-data", "# Your data", "your-data"),
])
async def test_old_and_new_frame_restore(tmp_path, action, needle, canonical):
    ui, _state, captured = _ui(tmp_path)
    assert await ui.restore_control_frame(Source(), "55", {
        "kind": "personal", "action": action, "page": 0})
    assert needle in captured[-1][0]
    restored = ui._states[max(ui._states)]
    assert restored["control_action"] == canonical


def test_rich_combined_screens_have_no_duplicate_rows_or_buttons():
    from plugins.platforms.telegram.rich_ui import (
        import_prompt_view, learnings_view, your_data_view)

    text, _ = learnings_view({
        "personal_skills": ["a"], "selected_skills": ["a", "b"],
        "selected_mcp_servers": [], "search_instructions": "x",
    }, 7)
    labels = _row_labels(text)
    assert len(labels) == len(set(labels))
    assert "Private skill library" in labels and "Selected skills" in labels

    _text, markup = your_data_view(7)
    assert len(_labels(markup)) == len(set(_labels(markup)))
    _text, markup = import_prompt_view(7)
    # One way back to Your data, not Cancel plus a duplicate Back.
    assert _labels(markup) == ["Cancel"]


@pytest.mark.asyncio
async def test_fallback_combined_screens_no_duplicates_and_toggle_stays(monkeypatch):
    from plugins.platforms.telegram import telegram_user_settings as fallback
    from plugins.platforms.telegram import telegram_user_settings_store as store

    settings = {**store.DEFAULT_SETTINGS, "skills": ["research"],
                "mcp_servers": ["docs"], "instructions": {"search": "abc"}}
    monkeypatch.setattr(fallback, "inline_markup", lambda rows: rows)
    _text, rows = fallback._settings_view(settings)
    labels = [button[0] for row in rows for button in row]
    callbacks = [button[1] for row in rows for button in row]
    assert labels.count("Learnings") == 1 and "Self-learning" not in labels
    assert len(callbacks) == len(set(callbacks))

    monkeypatch.setattr(fallback, "_load", AsyncMock(return_value=dict(settings)))
    monkeypatch.setattr(fallback, "_update", AsyncMock())
    editor = AsyncMock()
    monkeypatch.setattr(fallback, "_edit_or_send", editor)
    source = SimpleNamespace(chat_type="dm", user_id="77", chat_id="77")
    event = SimpleNamespace(answer=AsyncMock(), message_id=55)
    adapter = SimpleNamespace()

    for action in ("learning", "overview", "learnings"):
        assert await fallback.handle_user_settings_callback(
            adapter, event, source, f"hm:user:{action}")
        text, rows = editor.await_args.args[3:5]
        assert text.count("**Selected skills:**") == 1
        assert "Saved personal skills" not in text
        labels = [button[0] for row in rows for button in row]
        assert "Learnings" not in labels  # no self-loop button

    assert await fallback.handle_user_settings_callback(
        adapter, event, source, "hm:user:learningtoggle")
    text, _rows = editor.await_args.args[3:5]
    assert "# Learnings" in text and "**Selected skills:**" in text
    assert "**Last preference update:**" in text

    for action in ("yourdata", "export", "import"):
        if action == "import":
            monkeypatch.setattr(fallback, "_start_input", AsyncMock())
        if action == "export":
            monkeypatch.setattr(fallback, "_send_export", AsyncMock())
        assert await fallback.handle_user_settings_callback(
            adapter, event, source, f"hm:user:{action}")
    text, rows = editor.await_args.args[3:5]
    # editor last saw yourdata (export/import are separate flows)
    assert "# Your data" in text
    labels = [button[0] for row in rows for button in row]
    assert labels == ["Export JSON", "Import JSON", "‹ Personal settings"]
    assert "personal preferences" in text.lower()


@pytest.mark.asyncio
async def test_dream_limits_wording_names_downstream_budget(tmp_path):
    ui, state, captured = _ui(tmp_path)
    await ui._show_dream(state)
    text = captured[-1][0]
    assert "24 review steps, 15 minutes" in text
    assert "background-review input-token budget" in text
    assert "no Dream token cap" in text
