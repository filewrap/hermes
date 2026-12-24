"""A contact card in an observed Telegram group keeps its contents in the turn.

Fork port: upstream drives an upstream-library ``_handle_contact_message`` handler and saves
unmentioned cards to a session store as ``observed`` rows. The fork's Telethon
adapter has no such handler or observed-row writer — an unmentioned group
message is dropped at the group-trigger gate, and a contact card that does
trigger renders through ``telegram_media_notes.media_note`` (name/phone/user
id; the vCard body is not rendered) into the event text, with observe-mode
attribution applied on top. These tests pin that real fork path.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon.tl.types import MessageMediaContact


def _contact_message(*, first_name="Ada", last_name="Lovelace", phone_number="+15550001234",
                     vcard=None, user_id=0):
    """A Telethon-shaped group message carrying only a contact card."""
    return SimpleNamespace(
        id=42,
        message="",
        entities=[],
        grouped_id=None,
        reply_to_msg_id=None,
        photo=None,
        video=None,
        voice=None,
        audio=None,
        sticker=None,
        document=None,
        media=MessageMediaContact(
            phone_number=phone_number, first_name=first_name,
            last_name=last_name, vcard=vcard or "", user_id=user_id,
        ),
    )


def test_contact_card_carries_no_live_reference():
    """A contact's name is not the sender's words: shared, it must not read a file."""
    from agent.context_references import parse_context_references
    from plugins.platforms.telegram.telegram_media_notes import media_note

    text = media_note(_contact_message(
        first_name="x @file:notes.txt", last_name="@diff", phone_number="+1",
        vcard="NOTE:see @git:3\nEMAIL:ada@example.com"))
    assert parse_context_references(text) == []
    assert "notes.txt" in text and "+1" in text


def test_contact_card_in_observed_group_keeps_its_rendered_contents(monkeypatch):
    """Observe mode on, allowed group: the triggered contact turn carries the
    rendered card, attributed to its sender on the shared observed source."""
    from gateway.config import Platform, PlatformConfig
    from gateway.session import SessionSource
    from plugins.platforms.telegram.telethon_adapter import TelethonAdapter

    adapter = TelethonAdapter(PlatformConfig(extra={
        "require_mention": True,
        "allowed_chats": ["-100"],
        "group_allowed_chats": ["-100"],
        "observe_unmentioned_group_messages": True,
    }))
    adapter._bot_id = 999
    adapter._bot_username = "hermes_bot"
    source = SessionSource(
        platform=Platform.TELEGRAM, chat_id="-100", chat_name="Test Group",
        chat_type="group", user_id="111", user_name="Alice Example",
    )
    monkeypatch.setattr(adapter, "_source", AsyncMock(return_value=source))
    monkeypatch.setattr(adapter, "_authorized", lambda _: True)
    monkeypatch.setattr(adapter, "_group_triggered", AsyncMock(return_value=True))
    adapter.handle_message = AsyncMock()

    asyncio.run(adapter._on_new_message(SimpleNamespace(message=_contact_message())))

    adapter.handle_message.assert_awaited_once()
    event = adapter.handle_message.await_args.args[0]
    assert "+15550001234" in event.text and "Ada Lovelace" in event.text
    # Observe attribution: sender tag on the text, shared (sender-less) source.
    assert event.text.startswith("[Alice Example|111]")
    assert event.source.user_id is None
    assert "observed Telegram group context" in (event.channel_prompt or "")
