"""An approval card answered anywhere but on its own buttons shows what was decided, and keeps no live buttons."""
import itertools
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from approval import gate
from approval.gateway_wait import _ApprovalEntry
from gateway import run_turn_runner_approval_settle as settle
from gateway.platforms.base import SendResult
from tests.gateway.test_slack_approval_buttons import _make_adapter as slack_adapter
from tests.waiting import async_wait_until


def telegram_adapter():
    """A TelethonAdapter with only the seams ``send_exec_approval`` touches stubbed,
    mirroring tests/plugins/platforms/telegram/test_exec_approval_card.py."""
    from gateway.platforms.base import Platform
    from plugins.platforms.telegram.telethon_adapter import TelethonAdapter

    adapter = TelethonAdapter.__new__(TelethonAdapter)
    adapter._client = object()
    adapter.config = SimpleNamespace(extra={})
    adapter.platform = Platform.TELEGRAM
    adapter.gateway_runner = Mock()
    adapter._approval_state = {}
    adapter._approval_counter = itertools.count(1)
    adapter._peer_for = lambda chat_id: f"peer:{chat_id}"
    adapter._business_blocked = lambda *_a: False
    adapter._reply_top_target = lambda _metadata: None
    adapter._reply_target = lambda *_a: None
    adapter._sent_message_id = lambda res, **_kw: str(res.id)
    adapter._authorized = lambda _source: True
    adapter._settings_home = lambda _source: "/tmp/test-home"
    return adapter


SESSION = "agent:main:chat:dm:1"


@pytest.fixture
def waiting(monkeypatch):
    monkeypatch.setattr(settle, "_CARD_EDIT_RETRY_DELAYS_S", (0.0, 0.0), raising=False)
    entry = _ApprovalEntry({"command": "rm -rf build", "description": "recursive delete", "pattern_key": "k"})
    with gate._lock:
        gate._gateway_queues[SESSION] = [entry]
    yield entry
    with gate._lock:
        gate._gateway_queues.pop(SESSION, None)


def _end(entry, result, reason):
    """What ``_await_gateway_decision`` does when the wait is over."""
    entry.result, entry.cancelled = result, result is None
    for observer in entry.observers:
        observer(reason)


async def _card(platform, entry, edits, *, while_sending=lambda: None):
    adapter = slack_adapter() if platform == "slack" else telegram_adapter()
    sent = {"ts": "1.2", "channel": "C1"} if platform == "slack" else SimpleNamespace(id=42)
    if platform == "slack":
        post = AsyncMock(side_effect=lambda **_k: (while_sending(), sent)[1])
        adapter._team_clients["T1"].chat_postMessage = post
    else:
        async def post(_request):
            while_sending()
            return sent
        adapter._mtproto_rich_request = post
    adapter.edit_message = AsyncMock(side_effect=[SendResult(success=ok, error=None if ok else "flood") for ok in edits])
    await adapter.send_exec_approval(
        chat_id="C1" if platform == "slack" else "12345", command="rm -rf build", session_key=SESSION,
        description="recursive delete", request_id=entry.data["request_id"],
        metadata={"team_id": "T1"} if platform == "slack" else
        {"team_id": "T1", "owner_user_id": "12345", "profile_home": "/tmp/test-home", "user_id": "12345"})
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["slack", "telegram"])
@pytest.mark.parametrize("result, reason, shown, while_sending", [
    ("deny", "answered", "Denied", False), ("once", "answered", "Approved once", True),
    (None, "interrupted", "withdrawn", False)])
async def test_a_card_answered_elsewhere_ends_in_the_decided_state(waiting, platform, result, reason, shown, while_sending):
    def end():
        _end(waiting, result, reason)
        gate._gateway_queues.pop(SESSION, None)

    adapter = await _card(platform, waiting, [False, True], while_sending=end if while_sending else lambda: None)
    if not while_sending:
        end()

    await async_wait_until(lambda: adapter.edit_message.await_count == 2, what="the refused edit tried again")
    _chat, message_id, body = adapter.edit_message.await_args.args
    assert message_id == ("1.2" if platform == "slack" else "42")
    assert shown.lower() in body.lower() and "rm -rf build" in body
    # A busy chat skips a preview edit; the metadata names the workspace the card was sent from.
    expected_metadata = {"team_id": "T1"} if platform == "slack" else {
        "team_id": "T1", "owner_user_id": "12345", "profile_home": "/tmp/test-home", "user_id": "12345"}
    assert adapter.edit_message.await_args.kwargs == {"finalize": True, "metadata": expected_metadata}


@pytest.mark.asyncio
async def test_a_tap_shows_the_earlier_answer_when_the_card_could_not_be_edited(waiting):
    waiting.data["jobs"] = [{"index": 1, "name": "backup"}, {"index": 2, "name": "report"}]
    adapter = await _card("telegram", waiting, [False, False, False])
    waiting.include = [2]
    _end(waiting, "once", "answered")
    await async_wait_until(lambda: adapter.edit_message.await_count == 3, what="every edit refused")

    # A late tap on the still-live buttons: the Telethon callback handler finds the
    # request already answered and edits the card to that answer, not "expired".
    edits = []

    async def capture_edit(request):
        edits.append(request)
        return SimpleNamespace(id=42)

    adapter._mtproto_rich_request = capture_edit
    adapter._source = AsyncMock(return_value=SimpleNamespace(
        chat_id="12345", user_id="12345", user_name="Ana"))
    adapter._callback_card_thread_id = AsyncMock(return_value=None)
    event = SimpleNamespace(message_id=42)
    with patch("plugins.platforms.telegram.telethon_adapter.answer_callback", new=AsyncMock()), \
            patch("approval.gate.resolve_gateway_approval", return_value=0):
        await adapter._handle_exec_approval_callback(
            event, f"ea:deny:{next(iter(adapter._approval_state))}")

    said = edits[-1].message
    assert "Approved once" in said and "1 of 2" in said and "report" in said and "expired" not in said.lower()
