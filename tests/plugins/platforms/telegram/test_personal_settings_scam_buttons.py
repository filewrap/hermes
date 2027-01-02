"""The /settings card is buttoned for everyone; button-free is retry-only.

There is no evidence Telegram refuses button-bearing cards for scam/fake-
flagged recipients, so the card is never preemptively stripped of buttons
based on account flags. The only button-free path is an actual send
failure: a failed buttoned send retries once without buttons before
reporting failure, whatever the cause of the failure was.
"""

from dataclasses import dataclass
from types import SimpleNamespace

import pytest


@dataclass(frozen=True)
class SettingsSource:
    chat_id: str = "123"
    user_id: str = "123"
    user_name: str = "Test User"
    thread_id: str | None = None
    chat_type: str = "dm"
    profile: str | None = None
    # Carried only to prove the UI ignores them; nothing populates these.
    sender_scam: bool | None = None
    sender_fake: bool | None = None


class FakeSettingsAdapter:
    def __init__(self, home):
        self._client = object()
        self.requests = []
        self.sends = []
        self._next_message_id = 100
        self.fail_buttoned_once = False
        self.fail_always = False
        self.gateway_runner = SimpleNamespace(
            _resolve_profile_home_for_source=lambda _source: home,
        )

    def _peer_for(self, chat_id):
        return chat_id

    async def _mtproto_rich_request(self, request):
        self.requests.append(request)
        if self.fail_always:
            raise RuntimeError("send rejected")
        if self.fail_buttoned_once and request.reply_markup is not None:
            self.fail_buttoned_once = False
            raise RuntimeError("send rejected")
        self._next_message_id += 1
        return SimpleNamespace(id=self._next_message_id)

    @staticmethod
    def _sent_message_id(response):
        return str(response.id)

    async def send(self, chat_id, text, **kwargs):
        self.sends.append((chat_id, text))


def _settings_ui(adapter):
    from plugins.platforms.telegram.personal_settings_ui import TelegramPersonalSettingsUI

    return TelegramPersonalSettingsUI(adapter)


@pytest.mark.asyncio
async def test_button_free_home_view_keeps_settings_readable(tmp_path):
    """The retry rendering itself: no pills/keyboard, settings still shown."""
    adapter = FakeSettingsAdapter(tmp_path)
    ui = _settings_ui(adapter)
    source = SettingsSource()
    state = ui._new_state(source, tmp_path, message_id=55)
    state["user_name"] = source.user_name
    state["no_buttons"] = True

    text, markup = ui._home_view(state)

    assert markup is None
    assert "tg-button" not in text
    assert "ps:" not in text
    assert "Personal settings" in text
    assert "Memory" in text


@pytest.mark.asyncio
async def test_home_view_keeps_buttons_by_default(tmp_path):
    adapter = FakeSettingsAdapter(tmp_path)
    ui = _settings_ui(adapter)
    source = SettingsSource()
    state = ui._new_state(source, tmp_path, message_id=55)
    state["user_name"] = source.user_name

    text, markup = ui._home_view(state)

    assert markup is not None
    assert "tg-button" in text


@pytest.mark.asyncio
async def test_flagged_source_open_still_sends_buttoned_card(tmp_path):
    """Scam/fake flags never preemptively strip the card's buttons."""
    adapter = FakeSettingsAdapter(tmp_path)
    ui = _settings_ui(adapter)

    await ui.open(SettingsSource(sender_scam=True, sender_fake=True), reply_to=200)

    assert len(adapter.requests) == 1
    assert adapter.requests[0].reply_markup is not None
    assert adapter.sends == []


@pytest.mark.asyncio
async def test_open_does_not_look_up_sender_flags(tmp_path):
    """No get_entity flag lookup happens on open, flagged or not."""
    adapter = FakeSettingsAdapter(tmp_path)
    calls = []

    class RecordingClient:
        async def get_entity(self, user_id):
            calls.append(user_id)
            return SimpleNamespace(id=user_id, scam=True, fake=True)

    adapter._client = RecordingClient()
    ui = _settings_ui(adapter)

    await ui.open(SettingsSource(), reply_to=200)

    assert calls == []
    assert len(adapter.requests) == 1
    assert adapter.requests[0].reply_markup is not None


@pytest.mark.asyncio
async def test_buttoned_send_failure_retries_without_buttons(tmp_path):
    adapter = FakeSettingsAdapter(tmp_path)
    adapter.fail_buttoned_once = True
    ui = _settings_ui(adapter)

    await ui.open(SettingsSource(), reply_to=200)

    assert len(adapter.requests) == 2
    assert adapter.requests[0].reply_markup is not None
    assert adapter.requests[1].reply_markup is None
    assert adapter.sends == []
    assert next(iter(ui._states.values()))["message_id"] is not None


@pytest.mark.asyncio
async def test_button_free_retry_failure_shows_error_message(tmp_path):
    adapter = FakeSettingsAdapter(tmp_path)
    adapter.fail_always = True
    ui = _settings_ui(adapter)

    await ui.open(SettingsSource(), reply_to=200)

    assert len(adapter.requests) == 2
    assert adapter.requests[0].reply_markup is not None
    assert adapter.requests[1].reply_markup is None
    assert adapter.sends == [("123", "Could not open personal settings. Please try again.")]
