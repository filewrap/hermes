"""Forward-origin notes: what the payload carries, said plainly."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from telethon.tl.types import MessageFwdHeader, PeerChannel, PeerChat, PeerUser

from plugins.platforms.telegram.telegram_forward import (
    forward_origin_note,
    prepend_forward_notes,
)


class _Client:
    def __init__(self, entities=None):
        self.entities = entities or {}

    async def get_entity(self, peer):
        key = type(peer).__name__
        if key not in self.entities:
            raise ValueError("unknown peer")
        return self.entities[key]


def _fwd(**kwargs):
    kwargs.setdefault("date", None)
    return MessageFwdHeader(**kwargs)


def _msg(fwd):
    return SimpleNamespace(fwd_from=fwd)


def _note(client, fwd):
    return asyncio.run(forward_origin_note(client, _msg(fwd)))


def test_not_a_forward_is_empty():
    assert _note(_Client(), None) == ""


def test_channel_forward_resolved():
    client = _Client({"PeerChannel": SimpleNamespace(
        title="News", username="newschan", megagroup=False)})
    fwd = _fwd(
        from_id=PeerChannel(channel_id=123), channel_post=456,
        post_author="Admin", date=datetime(2026, 12, 5, tzinfo=timezone.utc))
    assert _note(client, fwd) == (
        '[Forwarded from channel "News" (@newschan), post 456, '
        'signed "Admin", 05 Dec 2026]')


def test_private_channel_unresolved_still_typed():
    fwd = _fwd(from_id=PeerChannel(channel_id=999), channel_post=7)
    assert _note(_Client(), fwd) == "[Forwarded from channel -100999, post 7]"


def test_supergroup_and_group_and_bot():
    client = _Client({
        "PeerChannel": SimpleNamespace(title="Big", username=None, megagroup=True),
        "PeerChat": SimpleNamespace(title="Small"),
        "PeerUser": SimpleNamespace(first_name="Helper", last_name="",
                                    username="helperbot", bot=True),
    })
    assert _note(client, _fwd(from_id=PeerChannel(channel_id=1))) == \
        '[Forwarded from supergroup "Big"]'
    assert _note(client, _fwd(from_id=PeerChat(chat_id=2))) == \
        '[Forwarded from group "Small"]'
    assert _note(client, _fwd(from_id=PeerUser(user_id=3))) == \
        "[Forwarded from bot Helper (@helperbot)]"


def test_hidden_sender_name_only():
    fwd = _fwd(from_name="Secret Person",
                           date=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert _note(_Client(), fwd) == \
        '[Forwarded from a hidden sender "Secret Person", 01 Dec 2026]'


def test_fully_hidden_origin():
    assert _note(_Client(), _fwd()) == \
        "[Forwarded — origin hidden by Telegram]"


def test_saved_messages_origin():
    client = _Client({"PeerChannel": SimpleNamespace(
        title="News", username="newschan", megagroup=False)})
    fwd = _fwd(saved_from_peer=PeerChannel(channel_id=5),
                           saved_from_msg_id=42)
    assert _note(client, fwd) == (
        '[Forwarded from Saved Messages, originally from '
        'channel "News" (@newschan), message 42]')


def test_prepend_dedupes_album():
    fwd = _fwd(from_name="X")
    out = asyncio.run(prepend_forward_notes(
        _Client(), [_msg(fwd), _msg(fwd)], "hello"))
    assert out == '[Forwarded from a hidden sender "X"]\nhello'
