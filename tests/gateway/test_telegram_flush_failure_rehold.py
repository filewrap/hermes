"""Telegram inbound hand-off failure: exactly one dispatch attempt, never a replay.

Upstream buffers text/photo/album batches and re-holds an event whose flush
fails before gateway acceptance (#160276). The fork's Telethon adapter has
none of those buffers by design: an album arrives as one Album event and
inbound flows straight through the per-chat FIFO into the base adapter
(``holds_unadmitted_input`` in ``telethon_adapter.py``). There is no
held-inbound queue to re-hold into, so the fork contract this file pins is
the other half of upstream's rule: an event is dispatched once — an accepted
event is never delivered twice, and a failed hand-off is not replayed behind
the next message either.
"""

import asyncio

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SessionSource
from gateway.platforms.event import MessageEvent, MessageType


def _adapter():
    from plugins.platforms.telegram.adapter import TelegramAdapter

    return TelegramAdapter(PlatformConfig(enabled=True, token="x"))


def _event(text):
    return MessageEvent(
        text=text, message_type=MessageType.TEXT,
        source=SessionSource(platform=Platform.TELEGRAM, chat_id="12345", chat_type="dm", user_id="1"))


def test_fork_adapter_has_no_buffered_flush_or_held_queue():
    adapter = _adapter()
    for name in ("_flush_buffered", "_hold_inbound_event", "_redispatch_held_inbound",
                 "_held_inbound_events", "_media_group_events"):
        assert not hasattr(adapter, name), name
    assert adapter.holds_unadmitted_input() is False


@pytest.mark.asyncio
async def test_unadmitted_input_is_the_per_chat_fifo_slot():
    """What a stop would lose is the update inside its FIFO slot, nothing else."""
    adapter = _adapter()
    entered, release = asyncio.Event(), asyncio.Event()
    dispatched = []

    async def process(event, _messages):
        dispatched.append(event.text)
        entered.set()
        await release.wait()

    adapter._process_inbound_event = process
    task = asyncio.create_task(adapter._process_inbound_serialized(_event("msg"), []))
    await entered.wait()
    assert adapter.holds_unadmitted_input() is True
    release.set()
    await task
    assert dispatched == ["msg"]
    assert adapter.holds_unadmitted_input() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
async def test_a_failed_handoff_is_dispatched_once_and_never_replayed(accepted):
    """Accepted or not, the next good message does not replay the failed one."""
    adapter = _adapter()
    dispatched = []

    async def process(event, _messages):
        dispatched.append(event.text)
        event._gateway_accepted = accepted and event.text == "first"
        if event.text == "first":
            raise RuntimeError("can't start new thread")

    adapter._process_inbound_event = process
    with pytest.raises(RuntimeError, match="can't start new thread"):
        await adapter._process_inbound_serialized(_event("first"), [])
    await adapter._process_inbound_serialized(_event("second"), [])
    assert dispatched == ["first", "second"]


@pytest.mark.asyncio
async def test_a_cancelled_handoff_after_acceptance_is_not_held_again():
    adapter = _adapter()
    dispatched = []

    async def process(event, _messages):
        dispatched.append(event.text)
        event._gateway_accepted = True
        raise asyncio.CancelledError

    adapter._process_inbound_event = process
    with pytest.raises(asyncio.CancelledError):
        await adapter._process_inbound_serialized(_event("msg"), [])
    assert dispatched == ["msg"]
    assert adapter.holds_unadmitted_input() is False
