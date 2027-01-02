"""Owner Modify/Remove on the /memories Telegram listing (V3 item 2).

Contracts: each entry collapsible shows where/when it was learned (exact
platform, chat, learned time — "not recorded" when nothing was recorded,
derived from the session row for older entries); Modify/Remove buttons are
owner-only anywhere the owner is; Remove confirms first; Modify shows the
current text copyable with Cancel, the owner's next plain message replaces
the entry in place, and Cancel or any other command drops the pending edit.
The listing token captures the exact store scope it showed, so a deferred
tap edits that scope, never the ambient one.
"""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from tools.memory_tool_store import ENTRY_DELIMITER, MemoryStore

OWNER_ID = "42"
ENTRY_ONE = "Owner prefers tea over coffee"
ENTRY_TWO = "The build host is a small VPS"


def _source(user_id=OWNER_ID, chat_type="group"):
    return SessionSource(
        platform=Platform.TELEGRAM, user_id=user_id, chat_id="-1001",
        user_name="owner", chat_name="Test Group", chat_type=chat_type,
    )


def _setup(tmp_path, monkeypatch, entries=(ENTRY_ONE, ENTRY_TWO)):
    """Bare runner + on-disk profile store + owner-checking adapter stub."""
    from gateway.run import GatewayRunner

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    memories_dir = tmp_path / "memories"
    memories_dir.mkdir()
    (memories_dir / "MEMORY.md").write_text(
        "".join(entry + ENTRY_DELIMITER for entry in entries), encoding="utf-8")
    runner = object.__new__(GatewayRunner)
    card = AsyncMock(return_value=True)
    adapter = SimpleNamespace(
        send=AsyncMock(), send_command_card=card,
        _is_owner_user=lambda user_id, source=None: str(user_id) == OWNER_ID,
        _peer_for=lambda chat_id: chat_id,
        _mtproto_rich_request=AsyncMock(),
        _send_rich_ui=AsyncMock(),
    )
    adapter.gateway_runner = runner
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._delivery_adapter_for = lambda source: adapter
    runner._reply_anchor_for_event = lambda event: None
    return runner, adapter, memories_dir


async def _listing_token(runner, adapter):
    event = MessageEvent(text="/memories", source=_source(), message_id="m1")
    assert await runner._handle_memories_command(event) is None
    html = adapter.send_command_card.await_args.kwargs["html"]
    match = re.search(r"hm:memories:modify:([0-9a-f]+):1:0", html)
    assert match, html
    return match.group(1), html


def _callback_event():
    return SimpleNamespace(answer=AsyncMock(), message_id=77)


def _disk_entries(memories_dir):
    store = MemoryStore(memory_dir=memories_dir)
    store.load_from_disk()
    return store


# --- listing: provenance lines + buttons ---------------------------------------


@pytest.mark.asyncio
async def test_listing_shows_not_recorded_and_owner_buttons(tmp_path, monkeypatch):
    runner, adapter, _ = _setup(tmp_path, monkeypatch)
    token, html = await _listing_token(runner, adapter)
    # No provenance was ever recorded for these entries: plainly not recorded.
    assert html.count("not recorded") >= 6  # platform + chat + learned, per entry
    assert f"hm:memories:modify:{token}:1:0" in html
    assert f"hm:memories:remove:{token}:1:0" in html
    assert f"hm:memories:modify:{token}:1:1" in html
    assert ">Modify<" in html and ">Remove<" in html


@pytest.mark.asyncio
async def test_listing_shows_recorded_platform_chat_and_time(tmp_path, monkeypatch):
    runner, adapter, memories_dir = _setup(tmp_path, monkeypatch)
    store = _disk_entries(memories_dir)
    store.record_entry_origin(
        "memory", ENTRY_ONE, "agent", session_id="s1", platform="telegram",
        chat_id="-1001", chat_name="Test Group", chat_type="group")
    _token, html = await _listing_token(runner, adapter)
    assert ">telegram<" in html  # exact recorded platform name, as a badge
    assert "Test Group (group)" in html
    assert "learned:" in html and "UTC" in html


@pytest.mark.asyncio
async def test_old_entry_derives_platform_and_chat_from_session(tmp_path, monkeypatch):
    runner, adapter, memories_dir = _setup(tmp_path, monkeypatch)
    store = _disk_entries(memories_dir)
    # Pre-platform provenance: origin + session only.
    store.record_entry_origin("memory", ENTRY_ONE, "agent", session_id="sess-old")
    runner._session_db = SimpleNamespace(get_session=lambda sid: {
        "id": sid, "source": "telegram", "chat_id": "-1001",
        "chat_type": "group", "display_name": "Test Group", "thread_id": None,
        "origin_json": None,
    } if sid == "sess-old" else None)
    _token, html = await _listing_token(runner, adapter)
    assert ">telegram<" in html
    assert "Test Group (group)" in html


