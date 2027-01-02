"""Business reply routing: one customer send, through the owner, only.

A business turn runs on a synthetic ``biz-<connection>-<customer>``
thread whose source chat is the customer. Every in-turn delivery
surface (streaming/progress/tool sends, typing, media, cards) must be
suppressed so the final text reaches the customer exactly once, via
the business connection, in the owner<->customer chat — never as a
plain bot->customer DM. The owner-DM notice is a separate send and
still works. A guest query in a known business customer chat routes
to the business flow or is dropped with a logged reason; it never
answers as a guest DM. Normal DM/group delivery is unaffected.
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from types import SimpleNamespace

import pytest
from telethon.tl.functions import InvokeWithBusinessConnectionRequest
from telethon.tl.functions.messages import SendMessageRequest, SetTypingRequest
from telethon.tl.types import (
    BotBusinessConnection,
    BusinessBotRights,
    InputPeerUser,
    Message,
    PeerUser,
)

from gateway.config import PlatformConfig
from plugins.platforms.telegram import business_adapter
from plugins.platforms.telegram.business_manager import BusinessModeManager
from plugins.platforms.telegram.business_state import BusinessStateDB
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter

OWNER_ID = 42
CUSTOMER_ID = 200
CONN_ID = "conn-1"
BIZ_THREAD = f"biz-{CONN_ID}-{CUSTOMER_ID}"


class _FakeClient:
    def __init__(self):
        self.requests = []
        self.sent_files = []
        self.deleted = []

    async def __call__(self, request):
        self.requests.append(request)
        return SimpleNamespace(id=1001)

    async def send_file(self, peer, file_path, **kwargs):
        self.sent_files.append((peer, file_path, kwargs))
        return SimpleNamespace(id=1002)

    async def delete_messages(self, peer, ids):
        self.deleted.append((peer, ids))


def _adapter(tmp_path):
    adapter = TelethonAdapter(PlatformConfig(enabled=True, token="x"))
    adapter._client = _FakeClient()
    adapter._telegram_transport_home = tmp_path
    adapter._bot_id = 999999
    adapter._remember_peer(str(CUSTOMER_ID), InputPeerUser(CUSTOMER_ID, 0))
    adapter._remember_peer(str(OWNER_ID), InputPeerUser(OWNER_ID, 0))
    return adapter


def _seed_manager(adapter, tmp_path):
    db = BusinessStateDB(tmp_path / "biz_state.db")
    manager = BusinessModeManager(
        db,
        send_message=partial(business_adapter.send_owner_message, adapter),
        reply_via_turn=partial(business_adapter.reply_via_turn, adapter),
        send_business_message=partial(business_adapter.send_business_message, adapter),
        debounce_seconds=0.0,
    )
    adapter._telegram_business_manager = manager
    return manager


async def _connect(adapter, *, enabled=True, reply=True):
    update = SimpleNamespace(connection=BotBusinessConnection(
        connection_id=CONN_ID, user_id=OWNER_ID, dc_id=1, date=None,
        disabled=not enabled, rights=BusinessBotRights(reply=reply)))
    await business_adapter.handle_business_connect(adapter, update)


def _plain_sends(adapter):
    return [r for r in adapter._client.requests
            if isinstance(r, SendMessageRequest)]


def _business_sends(adapter):
    return [r for r in adapter._client.requests
            if isinstance(r, InvokeWithBusinessConnectionRequest)]


# ---------------------------------------------------------------------------
# Bug 1: in-turn delivery during a business turn
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_business_turn_suppresses_in_turn_delivery(tmp_path):
    """Streaming/progress/tool/typing/media/card sends inside the turn
    never reach the customer as plain bot DMs; the final text is the
    one business-connection send, and the owner notice still lands."""
    adapter = _adapter(tmp_path)
    manager = _seed_manager(adapter, tmp_path)
    await _connect(adapter)
    manager._db.record_business_message(
        CONN_ID, str(CUSTOMER_ID), "7", "Cust", "hi", "in")
    adapter._client.requests.clear()
    results = {}

    async def handler(event_obj):
        meta = {"thread_id": BIZ_THREAD}
        # Progress / streaming-final / footer style sends (biz metadata).
        results["progress"] = await adapter.send(
            str(CUSTOMER_ID), "working…", metadata=meta)
        # Tool send_message to the customer (no thread metadata).
        results["tool"] = await adapter.send(str(CUSTOMER_ID), "tool text")
        results["edit"] = await adapter.edit_message(
            str(CUSTOMER_ID), "55", "edited", metadata=meta)
        results["edit_plain"] = await adapter.edit_message(
            str(CUSTOMER_ID), "55", "edited")
        await adapter.send_typing(str(CUSTOMER_ID), metadata=meta)
        await adapter.send_typing(str(CUSTOMER_ID))
        results["media"] = await adapter.send_document(
            str(CUSTOMER_ID), __file__, metadata=meta)
        results["images"] = await adapter.send_multiple_images(
            str(CUSTOMER_ID), [("file:///tmp/x.png", "x")], metadata=meta)
        results["clarify"] = await adapter.send_clarify(
            str(CUSTOMER_ID), "which?", ["a", "b"], "c1", "s1", metadata=meta)
        results["approval"] = await adapter.send_exec_approval(
            str(CUSTOMER_ID), "ls", "s1", metadata=meta)
        results["slash"] = await adapter.send_slash_confirm(
            str(CUSTOMER_ID), "Confirm", "sure?", "s1", "cf1", metadata=meta)
        results["private"] = await adapter.send_private_notice(
            str(CUSTOMER_ID), str(OWNER_ID), "notice", metadata=meta)
        results["reaction"] = await adapter.send_reaction(
            str(CUSTOMER_ID), "55", "👍")
        results["delete"] = await adapter.delete_message(str(CUSTOMER_ID), "55")
        source = adapter.build_source(
            str(CUSTOMER_ID), chat_type="dm", user_id=str(OWNER_ID),
            thread_id=BIZ_THREAD)
        assert adapter.streaming_response_sink(source, asyncio.get_running_loop()) is None
        assert adapter._start_typing_refresh(
            SimpleNamespace(source=source), asyncio.Event(), meta) is None
        # A send to the owner during the turn is not customer delivery.
        results["owner"] = await adapter.send(str(OWNER_ID), "owner ping")
        return SimpleNamespace(text="final reply")

    adapter._message_handler = handler
    message = Message(
        id=8, peer_id=PeerUser(CUSTOMER_ID), date=None, message="hello",
        out=False, mentioned=False, media_unread=False, silent=False,
        post=False, from_id=PeerUser(CUSTOMER_ID))
    await manager.handle_business_message(CONN_ID, message)

    for name in ("progress", "tool", "edit", "edit_plain", "media",
                 "images", "clarify", "approval", "slash", "private"):
        assert results[name].success is False, name
        assert "business" in (results[name].error or "").lower(), name
    assert results["reaction"] is False
    assert results["delete"] is False
    assert adapter._client.sent_files == []
    assert adapter._client.deleted == []
    assert not [r for r in adapter._client.requests
                if isinstance(r, SetTypingRequest)]
    # Exactly one customer send: the final text via the connection,
    # customer peer + connection id together.
    delivered = _business_sends(adapter)
    assert len(delivered) == 1
    assert delivered[0].connection_id == CONN_ID
    assert delivered[0].query.message == "final reply"
    assert delivered[0].query.peer.user_id == CUSTOMER_ID
    # Plain sends went only to the owner (in-turn owner ping + the
    # manager's sent notice), never to the customer.
    from telethon.utils import get_peer_id

    plain_peers = {get_peer_id(r.peer) for r in _plain_sends(adapter)}
    assert plain_peers == {OWNER_ID}
    assert results["owner"].success is True


@pytest.mark.asyncio
async def test_business_metadata_send_suppressed_outside_turn(tmp_path):
    """A late in-turn send carrying the biz thread (progress bubble,
    footer) is still suppressed after the turn ends."""
    adapter = _adapter(tmp_path)
    result = await adapter.send(
        str(CUSTOMER_ID), "late progress",
        metadata={"thread_id": BIZ_THREAD})
    assert result.success is False
    assert adapter._client.requests == []


@pytest.mark.asyncio
async def test_normal_dm_and_group_delivery_unaffected(tmp_path):
    adapter = _adapter(tmp_path)
    adapter._remember_peer("-100123", InputPeerUser(123, 0))
    dm = await adapter.send(str(CUSTOMER_ID), "normal dm")
    assert dm.success is True
    group = await adapter.send("-100123", "group text",
                               metadata={"thread_id": "77"})
    assert group.success is True
    await adapter.send_typing(str(CUSTOMER_ID))
    assert [r for r in adapter._client.requests
            if isinstance(r, SetTypingRequest)]


# ---------------------------------------------------------------------------
# Bug 2: guest query in a known business customer chat
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_guest_query_customer_invoker_known_chat_dropped(tmp_path, caplog):
    """The customer @mentions the bot in the owner<->customer chat:
    chat_id == user_id used to fall through to a guest answer in the
    customer's bot DM. Known business chat: drop + log, no guest."""
    adapter = _adapter(tmp_path)
    manager = _seed_manager(adapter, tmp_path)
    await _connect(adapter)
    manager._db.record_business_message(
        CONN_ID, str(CUSTOMER_ID), "7", "Cust", "hi", "in")
    with caplog.at_level(logging.INFO):
        routed = await business_adapter.maybe_route_guest_query_to_business(
            adapter, chat_id=str(CUSTOMER_ID), user_id=str(CUSTOMER_ID),
            peer_type="PeerUser", text="@bot help")
    assert routed is True
    assert _business_sends(adapter) == []
    assert "business" in caplog.text.lower()


