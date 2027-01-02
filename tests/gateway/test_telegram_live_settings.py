"""Live Voice settings card contracts: views, dispatch, config, search.

No network, no live call: a fake adapter captures card edits, a fake
manager stands in for probe/status, and config writes land in a temp
profile home through the real atomic writer.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli.config import read_user_config_raw
from plugins.platforms.telegram.live_settings_ui import TelegramLiveSettingsUI

SECRET_SESSION = "1BVtsOL0Bu5FAKESESSIONSTRING0123456789abcd"
SECRET_KEY = "AIzaFAKEKEY0123456789"


class _FakeManager:
    def __init__(self, *, authorized=True, assistant="@helper"):
        self.authorized = authorized
        self.assistant = assistant

    def status(self):
        return {
            "state": "idle", "ready": True, "chat_title": "",
            "session_saved": True, "gemini_key_present": True,
            "token_url_present": False,
        }

    async def probe_status(self):
        return {
            "state": "idle", "ready": self.authorized,
            "session_saved": True, "session_authorized": self.authorized,
            "assistant": self.assistant if self.authorized else "",
            "session_error": "" if self.authorized else "Session is not authorized.",
            "gemini_key_present": True, "token_url_present": False,
            "bridge_blocked_reason": None, "blocked_reason": None,
            "chat_title": "",
        }


class _FakeClient:
    def __init__(self):
        self.deleted = []

    async def delete_messages(self, peer, ids):
        self.deleted.append((peer, ids))


class _FakeAdapter:
    def __init__(self, home, manager=None):
        self.home = Path(home)
        self.gateway_runner = SimpleNamespace(
            _resolve_profile_home_for_source=lambda source: self.home)
        self._client = _FakeClient()
        self._live_voice_manager = manager or _FakeManager()
        self.sent = []
        self.requests = []
        self.voice_sent = []

    async def send_voice(self, chat_id, audio_path, caption=None):
        self.voice_sent.append((chat_id, audio_path, caption))

    async def send(self, chat_id, text, reply_to=None, metadata=None):
        self.sent.append((chat_id, text))

    def _peer_for(self, chat_id):
        from telethon import types
        return types.InputPeerUser(int(chat_id), 0)

    async def _mtproto_rich_request(self, request):
        self.requests.append(request)
        return SimpleNamespace(id=555)

    @staticmethod
    def _sent_message_id(response):
        return str(response.id)


def _source(user_id=1, chat_id=1, chat_type="dm"):
    return SimpleNamespace(
        user_id=user_id, chat_id=chat_id, chat_type=chat_type,
        thread_id=None, profile="", user_name="Owner")


def _ui(tmp_path, manager=None, config=""):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    if config:
        (home / "config.yaml").write_text(config, encoding="utf-8")
    adapter = _FakeAdapter(home, manager)
    ui = TelegramLiveSettingsUI(adapter)
    edits = []

    async def capture_edit(state, text, markup, rich_format="auto"):
        edits.append((text, markup))

    ui._edit = capture_edit
    ui.edits = edits
    return ui, adapter, home


async def _open(ui, source=None):
    source = source or _source()
    assert await ui.open(source, message_id=101) is True
    state = list(ui._states.values())[-1]
    return source, state


class _Event:
    def __init__(self, message_id=101):
        self.message_id = message_id
        self.answers = []
        self.message = SimpleNamespace(id=202)

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))


async def _tap(ui, source, state, action):
    event = _Event()
    assert await ui.handle_callback(
        event, source, f"lv:{state['id']}:{action}") is True
    return event


def _last_text(ui):
    return ui.edits[-1][0]


def _payloads(ui):
    markup = ui.edits[-1][1]
    payloads = []
    for row in markup.rows:
        for wrapped in row.buttons:
            button = getattr(wrapped, "button", wrapped)
            data = getattr(getattr(button, "type", None), "data", b"") \
                or getattr(button, "data", b"")
            payloads.append(data.decode() if isinstance(data, bytes) else str(data))
    return payloads


def _labels(ui):
    markup = ui.edits[-1][1]
    labels = []
    for row in markup.rows:
        for wrapped in row.buttons:
            button = getattr(wrapped, "button", wrapped)
            labels.append(str(getattr(button, "text", "") or ""))
    return labels


def _config(home):
    return read_user_config_raw(Path(home) / "config.yaml").get("voice_live") or {}


@pytest.mark.asyncio
async def test_home_status_summary_badges_and_italic_footer(tmp_path):
    ui, _adapter, _home = _ui(tmp_path, config=(
        "voice_live:\n"
        "  model: gemini-4-live\n"
        "  voice: Kore\n"
        "  last_self_test: {ok: true, summary: ready for /live, at: '2026-12-08 09:00 UTC'}\n"))
    source, state = await _open(ui)
    text = _last_text(ui)
    assert "Live Voice" in text
    assert "idle · ready" in text
    assert "gemini-4-live" in text
    assert "Kore" in text
    assert "Passed · ready for /live" in text
    # new on transport/model/persona/features; idle is the status badge.
    assert text.count('data="badge:new"') == 4
    assert 'data="badge:idle"' in text
    assert "Diagnostics" not in text
    assert "<th>Actions</th>" not in text
    # Page indexation is italic, never bold.
    assert "<i>Page 1 of 1" in text
    assert "<b>Page" not in text and "**Page" not in text
    assert any(p.endswith(":transport") for p in _payloads(ui))
    labels = _labels(ui)
    assert "Transport · Gemini" in labels
    assert "Model · 4-live" in labels
    assert "Voice · Kore" in labels
    assert "Persona · Default Isha" in labels
    await _tap(ui, source, state, "guide")
    assert "Live Voice guide" in _last_text(ui)
    assert "Setup, step by step" in _last_text(ui)


@pytest.mark.asyncio
async def test_fresh_open_sends_card_and_binds_message(tmp_path):
    ui, adapter, _home = _ui(tmp_path)
    assert await ui.open(_source(), reply_to=9) is True
    assert adapter.requests
    assert next(iter(ui._states.values()))["message_id"] == "555"


@pytest.mark.asyncio
async def test_selected_first_current_badge_and_voice_pagination(tmp_path):
    ui, _adapter, _home = _ui(tmp_path, config=(
        "voice_live:\n  model: gemini-4-live\n  voice: Kore\n"))
    source, state = await _open(ui)
    await _tap(ui, source, state, "model")
    text = _last_text(ui)
    assert text.index("gemini-4-live") < text.index("gemini-3.8-live")
    assert 'data="badge:current"' in text
    await _tap(ui, source, state, "voice:0")
    text = _last_text(ui)
    assert text.index("Kore") < text.index("Sulafat")
    assert "<i>Page 1 of 4" in text
    await _tap(ui, source, state, "voice:1")
    assert "<i>Page 2 of 4" in _last_text(ui)
    # Tap a voice for its detail page, then Set persists the choice.
    await _tap(ui, source, state, "voice-detail:0")
    assert "Preview" in _last_text(ui) or any(
        p.endswith(":voice-preview:0") for p in _payloads(ui))
    await _tap(ui, source, state, "voice-select:0")
    assert _config(_home)["voice"] == "Sulafat"
    await _tap(ui, source, state, "model:0")
    await _tap(ui, source, state, "model-select:0")
    assert _config(_home)["model"] == "gemini-3.8-live"


@pytest.mark.asyncio
async def test_transport_select_and_secret_inputs_write_only(tmp_path):
    ui, adapter, home = _ui(tmp_path)
    source, state = await _open(ui)
    await _tap(ui, source, state, "transport")
    await _tap(ui, source, state, "transport-select:ephemeral_token")
    assert _config(home)["transport"] == "ephemeral_token"
    text = _last_text(ui)
    assert text.index("<b>Luvi</b>") < text.index("<b>Gemini</b>")
    assert 'data="badge:current"' in text

    await _tap(ui, source, state, "input:api-key")
    assert await ui.handle_message(_Event(), source, SECRET_KEY) is True
    assert _config(home)["gemini_api_key"] == SECRET_KEY
    assert all(SECRET_KEY not in text for text, _m in ui.edits)
    assert adapter._client.deleted  # secret message removed best-effort

    await _tap(ui, source, state, "input:token-url")
    assert await ui.handle_message(_Event(), source, "not a url") is True
    assert "token_url" not in _config(home)
    assert await ui.handle_message(
        _Event(), source, "https://tokens.example.test/mint") is True
    assert _config(home)["token_url"] == "https://tokens.example.test/mint"
    assert all("tokens.example.test" not in text for text, _m in ui.edits)


@pytest.mark.asyncio
async def test_session_replace_and_test_reports_authorized_as(tmp_path):
    ui, _adapter, home = _ui(tmp_path)
    source, state = await _open(ui)
    await _tap(ui, source, state, "session")
    await _tap(ui, source, state, "input:session")
    assert await ui.handle_message(_Event(), source, SECRET_SESSION) is True
    assert _config(home)["assistant_session_string"] == SECRET_SESSION
    assert all(SECRET_SESSION not in text for text, _m in ui.edits)
    await _tap(ui, source, state, "test-session")
    assert "Session authorized as @helper" in _last_text(ui)
    await _tap(ui, source, state, "home")
    assert "Authorized as @helper" in _last_text(ui)


@pytest.mark.asyncio
async def test_behaviour_toggles_and_max_minutes_persist(tmp_path):
    ui, _adapter, home = _ui(tmp_path)
    source, state = await _open(ui)
    await _tap(ui, source, state, "behaviour")
    await _tap(ui, source, state, "toggle:self_mute")
    assert _config(home)["behaviour"]["self_mute"] is False  # default on
    await _tap(ui, source, state, "toggle:greet_on_join")
    behaviour = _config(home)["behaviour"]
    assert behaviour["greet_on_join"] is False
    assert behaviour["self_mute"] is False  # sibling keys survive
    await _tap(ui, source, state, "input:max-minutes")
    assert await ui.handle_message(_Event(), source, "99999") is True
    assert "max_minutes" not in _config(home)
    assert await ui.handle_message(_Event(), source, "45") is True
    assert _config(home)["max_minutes"] == 45


@pytest.mark.asyncio
async def test_search_scoped_to_card_and_view_only(tmp_path):
    ui, _adapter, _home = _ui(tmp_path)
    source_a, state_a = await _open(ui, _source(user_id=1, chat_id=1))
    source_b, state_b = await _open(ui, _source(user_id=2, chat_id=2))

    await _tap(ui, source_a, state_a, "model:0")
    await _tap(ui, source_a, state_a, "search:model")
    assert await ui.handle_message(_Event(), source_a, "translate") is True
    text = _last_text(ui)
    assert "gemini-4-live-translate" in text
    assert "gemini-3.8-live<" not in text

    # The other card is untouched, and so is this card's voice list.
    await _tap(ui, source_b, state_b, "model:0")
    assert "gemini-3.8-live" in _last_text(ui)
    await _tap(ui, source_a, state_a, "voice:0")
    assert "Sulafat" in _last_text(ui)

    # Home search filters settings rows; clearing restores them.
    await _tap(ui, source_a, state_a, "home")
    await _tap(ui, source_a, state_a, "search:home")
    assert await ui.handle_message(_Event(), source_a, "transport") is True
    text = _last_text(ui)
    assert "Transport" in text and "Behaviour" not in text
    await _tap(ui, source_a, state_a, "clearsearch:home")
    assert "Behaviour" in _last_text(ui)


@pytest.mark.asyncio
async def test_badge_taps_are_locked_toasts_without_rotation(tmp_path):
    ui, _adapter, _home = _ui(tmp_path)
    source, state = await _open(ui)
    for kind, toast in (("new", "new function — enjoy"),
                        ("beta", "beta function — enjoy"),
                        ("current", ":) current session")):
        before = state["id"]
        event = await _tap(ui, source, state, f"badge:{kind}")
        assert event.answers == [((toast,), {"alert": False})]
        assert state["id"] == before


@pytest.mark.asyncio
async def test_diagnostics_removed_stale_button_lands_home(tmp_path):
    ui, _adapter, _home = _ui(tmp_path)
    source, state = await _open(ui)
    await _tap(ui, source, state, "diagnostics")
    text = _last_text(ui)
    assert "Diagnostics moved: use /live test." in text
    assert "Live Voice" in text


@pytest.mark.asyncio
async def test_open_group_and_dm_owner_only(tmp_path, monkeypatch):
    ui, adapter, _home = _ui(tmp_path)
    # Group opens fully; callbacks work there too.
    group = _source(chat_type="group", chat_id=-100)
    assert await ui.open(group, message_id=101) is True
    state = list(ui._states.values())[-1]
    await _tap(ui, group, state, "model:0")
    assert "gemini-3.8-live" in _last_text(ui)
    # A non-owner tap on the owner's card is refused plainly.
    event = await _tap(ui, _source(user_id=9, chat_id=-100,
                                   chat_type="group"), state, "home")
    assert event.answers and "owner-only" in event.answers[0][0][0]
    monkeypatch.setattr(
        TelegramLiveSettingsUI, "_is_owner_actor",
        lambda self, source, home: False)
    assert await ui.open(_source()) is False
    assert "owner-only" in adapter.sent[-1][1]
    assert await ui.open(_source(chat_type="group", chat_id=-100)) is False


@pytest.mark.asyncio
async def test_pending_input_ignores_other_chats_and_commands(tmp_path):
    ui, _adapter, home = _ui(tmp_path)
    source, state = await _open(ui)
    await _tap(ui, source, state, "input:api-key")
    # Another user/chat cannot feed this card's pending input.
    assert await ui.handle_message(
        _Event(), _source(user_id=9, chat_id=9), SECRET_KEY) is False
    assert "gemini_api_key" not in _config(home)
    # A slash command cancels the pending input instead of being saved.
    assert await ui.handle_message(_Event(), source, "/live status") is False
    assert await ui.handle_message(_Event(), source, SECRET_KEY) is False
    assert "gemini_api_key" not in _config(home)


@pytest.mark.asyncio
async def test_adapter_wiring_lazy_entry_and_multiuser_gate(tmp_path, monkeypatch):
    from gateway.config import PlatformConfig
    from plugins.platforms.telegram.telethon_adapter import TelethonAdapter

    adapter = TelethonAdapter(PlatformConfig(enabled=True, token="123:fake"))
    ui = adapter._live_settings_ui()
    assert adapter._live_settings_ui() is ui

    opened = []

    async def fake_open(source, **kwargs):
        opened.append((source, kwargs))
        return True

    monkeypatch.setattr(ui, "open", fake_open)
    source = _source()
    assert await adapter.open_live_settings(source, reply_to=7) is True
    assert opened == [(source, {"reply_to": 7, "message_id": None,
                                 "invocation_message_id": None})]
    assert await adapter.open_live_settings() is False

    # Multiuser classification: lv: is owner + DM only.
    import gateway.mongo_multiuser as multiuser
    monkeypatch.setattr(multiuser, "enabled", lambda home: True)
    monkeypatch.setattr(multiuser, "owner_user_id", lambda home: "1")
    monkeypatch.setattr(adapter, "_multiuser_home", lambda source: str(tmp_path))
    monkeypatch.setattr(adapter, "_authorized", lambda source: True)

    async def non_owner_source(event):
        return _source(user_id=2, chat_id=2)

    monkeypatch.setattr(adapter, "_source", non_owner_source)
    event = _Event()
    event.data = b"lv:1:home"
    await adapter._on_callback_query(event)
    assert event.answers and "not authorized" in event.answers[0][0][0]

    async def owner_source(event):
        return _source(user_id=1, chat_id=1)

    monkeypatch.setattr(adapter, "_source", owner_source)
    event = _Event()
    event.data = b"lv:999:home"
    await adapter._on_callback_query(event)
    # Past the gate, the card itself answers (expired state toast).
    assert event.answers and "expired" in event.answers[0][0][0]


@pytest.mark.asyncio
async def test_model_details_types_facts_no_actions_column(tmp_path):
    ui, _adapter, _home = _ui(tmp_path)
    source, state = await _open(ui)
    await _tap(ui, source, state, "model:0")
    text = _last_text(ui)
    assert "<th>Actions</th>" not in text
    assert "standard" in text and "65k TPM" in text
    assert "thinking" in text and "transcribe" in text
    assert "translate" in text and "20k TPM" in text
    assert "not documented" in text
    labels = _labels(ui)
    assert "gemini-3.8-live" in labels  # name-only button, selected on top
    assert not any(label.startswith(("Select ", "Selected ")) for label in labels)
    assert "← Back to Live Voice" in labels
    await _tap(ui, source, state, "model:1")
    assert "Luvi token model" in _last_text(ui)
    for view in ("voice:0", "persona", "features", "behaviour",
                 "transport", "session"):
        await _tap(ui, source, state, view)
        assert "<th>Actions</th>" not in _last_text(ui), view


@pytest.mark.asyncio
async def test_persona_select_first_edit_and_features_toggles(tmp_path):
    ui, _adapter, home = _ui(tmp_path, config="voice_live:\n  persona: blunt\n")
    source, state = await _open(ui)
    await _tap(ui, source, state, "persona")
    text = _last_text(ui)
    assert text.index("Blunt") < text.index("Default Isha")
    assert 'data="badge:current"' in text
    assert "Funny/Bakchod" in text and "Strict Teacher" in text
    assert "Calm/Night" in text and "Custom" in text
    await _tap(ui, source, state, "persona-select:funny")
    assert _config(home)["persona"] == "funny"
    await _tap(ui, source, state, "persona-edit:custom")
    assert await ui.handle_message(_Event(), source, "Talk like a pirate.") is True
    assert _config(home)["persona_texts"]["custom"] == "Talk like a pirate."

    await _tap(ui, source, state, "features")
    text = _last_text(ui)
    assert "Grounding" in text and "5k" in text
    assert text.count('data="badge:beta"') == 3  # name/auto/vision
    await _tap(ui, source, state, "feature-toggle:grounding")
    await _tap(ui, source, state, "feature-toggle:name_trigger")
    await _tap(ui, source, state, "feature-toggle:auto_join")
    await _tap(ui, source, state, "feature-toggle:vision")
    await _tap(ui, source, state, "feature-toggle:translate_mode")
    cfg = _config(home)
    assert cfg["grounding"] is True and cfg["name_trigger"] is True
    assert cfg["auto_join"] is True and cfg["vision"] is True
    assert cfg["translate_mode"] is True
    await _tap(ui, source, state, "input:translate-language")
    assert await ui.handle_message(_Event(), source, "Hindi") is True
    assert _config(home)["translate_language"] == "Hindi"

    await _tap(ui, source, state, "behaviour")
    assert "Announce participants" in _last_text(ui)
    await _tap(ui, source, state, "toggle:announce_participants")
    assert _config(home)["behaviour"]["announce_participants"] is False


@pytest.mark.asyncio
async def test_voice_preview_cache_hit_and_miss_plain_note(tmp_path, monkeypatch):
    ui, adapter, home = _ui(tmp_path)
    previews = home / "voice" / "previews"
    previews.mkdir(parents=True)
    (previews / "Sulafat.ogg").write_bytes(b"fake-ogg")
    source, state = await _open(ui)
    await _tap(ui, source, state, "voice-detail:0")
    await _tap(ui, source, state, "voice-preview:0")
    assert adapter.voice_sent and adapter.voice_sent[0][1].endswith("Sulafat.ogg")
    assert "Preview sent for Sulafat." in _last_text(ui)

    async def no_generate(state_, voice, path):
        return "quota exceeded on the Luvi/Gemini transport."

    monkeypatch.setattr(ui, "_generate_preview", no_generate)
    await _tap(ui, source, state, "voice-detail:1")
    await _tap(ui, source, state, "voice-preview:1")
    assert "Preview for Zephyr could not be generated: quota" in _last_text(ui)
    assert any(p.endswith(":voice-select:1") for p in _payloads(ui))


@pytest.mark.asyncio
async def test_voice_list_play_preview_buttons_and_notice_caption(tmp_path):
    ui, adapter, home = _ui(tmp_path)
    previews = home / "voice" / "previews"
    previews.mkdir(parents=True)
    (previews / "Sulafat.ogg").write_bytes(b"fake-ogg")
    source, state = await _open(ui)
    await _tap(ui, source, state, "voice")
    payloads = _payloads(ui)
    assert any(p.endswith(":voice-preview:0") for p in payloads)
    assert any(p.endswith(":voice-detail:0") for p in payloads)
    assert not any(p.endswith(":voice-select:0") for p in payloads)
    # Play from the list: new notice with detail caption + voice note,
    # then the detail card (where Set lives).
    await _tap(ui, source, state, "voice-preview:0")
    assert adapter.voice_sent
    caption = adapter.voice_sent[0][2]
    assert "Sulafat preview" in caption and "Warm" in caption
    assert any(p.endswith(":voice-select:0") for p in _payloads(ui))


def test_lease_notices_suppressed_only_during_live_call(monkeypatch):
    from gateway.run_turn_progress import _live_voice_lease_notice_suppressed
    import plugins.platforms.telegram.live_voice.manager as mgr

    class _Mgr:
        def __init__(self, state, chat_id):
            self._s = {"state": state, "chat_id": chat_id}

        def status(self):
            return self._s

    wait = "⏳ Another Hermes process is using this session; waiting..."
    free = "Session is free; loading the latest transcript..."
    monkeypatch.setattr(mgr, "get_manager", lambda: _Mgr("speaking", -1001))
    assert _live_voice_lease_notice_suppressed(wait, -1001)
    assert _live_voice_lease_notice_suppressed(free, "-1001")
    assert not _live_voice_lease_notice_suppressed(wait, -2002)
    assert not _live_voice_lease_notice_suppressed("other status", -1001)
    monkeypatch.setattr(mgr, "get_manager", lambda: _Mgr("idle", -1001))
    assert not _live_voice_lease_notice_suppressed(wait, -1001)


@pytest.mark.asyncio
async def test_personal_settings_live_row_handoff_same_message(tmp_path):
    from plugins.platforms.telegram.personal_settings_ui import (
        TelegramPersonalSettingsUI,
    )
    _ui_obj, adapter, home = _ui(tmp_path)
    personal = TelegramPersonalSettingsUI(adapter)
    source = _source()
    state = personal._new_state(source, home, message_id=101)
    state["user_name"] = "Owner"
    text, _markup = personal._home_view(state)
    assert "Live Voice" in text
    assert 'data="badge:new"' in text
    assert f"ps:{state['id']}:live" in text

    opened = []

    class _Live:
        async def open(self, src, **kwargs):
            opened.append((src, kwargs))
            return True

    adapter._live_settings_ui = lambda: _Live()
    await personal._dispatch_action(state, source, _Event(), "live")
    assert opened and opened[0][1]["message_id"] == "101"
    assert opened[0][1]["from_personal"] is True


def test_live_status_and_test_cards_plain_lines():
    from gateway.slash_commands import GatewaySlashCommandsMixin as M
    result = {
        "state": "live", "participants": ["A", "B"], "chat_title": "Group",
        "chat_id": -100, "model": "gemini-3.8-live", "voice": "Kore",
        "transport": "api_key", "persona": "funny",
    }
    html = M._live_status_html(result)
    assert 'data="badge:running"' in html
    assert html.count("badge:") == 1  # running/idle is the only badge
    text = M._live_status_text(result)
    assert "Participants:** 2" in text
    assert "Group (-100)" in text
    assert "Funny/Bakchod" in text
    idle = M._live_status_html({"state": "idle"})
    assert 'data="badge:idle"' in idle and "unknown" in idle
    test_text = M._live_test_text({
        "ready": True, "session_authorized": True, "assistant": "@helper",
        "gemini_key_present": True, "model": "gemini-3.8-live",
        "voice": "Kore"})
    assert "passed" in test_text and "authorized as @helper" in test_text
    assert "Credential:** present" in test_text


def test_live_schedule_parsing():
    from gateway.slash_commands import GatewaySlashCommandsMixin as M
    assert M._parse_live_schedule("", "-100") == {"operation": "list"}
    assert M._parse_live_schedule("list", "-100") == {"operation": "list"}
    assert M._parse_live_schedule("cancel abc1", "-100") == {
        "operation": "cancel", "schedule_id": "abc1"}
    assert "error" in M._parse_live_schedule("cancel", "-100")
    parsed = M._parse_live_schedule("tomorrow 18:30 -100999", "-100")
    assert parsed == {"operation": "add", "when": "tomorrow 18:30",
                      "chat_id": "-100999"}
    parsed = M._parse_live_schedule("in 30m", "-100")
    assert parsed["chat_id"] == "-100" and parsed["when"] == "in 30m"


@pytest.mark.asyncio
async def test_schedule_action_manager_and_config_fallback(tmp_path):
    from tools.live_voice_tool import parse_schedule_when, schedule_action
    at, repeat = parse_schedule_when("in 30m daily", now=1_000_000)
    assert at == 1_000_000 + 1800 and repeat == "daily"
    with pytest.raises(ValueError):
        parse_schedule_when("whenever")
    with pytest.raises(ValueError):
        parse_schedule_when("2020-01-01 10:00")

    class _Manager:
        def __init__(self):
            self.entries = []

        def add_schedule(self, chat_id, at, chat_title="", repeat=""):
            entry = {"id": "abc1", "chat_id": chat_id, "at": at,
                     "chat_title": chat_title, "repeat": repeat,
                     "enabled": True}
            self.entries.append(entry)
            return entry

        def list_schedules(self):
            return list(self.entries)

        def cancel_schedule(self, schedule_id):
            before = len(self.entries)
            self.entries = [e for e in self.entries if e["id"] != schedule_id]
            return len(self.entries) != before

    manager = _Manager()
    added = await schedule_action(
        manager, {"operation": "add", "when": "in 30m"}, chat_id="-100")
    assert added["ok"] and added["schedule"]["id"] == "abc1"
    listed = await schedule_action(manager, {"operation": "list"})
    assert listed["lines"] and "abc1" in listed["lines"][0]
    assert (await schedule_action(
        manager, {"operation": "cancel", "schedule_id": "abc1"}))["ok"]
    assert "error" in await schedule_action(
        manager, {"operation": "cancel", "schedule_id": "nope"})
    assert "error" in await schedule_action(
        manager, {"operation": "add", "when": "whenever"}, chat_id="-100")

    # No manager methods: global voice_live.schedules config directly.
    home = tmp_path / "home"
    home.mkdir()
    bare = SimpleNamespace(_resolve_home=lambda: home)
    added = await schedule_action(
        bare, {"operation": "add", "when": "in 2h"}, chat_id="-100")
    assert added["ok"]
    cfg = read_user_config_raw(home / "config.yaml")["voice_live"]
    assert cfg["schedules"][0]["chat_id"] == -100
    listed = await schedule_action(bare, {"operation": "list"})
    assert listed["schedules"]