# --- owner gate ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_owner_tap_is_refused_and_nothing_arms(tmp_path, monkeypatch):
    from plugins.platforms.telegram.hm_action_callbacks import handle_memory_callback

    runner, adapter, memories_dir = _setup(tmp_path, monkeypatch)
    token, _html = await _listing_token(runner, adapter)
    event = _callback_event()
    await handle_memory_callback(
        adapter, event, _source(user_id="999"), f"hm:memories:remove:{token}:1:0")
    event.answer.assert_awaited_once()
    assert "Only the configured owner" in event.answer.await_args.args[0]
    assert event.answer.await_args.kwargs.get("alert") is True
    adapter._mtproto_rich_request.assert_not_awaited()
    assert _disk_entries(memories_dir).entries("memory") == [ENTRY_ONE, ENTRY_TWO]


# --- remove: confirm, cancel, stale ----------------------------------------------


@pytest.mark.asyncio
async def test_remove_confirm_deletes_and_refreshes_listing(tmp_path, monkeypatch):
    from plugins.platforms.telegram.hm_action_callbacks import handle_memory_callback

    runner, adapter, memories_dir = _setup(tmp_path, monkeypatch)
    token, _html = await _listing_token(runner, adapter)
    await handle_memory_callback(
        adapter, _callback_event(), _source(), f"hm:memories:remove:{token}:1:0")
    # Confirmation card replaced the listing; nothing deleted yet.
    adapter._mtproto_rich_request.assert_awaited_once()
    assert _disk_entries(memories_dir).entries("memory") == [ENTRY_ONE, ENTRY_TWO]
    confirm_token = next(iter(runner._memories_remove_confirm_tokens))
    adapter._mtproto_rich_request.reset_mock()
    event = _callback_event()
    await handle_memory_callback(
        adapter, event, _source(), f"hm:memories:remove:confirm:{confirm_token}")
    assert _disk_entries(memories_dir).entries("memory") == [ENTRY_TWO]
    # Listing re-rendered without the removed entry; confirm token is single-use.
    adapter._mtproto_rich_request.assert_awaited_once()
    assert runner._memories_remove_confirm_tokens == {}
    rows = runner._memories_page_tokens[token]["rows"]
    assert [row["text"] for row in rows] == [ENTRY_TWO]


@pytest.mark.asyncio
async def test_remove_cancel_restores_listing_and_keeps_entry(tmp_path, monkeypatch):
    from plugins.platforms.telegram.hm_action_callbacks import handle_memory_callback

    runner, adapter, memories_dir = _setup(tmp_path, monkeypatch)
    token, _html = await _listing_token(runner, adapter)
    await handle_memory_callback(
        adapter, _callback_event(), _source(), f"hm:memories:remove:{token}:1:1")
    adapter._mtproto_rich_request.reset_mock()
    await handle_memory_callback(
        adapter, _callback_event(), _source(), f"hm:memories:remove:cancel:{token}:1")
    adapter._mtproto_rich_request.assert_awaited_once()
    assert _disk_entries(memories_dir).entries("memory") == [ENTRY_ONE, ENTRY_TWO]


# --- modify: card, plain text, cancel, command ------------------------------------


async def _arm_modify(runner, adapter, token, index=0):
    from plugins.platforms.telegram.hm_action_callbacks import handle_memory_callback

    await handle_memory_callback(
        adapter, _callback_event(), _source(), f"hm:memories:modify:{token}:1:{index}")
    adapter._send_rich_ui.assert_awaited_once()
    return adapter._send_rich_ui.await_args.args[1]


@pytest.mark.asyncio
async def test_modify_card_shows_copyable_current_text(tmp_path, monkeypatch):
    runner, adapter, _ = _setup(tmp_path, monkeypatch)
    token, _html = await _listing_token(runner, adapter)
    card_html = await _arm_modify(runner, adapter, token)
    assert "You are modifying this memory" in card_html
    assert "<details>" in card_html and ENTRY_ONE in card_html
    assert 'type="copy_text"' in card_html  # short entry: copy button fits
    markup = adapter._send_rich_ui.await_args.args[2]
    assert markup is not None  # Cancel button rides beside the card


