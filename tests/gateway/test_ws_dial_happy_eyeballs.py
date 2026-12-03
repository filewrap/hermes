"""Cold-start WebSocket dials race IPv6/IPv4 (#114265).

``websockets.connect`` forwards unknown kwargs to ``loop.create_connection``, whose
``happy_eyeballs_delay`` defaults to ``None`` (serial walk over getaddrinfo results). On a
network with an advertised-but-blackholed IPv6 route every AAAA record burns the full
connect timeout before IPv4 answers — the same stall class the bootstrap racer closes for
sync connects. Each Hermes ``websockets.connect`` call site must pass the RFC 8305 delay.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("websockets")

EXPECTED_DELAY = 0.25


class _Recorder:
    def __init__(self):
        self.kwargs = None

    async def __call__(self, *_args, **kwargs):
        self.kwargs = kwargs
        raise ConnectionRefusedError("recorded")


@pytest.mark.asyncio
async def test_relay_ws_transport_dial_races_ipv6_ipv4(monkeypatch):
    import gateway.relay.ws_transport as mod

    rec = _Recorder()
    monkeypatch.setattr(mod.websockets, "connect", rec)
    t = mod.WebSocketRelayTransport("ws://unused", "discord", "bot", reconnect=False)
    with pytest.raises(ConnectionRefusedError):
        await t._dial_and_start()
    assert rec.kwargs["happy_eyeballs_delay"] == EXPECTED_DELAY


def test_relay_ws_transport_dial_succeeds_on_uvloop():
    """The live loop matters: uvloop's create_connection rejects happy_eyeballs_delay, so the
    transport must drop the kwarg there instead of dying with TypeError (authority_automation
    regression). Real uvloop, real websockets server on loopback, real _dial_and_start."""
    pytest.importorskip("uvloop")

    import websockets
    from websockets.asyncio.server import serve

    import gateway.relay.ws_transport as mod

    async def scenario() -> None:
        async def handler(ws) -> None:
            # Await the connection itself: wait_closed returns when the client
            # closes, so server.wait_closed can complete. A bare Future would
            # never be notified and the server would never finish closing.
            await ws.wait_closed()

        server = await serve(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        transport = mod.WebSocketRelayTransport(f"ws://127.0.0.1:{port}", "discord", "bot", reconnect=False)
        try:
            await asyncio.wait_for(transport._dial_and_start(), timeout=10)
        finally:
            ws = getattr(transport, "_ws", None)
            if ws is not None:
                await ws.close()
            reader = getattr(transport, "_reader", None)
            if reader is not None:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
            server.close()
            await server.wait_closed()

    errors: list[BaseException] = []

    def run_on_uvloop() -> None:
        import uvloop

        loop = uvloop.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(scenario())
        except BaseException as exc:  # noqa: BLE001 -- surfaced as the test failure below
            errors.append(exc)
        finally:
            loop.close()
            asyncio.set_event_loop(None)

    thread = threading.Thread(target=run_on_uvloop, daemon=True)
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive(), "uvloop dial thread did not finish"
    assert not errors, errors
