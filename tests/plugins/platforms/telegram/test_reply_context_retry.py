"""A plain reply whose get_reply_message() fails must still reach the agent.

The reply id arrives on the event, but a plain reply carries no quote_text
in its header — the text comes only from fetching the replied-to message.
When that fetch failed, the agent got the question with no referent at all
and answered from history (live failure 2026-11-28: reply_to_id=295410
seen in the gateway log, the quoted line never reached the agent). The
adapter now retries once through its own client, and logs the quoted
message's id (ids and lengths only, never text) so the owner can see in
the logs which message was quoted — and a WARNING when a reply cannot be
resolved at all instead of failing silently.

A quote of a rich message travels as rich-text nodes (quote_rich), not
plain quote_text, and a rich message's send-time message= fallback only
joins paragraph blocks — a list-only message arrives with empty text and
the words live only in its block tree. Both gaps bit live 2026-11-28:
the user quoted "1973 film" from a rich message and the agent saw
neither the quote nor the replied-to text.

Messages here are real Telethon custom Message objects (the same class
inbound events carry), built without a client: only the network fetch is
stubbed.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.tl.custom.message import Message as TgMessage
from telethon.tl.types import (
    MessageEmpty,
    MessageReplyHeader,
    PageBlockList,
    PageListItemText,
    PeerChat,
    RichMessage,
    TextPlain,
)

from gateway.config import PlatformConfig
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter


def _tg_message(*, message_id, text, sender_id, chat_peer=None, reply_to=None, get_sender=None):
    msg = object.__new__(TgMessage)
    msg._client = None
    msg._original = None
    msg._entities = None
    msg._sender_id = sender_id
    msg._chat_peer = chat_peer
    msg.reply_to = reply_to
    msg.message = text
    msg.id = message_id
    if get_sender is not None:
        msg.get_sender = get_sender
    return msg


async def _bot_sender():
    return SimpleNamespace(username="AgainEmiliaBot", first_name="Emilia")


def _replied_message(*, message_id=7, text="Abliterated"):
    return _tg_message(
        message_id=message_id, text=text, sender_id=999,
        chat_peer=PeerChat(88), get_sender=_bot_sender,
    )


def _query_message(*, message_id=9, reply_to_msg_id=7, text="Iski hindi meaning kya hota"):
    return _tg_message(
        message_id=message_id, text=text, sender_id=77,
        chat_peer=PeerChat(88),
        reply_to=MessageReplyHeader(reply_to_msg_id=reply_to_msg_id),
    )


class _FetchClient:
    """Fake Telethon client: only get_messages, the one seam the retry uses."""

    def __init__(self, *, replied=None, fail=False):
        self.replied = replied
        self.fail = fail
        self.fetched = []

    async def get_messages(self, peer, *, ids=None):
        self.fetched.append((peer, ids))
        if self.fail:
            raise RuntimeError("RPC timeout (simulated)")
        return self.replied


def _adapter(client):
    adapter = TelethonAdapter(PlatformConfig(extra={}))
    adapter._client = client
    adapter._bot_id = 999
    adapter._cache_inbound_media = AsyncMock(return_value=([], [], None))
    return adapter


@pytest.mark.asyncio
async def test_plain_reply_fetch_failure_retries_through_client(caplog):
    client = _FetchClient(replied=_replied_message())
    adapter = _adapter(client)
    query = _query_message()
    with caplog.at_level(logging.INFO):
        fields, _text, _model = await adapter._reply_context_fields(query, query.message, query.message, [], [])
    assert client.fetched == [(-88, 7)]  # Telethon marks chat ids negative
    assert fields["reply_to_message_id"] == "7"
    assert fields["reply_to_text"] == "Abliterated"
    assert fields["reply_to_is_own_message"] is True
    assert fields["reply_to_author_name"] == "AgainEmiliaBot"
    # The owner can see in the logs which message was quoted.
    assert "reply_to_message_id=7" in caplog.text
    assert "quoted=False" in caplog.text
    assert "reply_text_len=11" in caplog.text


@pytest.mark.asyncio
async def test_unresolvable_reply_warns_instead_of_failing_silently(caplog):
    adapter = _adapter(_FetchClient(fail=True))
    query = _query_message()
    with caplog.at_level(logging.INFO):
        fields, _text, _model = await adapter._reply_context_fields(query, query.message, query.message, [], [])
    assert fields["reply_to_message_id"] == "7"
    assert fields["reply_to_text"] is None
    assert fields["quoted_text"] is None
    assert "could not be resolved" in caplog.text


@pytest.mark.asyncio
async def test_rich_quote_header_reaches_agent(caplog):
    client = _FetchClient(replied=_replied_message())
    adapter = _adapter(client)
    query = _tg_message(
        message_id=9, text="Konsi film??", sender_id=77,
        chat_peer=PeerChat(88),
        reply_to=MessageReplyHeader(
            reply_to_msg_id=7, quote=True, quote_rich=[TextPlain(text="1973 film")]),
    )
    with caplog.at_level(logging.INFO):
        fields, _text, _model = await adapter._reply_context_fields(query, query.message, query.message, [], [])
    assert fields["quoted_text"] == "1973 film"
    assert "quoted=True" in caplog.text
    assert "header_quote=True" in caplog.text


@pytest.mark.asyncio
async def test_plain_reply_to_rich_message_reads_blocks(caplog):
    replied = _replied_message(text="")
    replied.rich_message = RichMessage(
        blocks=[PageBlockList(items=[PageListItemText(text=TextPlain(text="1973 film"))])],
        photos=[], documents=[],
    )
    client = _FetchClient(replied=replied)
    adapter = _adapter(client)
    query = _query_message()
    with caplog.at_level(logging.INFO):
        fields, _text, _model = await adapter._reply_context_fields(query, query.message, query.message, [], [])
    assert fields["reply_to_text"] == "1973 film"
    assert "reply_text_len=9" in caplog.text


@pytest.mark.asyncio
async def test_empty_fetched_message_warns_instead_of_looking_resolved(caplog):
    client = _FetchClient(replied=MessageEmpty(id=7, peer_id=PeerChat(88)))
    adapter = _adapter(client)
    query = _query_message()
    with caplog.at_level(logging.INFO):
        fields, _text, _model = await adapter._reply_context_fields(query, query.message, query.message, [], [])
    assert fields["reply_to_text"] is None
    assert fields["quoted_text"] is None
    assert "resolved to an empty message" in caplog.text
    assert "fetched_type=MessageEmpty" in caplog.text