@pytest.mark.asyncio
async def test_modify_next_plain_message_replaces_in_place(tmp_path, monkeypatch):
    runner, adapter, memories_dir = _setup(tmp_path, monkeypatch)
    token, _html = await _listing_token(runner, adapter)
    await _arm_modify(runner, adapter, token, index=1)
    source = _source()
    key = runner._memory_modify_key(source)
    event = MessageEvent(text="The build host is a large VPS", source=source)
    reply = await runner._hm_memory_modify_reply(event, source, key)
    assert reply == "Memory updated."
    store = _disk_entries(memories_dir)
    # Same position, other entry untouched.
    assert store.entries("memory") == [ENTRY_ONE, "The build host is a large VPS"]
    provenance = store.entry_provenance("memory", "The build host is a large VPS")
    assert provenance["origin_class"] == "owner"
    assert provenance["platform"] == "telegram"
    assert provenance["chat_name"] == "Test Group"
    assert runner._pending_memory_modify == {}


@pytest.mark.asyncio
async def test_modify_cancel_button_drops_pending_edit(tmp_path, monkeypatch):
    from plugins.platforms.telegram.hm_action_callbacks import handle_memory_callback

    runner, adapter, memories_dir = _setup(tmp_path, monkeypatch)
    token, _html = await _listing_token(runner, adapter)
    await _arm_modify(runner, adapter, token)
    await handle_memory_callback(
        adapter, _callback_event(), _source(), "hm:memories:modify:cancel")
    assert runner._pending_memory_modify == {}
    source = _source()
    event = MessageEvent(text="replacement that must not land", source=source)
    assert await runner._hm_memory_modify_reply(
        event, source, runner._memory_modify_key(source)) is None
    assert _disk_entries(memories_dir).entries("memory") == [ENTRY_ONE, ENTRY_TWO]


@pytest.mark.asyncio
async def test_modify_any_command_cancels_and_proceeds(tmp_path, monkeypatch):
    runner, adapter, memories_dir = _setup(tmp_path, monkeypatch)
    token, _html = await _listing_token(runner, adapter)
    await _arm_modify(runner, adapter, token)
    source = _source()
    key = runner._memory_modify_key(source)
    event = MessageEvent(text="/status", source=source)
    # None: the command itself proceeds; the pending edit is gone.
    assert await runner._hm_memory_modify_reply(event, source, key) is None
    assert runner._pending_memory_modify == {}
    event = MessageEvent(text="replacement that must not land", source=source)
    assert await runner._hm_memory_modify_reply(event, source, key) is None
    assert _disk_entries(memories_dir).entries("memory") == [ENTRY_ONE, ENTRY_TWO]


@pytest.mark.asyncio
async def test_modify_slash_cancel_replies_and_drops(tmp_path, monkeypatch):
    runner, adapter, _ = _setup(tmp_path, monkeypatch)
    token, _html = await _listing_token(runner, adapter)
    await _arm_modify(runner, adapter, token)
    source = _source()
    event = MessageEvent(text="/cancel", source=source)
    reply = await runner._hm_memory_modify_reply(
        event, source, runner._memory_modify_key(source))
    assert reply == "Memory modification cancelled."
    assert runner._pending_memory_modify == {}


@pytest.mark.asyncio
async def test_modify_other_user_message_never_consumes(tmp_path, monkeypatch):
    runner, adapter, memories_dir = _setup(tmp_path, monkeypatch)
    token, _html = await _listing_token(runner, adapter)
    await _arm_modify(runner, adapter, token)
    key = runner._memory_modify_key(_source())
    other = _source(user_id="999")
    event = MessageEvent(text="hostile replacement", source=other)
    assert await runner._hm_memory_modify_reply(event, other, key) is None
    assert runner._pending_memory_modify != {}  # still armed for the owner
    assert _disk_entries(memories_dir).entries("memory") == [ENTRY_ONE, ENTRY_TWO]


@pytest.mark.asyncio
async def test_modify_stale_entry_is_refused_cleanly(tmp_path, monkeypatch):
    from plugins.platforms.telegram.hm_action_callbacks import handle_memory_callback

    runner, adapter, memories_dir = _setup(tmp_path, monkeypatch)
    token, _html = await _listing_token(runner, adapter)
    # Entry changed after the listing was made.
    (memories_dir / "MEMORY.md").write_text(
        "changed entry" + ENTRY_DELIMITER + ENTRY_TWO + ENTRY_DELIMITER,
        encoding="utf-8")
    event = _callback_event()
    await handle_memory_callback(
        adapter, event, _source(), f"hm:memories:modify:{token}:1:0")
    adapter._send_rich_ui.assert_not_awaited()
    assert "changed since the listing" in event.answer.await_args.args[0]
    assert _disk_entries(memories_dir).entries("memory")[0] == "changed entry"
