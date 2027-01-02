"""Stranger /start owner notice: dedupe record, denial, granted profile pill."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from plugins.platforms.telegram.stranger_notice import (
    PRIVATE_DENIAL, get_notice, pop_notice, record_notice)


def test_notice_record_persists_and_pops(tmp_path):
    record_notice(tmp_path, "201", owner_id="100", chat_id="100", message_id=55)
    assert get_notice(tmp_path, "201") == {
        "owner_id": "100", "chat_id": "100", "message_id": "55"}
    assert pop_notice(tmp_path, "201")["message_id"] == "55"
    assert get_notice(tmp_path, "201") is None


@pytest.mark.asyncio
async def test_notify_owner_once_for_repeated_stranger_start(tmp_path):
    from plugins.platforms.telegram.telethon_adapter import TelethonAdapter
    adapter = object.__new__(TelethonAdapter)
    adapter._bot_name = "Hermes"
    adapter._send_owner_start_notice = AsyncMock(return_value=SimpleNamespace(id=55))
    source = SimpleNamespace(user_name="Alex")
    for _ in range(50):
        await adapter._notify_owner_of_start(
            "100", "201", {"allowed": False}, {}, source, home=tmp_path)
    assert adapter._send_owner_start_notice.await_count == 1
    assert get_notice(tmp_path, "201")["message_id"] == "55"


def test_private_denial_wording():
    assert PRIVATE_DENIAL == "This bot is private and you are not allowed to use it."


def test_access_granted_name_is_profile_button():
    from plugins.platforms.telegram.access_ui import allow_success_view
    html = allow_success_view({"id": "201", "name": "Alex"}, isolated=True,
                              chat_label="DM", bot_name="Hermes")
    assert "Access granted" in html
    assert "tg://user?id=201" in html and "Alex" in html
