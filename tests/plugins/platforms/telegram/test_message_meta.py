"""Leftover inbound facts: views/forwards/signature/via-bot/effect/edit."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from plugins.platforms.telegram.telegram_message_meta import message_meta_note


def _note(message, client=None):
    return asyncio.run(message_meta_note(client, message))


def test_plain_message_no_note():
    assert _note(SimpleNamespace()) == ""


def test_channel_post_facts():
    message = SimpleNamespace(views=12345, forwards=67, post_author="Admin")
    assert _note(message) == '[12.3k views, 67 forwards, signed "Admin"]'


def test_via_bot_effect_edited():
    class Client:
        async def get_entity(self, peer):
            return SimpleNamespace(username="inlinebot")
    message = SimpleNamespace(
        via_bot_id=99, effect_id=5,
        edit_date=datetime(2026, 12, 5, tzinfo=timezone.utc))
    assert _note(message, Client()) == \
        "[via @inlinebot, with message effect, edited 05 Dec 2026]"
