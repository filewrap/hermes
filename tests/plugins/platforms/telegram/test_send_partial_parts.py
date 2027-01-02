"""Invariant: a Telethon split send that fails partway reports how many parts landed.

Cron's standalone delivery reads this (``send_standalone`` -> ``delivery_state``) so a
report whose head already reached the chat is not echoed into the invoking conversation
as if it had reached nobody (upstream 2026-12-16 standalone uncertain/partial semantics,
ported to the fork's MTProto split send).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter


@pytest.mark.asyncio
async def test_split_send_failure_reports_delivered_parts(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = TelethonAdapter(PlatformConfig(enabled=True))
    adapter._client = object()  # send() refuses while disconnected; the transport is mocked below

    async def _peer(chat_id):
        return object()

    async def _files(part, metadata, peer):
        return part, None

    monkeypatch.setattr(adapter, "_input_peer_for", _peer)
    monkeypatch.setattr(adapter, "_rich_files_for_part", _files)
    monkeypatch.setattr(
        adapter, "_send_part",
        AsyncMock(side_effect=[
            (SimpleNamespace(), SimpleNamespace(random_id=11)),
            (SimpleNamespace(), SimpleNamespace(random_id=12)),
            ConnectionError("connection reset after the request was sent"),
        ]))
    ids = iter(["501", "502"])
    monkeypatch.setattr(adapter, "_sent_message_id", lambda response=None, **kw: next(ids))
    monkeypatch.setattr(
        "plugins.platforms.telegram.threaded_replies.threaded_reply_target",
        lambda adapter_, chat_id, reply_id, metadata, task_chain: (False, None, reply_id))

    result = await adapter.send("-1001", "word " * 20000, metadata={})

    assert result.success is False
    assert result.raw_response["delivered_parts"] == 2
    assert result.raw_response["delivered_message_id"] == "502"
    assert result.raw_response["delivered_message_ids"] == ["501", "502"]