@pytest.mark.asyncio
async def test_guest_query_owner_invoker_known_chat_routes_business(tmp_path):
    adapter = _adapter(tmp_path)
    manager = _seed_manager(adapter, tmp_path)
    await _connect(adapter)
    manager._db.record_business_message(
        CONN_ID, str(CUSTOMER_ID), "7", "Cust", "hi", "in")

    async def handler(event_obj):
        return SimpleNamespace(text="through owner")

    adapter._message_handler = handler
    routed = await business_adapter.maybe_route_guest_query_to_business(
        adapter, chat_id=str(CUSTOMER_ID), user_id=str(OWNER_ID),
        peer_type="PeerUser", text="@bot answer this")
    assert routed is True
    delivered = _business_sends(adapter)
    assert len(delivered) == 1
    assert delivered[0].query.message == "through owner"
    assert delivered[0].query.peer.user_id == CUSTOMER_ID


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"enabled": False},
    {"reply": False},
])
async def test_guest_query_known_chat_unusable_connection_dropped(
        tmp_path, caplog, kwargs):
    """Disabled / cannot-reply connection: drop + log, never guest."""
    adapter = _adapter(tmp_path)
    manager = _seed_manager(adapter, tmp_path)
    await _connect(adapter, **kwargs)
    manager._db.record_business_message(
        CONN_ID, str(CUSTOMER_ID), "7", "Cust", "hi", "in")
    with caplog.at_level(logging.INFO):
        routed = await business_adapter.maybe_route_guest_query_to_business(
            adapter, chat_id=str(CUSTOMER_ID), user_id=str(OWNER_ID),
            peer_type="PeerUser", text="@bot answer this")
    assert routed is True
    assert _business_sends(adapter) == []
    assert "business" in caplog.text.lower()


