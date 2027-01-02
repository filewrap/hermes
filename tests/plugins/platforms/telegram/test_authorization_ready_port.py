"""Upstream #152902 ported Telethon-native: async Telegram entries wait for
the runner-registered authorization check's transport policy
(``check.prepare``) before any synchronous ``_authorized`` verdict, so a
message or button tap is judged on the loaded policy, not a cold one.
"""

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter


def _adapter():
    return TelethonAdapter(PlatformConfig(enabled=True, token="test-token"))


@pytest.mark.asyncio
async def test_await_authorization_ready_waits_for_prepare():
    adapter = _adapter()
    calls = []

    class Check:
        async def prepare(self):
            calls.append("prepare")

    adapter._authorization_check = Check()
    await adapter._await_authorization_ready()
    assert calls == ["prepare"]


@pytest.mark.asyncio
async def test_await_authorization_ready_without_check_is_noop():
    adapter = _adapter()
    adapter._authorization_check = None
    await adapter._await_authorization_ready()  # must not raise
