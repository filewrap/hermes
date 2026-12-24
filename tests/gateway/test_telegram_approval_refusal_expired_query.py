"""A requester-refusal toast on an expired Telegram callback query is swallowed like every other
callback answer.

Telethon port of upstream's test (expired-query guard x requester binding): the fork has no
the upstream adapter, so the tap is driven through ``TelethonAdapter._on_callback_query`` with a fake
Telethon ``CallbackQuery`` event whose ``answer()`` raises ``QueryIdInvalidError`` — the MTProto
equivalent of the upstream library's ``BadRequest("Query is too old ...")``. The refusal toast is attempted as an
alert, the swallow in ``callback_answer.answer_callback`` keeps the handler from raising, the
approval is not resolved, and the card stays armed for the requester.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.errors.rpcerrorlist import QueryIdInvalidError

from gateway.config import PlatformConfig
from hermes_constants import get_hermes_home
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter

SESSION = "agent:main:telegram:group:1:9"


class _Event:
    """A fake Telethon CallbackQuery event: Bob (id 2) taps Alice's (id 1) approval card."""

    message_id = 101

    def __init__(self, data):
        self.data = data
        self.chat_id = 1
        self.sender_id = 2
        self.sender = SimpleNamespace(id=2, first_name="Bob", bot=False)
        self.chat = SimpleNamespace(id=1, title="Group", megagroup=True)
        self.message = SimpleNamespace(id=101, chat_id=1, reply_to=None)
        self.answer = AsyncMock(side_effect=QueryIdInvalidError(request=None))


@pytest.mark.asyncio
async def test_refused_tap_on_an_expired_query_does_not_raise():
    adapter = TelethonAdapter(PlatformConfig(enabled=True, token="<redacted>"))
    home = str(Path(get_hermes_home()).expanduser().resolve())
    adapter._approval_state = {
        4: {
            "session_key": SESSION,
            "request_id": "req-alice",
            "chat_id": "1",
            "thread_id": None,
            "message_id": 101,
            "profile_home": home,
            "owner_user_id": "1",
            "intended_user_id": "1",
            "owner_session": True,
            "allowed_choices": {"once", "session", "always", "deny"},
            "command": "rm -rf build",
        }
    }
    # Bob passes the launch check but is neither the owner nor the requester.
    adapter.set_authorization_check(lambda user_id, *_args, **_kwargs: True)

    event = _Event("ea:once:4")
    await adapter._on_callback_query(event)  # must not raise on the expired query

    event.answer.assert_awaited_once()
    args, kwargs = event.answer.await_args
    assert kwargs.get("alert") is True
    assert "Only the owner" in args[0]
    assert 4 in adapter._approval_state  # Alice's card still answers