@pytest.mark.asyncio
async def test_guest_query_known_chat_paused_dropped(tmp_path, caplog):
    adapter = _adapter(tmp_path)
    manager = _seed_manager(adapter, tmp_path)
    await _connect(adapter)
    manager._db.record_business_message(
        CONN_ID, str(CUSTOMER_ID), "7", "Cust", "hi", "in")
    manager.set_paused_chats(CONN_ID, [str(CUSTOMER_ID)])
    with caplog.at_level(logging.INFO):
        routed = await business_adapter.maybe_route_guest_query_to_business(
            adapter, chat_id=str(CUSTOMER_ID), user_id=str(OWNER_ID),
            peer_type="PeerUser", text="@bot answer this")
    assert routed is True
    assert _business_sends(adapter) == []
    assert "paused" in caplog.text.lower()


@pytest.mark.asyncio
async def test_guest_query_unknown_chat_still_guest(tmp_path):
    """No known business customer chat and no owner connection: the
    normal guest path is untouched."""
    adapter = _adapter(tmp_path)
    _seed_manager(adapter, tmp_path)
    routed = await business_adapter.maybe_route_guest_query_to_business(
        adapter, chat_id="555", user_id="555",
        peer_type="PeerUser", text="@bot hi")
    assert routed is False
    routed = await business_adapter.maybe_route_guest_query_to_business(
        adapter, chat_id="-100123", user_id=str(OWNER_ID),
        peer_type="PeerChannel", text="@bot hi")
    assert routed is False
