"""Card lifecycle: 45-minute soft expiry, status-first refresh, Close deletes."""
import time
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.telegram_personal_settings import load_personal_settings
from plugins.platforms.telegram import card_lifecycle as cards
from plugins.platforms.telegram.personal_settings_ui import TelegramPersonalSettingsUI


@dataclass(frozen=True)
class Source:
    chat_id: str = "123"
    user_id: str = "123"
    user_name: str = "Test User"
    thread_id: str | None = None
    chat_type: str = "dm"
    profile: str | None = None


class CallbackEvent:
    def __init__(self, message_id):
        self.message_id = message_id
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text or "")


class FakeAdapter:
    def __init__(self, home):
        self._client = SimpleNamespace(delete_messages=AsyncMock())
        self.edits = []
        self.deleted = []
        self.gateway_runner = SimpleNamespace(
            _resolve_profile_home_for_source=lambda _source: home)

    def _peer_for(self, chat_id):
        return chat_id

    async def _mtproto_rich_request(self, request):
        self.edits.append(request)
        return SimpleNamespace(id=999)

    @staticmethod
    def _sent_message_id(response):
        return str(response.id)

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((str(chat_id), str(message_id)))
        return True


def test_card_ttl_is_45_minutes_and_soft():
    assert cards.CARD_TTL_SECONDS == 45 * 60
    assert cards.card_expired(1000.0, now=1000.0 + cards.CARD_TTL_SECONDS) is False
    assert cards.card_expired(1000.0, now=1000.0 + cards.CARD_TTL_SECONDS + 1) is True


def test_close_authorization_exact_reasons():
    dm = Source()
    assert cards.close_refusal_reason(dm, card_user_id="123") is None
    assert cards.close_refusal_reason(dm, card_user_id="999") == (
        "This card belongs to another account; only that account can close it "
        "in a private chat.")
    group = Source(chat_id="-1001", chat_type="group")
    assert cards.close_refusal_reason(group, is_owner=True) is None
    assert cards.close_refusal_reason(group, is_allowed=True) is None
    assert cards.close_refusal_reason(group) == (
        "Only the profile owner or an allowed user can close this card in a group.")


@pytest.mark.asyncio
async def test_expired_settings_tap_refreshes_status_instead_of_refusing(tmp_path):
    adapter = FakeAdapter(tmp_path)
    ui = TelegramPersonalSettingsUI(adapter)
    source = Source()
    state = ui._new_state(source, tmp_path, message_id=55)
    state["user_name"] = source.user_name
    state["created_at"] = time.monotonic() - cards.CARD_TTL_SECONDS - 60
    event = CallbackEvent(55)
    assert await ui.handle_callback(event, source, f"ps:{state['id']}:memory-off")
    # Status-check-first: the stale toggle did not run, the card re-rendered
    # with current status and re-armed; no expiry refusal was answered.
    assert load_personal_settings(tmp_path, source.user_id).get("memory_enabled", True) is True
    assert adapter.edits
    assert all("expired" not in answer.lower() for answer in event.answers)
    assert not cards.card_expired(state["created_at"])


@pytest.mark.asyncio
async def test_expired_settings_close_deletes_in_dm(tmp_path):
    adapter = FakeAdapter(tmp_path)
    ui = TelegramPersonalSettingsUI(adapter)
    source = Source()
    state = ui._new_state(source, tmp_path, message_id=55)
    state["created_at"] = time.monotonic() - cards.CARD_TTL_SECONDS - 3600
    event = CallbackEvent(55)
    assert await ui.handle_callback(event, source, f"ps:{state['id']}:close")
    assert adapter.deleted == [("123", "55")]
    assert state["id"] not in ui._states


@pytest.mark.asyncio
async def test_settings_close_unknown_state_dm_instant_group_owner_only(tmp_path):
    adapter = FakeAdapter(tmp_path)
    adapter._is_owner_user = lambda user_id, source=None: str(user_id) == "123"
    adapter._authorized = lambda source: str(source.user_id) == "456"
    ui = TelegramPersonalSettingsUI(adapter)

    # Unknown/expired state (e.g. after restart): DM Close still deletes.
    event = CallbackEvent(77)
    assert await ui.handle_callback(event, Source(), "ps:4242:close")
    assert adapter.deleted == [("123", "77")]

    # Group: owner deletes, allowed user deletes, stranger gets exact reason.
    owner = Source(chat_id="-1001", user_id="123", chat_type="group")
    assert await ui.handle_callback(CallbackEvent(78), owner, "ps:4242:close")
    allowed = Source(chat_id="-1001", user_id="456", chat_type="group")
    assert await ui.handle_callback(CallbackEvent(79), allowed, "ps:4242:close")
    stranger_event = CallbackEvent(80)
    stranger = Source(chat_id="-1001", user_id="789", chat_type="group")
    assert await ui.handle_callback(stranger_event, stranger, "ps:4242:close")
    assert adapter.deleted[-2:] == [("-1001", "78"), ("-1001", "79")]
    assert stranger_event.answers[-1] == (
        "Only the profile owner or an allowed user can close this card in a group.")


@pytest.mark.asyncio
async def test_health_daemon_beta_row_and_toggle(tmp_path):
    adapter = FakeAdapter(tmp_path)
    ui = TelegramPersonalSettingsUI(adapter)
    source = Source()
    state = ui._new_state(source, tmp_path, message_id=55)
    state["user_name"] = source.user_name
    state["is_owner"] = True
    text, _markup = ui._home_view(state)
    assert "Provider health daemon" in text
    assert TelegramPersonalSettingsUI._health_daemon_enabled(str(tmp_path)) is False
    await ui._dispatch_action(state, source, CallbackEvent(55),
                              "provider-health-daemon-toggle")
    assert TelegramPersonalSettingsUI._health_daemon_enabled(str(tmp_path)) is True
    await ui._dispatch_action(state, source, CallbackEvent(55),
                              "provider-health-daemon-toggle")
    assert TelegramPersonalSettingsUI._health_daemon_enabled(str(tmp_path)) is False
