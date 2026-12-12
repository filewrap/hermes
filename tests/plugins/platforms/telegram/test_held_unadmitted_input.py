"""Behaviour contract for Telegram's ``holds_unadmitted_input`` (upstream 31d4c73a35, Telethon port).

Upstream's upstream mixin reports albums and photo bursts before their flush, a flush
committed but not dispatched, and held updates. The fork has none of those buffers:
Telethon delivers an album as one Album event, there is no held-inbound queue, and
inbound flows straight into the base adapter's buffers (which the gateway reads
itself). What the fork DOES hold, Telethon-side, is an update already acked at the
MTProto layer that is still inside its per-chat FIFO slot — queued behind its
chat's predecessor or mid-processing, not yet admitted to a turn. A process stop
then loses it, so it must hold the restart.
"""

import asyncio

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return TelethonAdapter(PlatformConfig(extra={}))


def test_idle_adapter_holds_nothing(adapter):
    assert adapter.holds_unadmitted_input() is False


@pytest.mark.asyncio
async def test_update_inside_fifo_slot_holds_restart(adapter):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def occupy():
        async with adapter._inbound_fifo("123"):
            entered.set()
            await release.wait()

    task = asyncio.create_task(occupy())
    await entered.wait()
    try:
        assert adapter.holds_unadmitted_input() is True
    finally:
        release.set()
        await task
    assert adapter.holds_unadmitted_input() is False
