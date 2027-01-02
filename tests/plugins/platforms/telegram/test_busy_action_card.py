"""Tests for Telegram MTProto busy action card and callback actions."""
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon import types

from gateway.platforms.base import Platform
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter

# The fork's zero-emoji convention: no emoji codepoints in any user-facing
# busy-card label or card text. Covers emoticons/pictographs, dingbats and
# misc symbols, arrows, and the variation selector / zero-width joiner that
# turn a plain symbol into an emoji presentation.
_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U00002190-\U000021FF"
    "\U00002B00-\U00002BFF"
    "\U0000FE0F"
    "\U0000200D"
    "\U0001F1E6-\U0001F1FF"
    "]"
)


def _assert_emoji_free(*texts: str) -> None:
    for text in texts:
        assert not _EMOJI_RE.search(text or ""), f"emoji found in: {text!r}"


class FakeClient:
    def __init__(self):
        self.sent_messages = []

    async def __call__(self, request):
        self.sent_messages.append(request)
        return SimpleNamespace(id=101)


@pytest.fixture
def fake_adapter():
    adapter = TelethonAdapter.__new__(TelethonAdapter)
    adapter._client = FakeClient()
    adapter.config = SimpleNamespace(extra={})
    adapter.gateway_runner = Mock()
    adapter._busy_action_tokens = {}
    adapter._session_busy_action_cards = {}
    adapter._peer_for = lambda _chat_id: types.PeerUser(12345)
    adapter._authorized = lambda _src: True
    adapter._is_owner_user = lambda _uid, _src=None: True
    adapter._route_control_request = None
    adapter._sent_message_id = lambda res, **kw: str(res.id)
    return adapter


@pytest.mark.asyncio
async def test_send_busy_action_card_creates_rich_message_and_tokens(fake_adapter):
    source = SimpleNamespace(chat_id="12345", user_id="12345", thread_id=None, profile="main", platform=Platform.TELEGRAM, chat_type="dm")
    event = SimpleNamespace(
        source=source,
        text="What is the weather?",
        message_id=999,
        created=1000.0,
    )

    result = await fake_adapter.send_busy_action_card(
        event=event,
        message="Hermes is already working on a task.",
        running_agent=SimpleNamespace(),
    )
    assert result is True
    assert len(fake_adapter._client.sent_messages) == 1
    sent_request = fake_adapter._client.sent_messages[0]

    markup = getattr(sent_request, "reply_markup", None)
    assert markup is not None
    callbacks = []
    for row in markup.rows:
        for btn in row.buttons:
            if isinstance(btn.type, types.InlineButtonTypeCallback):
                callbacks.append(btn.type.data.decode("ascii"))

    assert any(c.startswith("hm:busy:inject:") for c in callbacks)
    assert any(c.startswith("hm:busy:now:") for c in callbacks)
    assert any(c.startswith("hm:busy:queue:") for c in callbacks)
    assert any(c.startswith("hm:busy:stop:") for c in callbacks)
    assert any(c.startswith("hm:busy:cancel:") for c in callbacks)
    # hm:run:/ nav buttons removed: the busy card carries no re-dispatch buttons.
    assert not any(c.startswith("hm:run:") for c in callbacks)
    assert "/status shows the current task." in sent_request.message  # one short footer line
    assert "**Options:**" not in sent_request.message  # the buttons carry the options


@pytest.mark.asyncio
async def test_busy_card_quotes_alert_line_and_trims_prose(fake_adapter):
    """The redirect ack's alert line renders as a block quote; the Options
    list and the long tip are gone, leaving one short footer line."""
    source = SimpleNamespace(chat_id="12345", user_id="12345", thread_id=None, profile="main", platform=Platform.TELEGRAM, chat_type="dm")
    event = SimpleNamespace(
        source=source,
        text="actually use the other model",
        message_id=999,
        created=1000.0,
    )

    result = await fake_adapter.send_busy_action_card(
        event=event,
        message=(
            "↪ Redirected current run. I'll adjust using your correction.\n\n"
            "💡 First-time tip — I redirected the current run using your message. "
            "This notice won't appear again."
        ),
        running_agent=SimpleNamespace(),
    )
    assert result is True
    sent_request = fake_adapter._client.sent_messages[0]
    body = sent_request.message or ""
    assert "<b>Hermes is busy</b>" in body
    assert "Redirected current run" in body
    assert "<blockquote>I&#x27;ll adjust using your correction.</blockquote>" in body  # apostrophe is HTML-escaped
    assert "**Options:**" not in body
    assert "Inject into task**: Steer" not in body
    assert "First-time tip" not in body  # the hint paragraph is dropped from the card
    assert body.count("<i>") == 1  # exactly one short footer line
    labels = [btn.text for row in sent_request.reply_markup.rows for btn in row.buttons]
    assert labels == ["Inject into task", "Answer now", "Keep in queue", "Stop current task", "Cancel my message"]


def test_busy_card_body_sections_are_paragraphs_not_bare_newlines():
    """Rich HTML collapses bare whitespace: title, head line, alert quote and
    footer must be block elements or every entity renders on one line."""
    body = TelethonAdapter._busy_action_card_body(
        "Subagent working — your message is queued for when it finishes "
        "(use /stop to cancel everything)."
    )
    assert body == (
        "<p><b>Hermes is busy</b></p>"
        "<p>Subagent working — your message is queued for when it finishes "
        "(use /stop to cancel everything).</p>"
        "<p><i>/status shows the current task.</i></p>"
    )
    quoted = TelethonAdapter._busy_action_card_body(
        "Redirected current run. I'll adjust using your correction."
    )
    assert "<p>Redirected current run.</p>" in quoted
    assert "<blockquote>I&#x27;ll adjust using your correction.</blockquote>" in quoted
    assert quoted.endswith("<p><i>/status shows the current task.</i></p>")


@pytest.mark.asyncio
async def test_handle_busy_action_inject(fake_adapter):
    source = SimpleNamespace(chat_id="12345", user_id="12345", thread_id=None, profile="main", platform=Platform.TELEGRAM, chat_type="dm")
    agent = Mock()
    agent.is_busy = Mock(return_value=True)
    agent.steer = Mock(return_value=True)

    event_obj = SimpleNamespace(source=source, text="Please also check humidity")
    token = "abcdef0123"
    session_key = "agent:main:telegram:dm:12345"
    fake_adapter._busy_action_tokens[token] = {
        "session_key": session_key,
        "event": event_obj,
        "text": event_obj.text,
        "created_at": 1000.0,
    }

    fake_runner = Mock()
    fake_runner._peek_session_state = Mock(return_value=SimpleNamespace(turn=SimpleNamespace(agent=agent)))
    fake_runner.pending_events = {session_key: [event_obj]}
    fake_adapter.gateway_runner = fake_runner

    cb_event = Mock()
    cb_event.message_id = 555
    cb_event.answer = AsyncMock()
    fake_adapter._mtproto_rich_request = AsyncMock()

    await fake_adapter._handle_busy_action_callback(cb_event, source, f"hm:busy:inject:{token}")
    agent.steer.assert_called_once_with("Please also check humidity")
    cb_event.answer.assert_called_once()
    assert token not in fake_adapter._busy_action_tokens


@pytest.mark.asyncio
async def test_handle_busy_action_stop(fake_adapter):
    source = SimpleNamespace(chat_id="12345", user_id="12345", thread_id=None, profile="main", platform=Platform.TELEGRAM, chat_type="dm")
    agent = Mock()
    agent.is_busy = Mock(return_value=True)

    event_obj = SimpleNamespace(source=source, text="stop task")
    token = "stoptoken1"
    session_key = "agent:main:telegram:dm:12345"
    fake_adapter._busy_action_tokens[token] = {
        "session_key": session_key,
        "event": event_obj,
        "text": event_obj.text,
        "created_at": 1000.0,
    }

    fake_runner = Mock()
    fake_runner._peek_session_state = Mock(return_value=SimpleNamespace(turn=SimpleNamespace(agent=agent)))
    fake_adapter.gateway_runner = fake_runner

    cb_event = Mock()
    cb_event.message_id = 556
    cb_event.answer = AsyncMock()
    fake_adapter._mtproto_rich_request = AsyncMock()

    await fake_adapter._handle_busy_action_callback(cb_event, source, f"hm:busy:stop:{token}")
    agent.interrupt.assert_called_once_with("Stopped by user")
    fake_runner._release_running_agent_state.assert_called_once_with(session_key)
    cb_event.answer.assert_called_once()


@pytest.mark.asyncio
async def test_busy_action_card_labels_body_and_edits_are_emoji_free(fake_adapter):
    source = SimpleNamespace(chat_id="12345", user_id="12345", thread_id=None, profile="main", platform=Platform.TELEGRAM, chat_type="dm")
    event = SimpleNamespace(source=source, text="What is the weather?", message_id=999, created=1000.0)

    assert await fake_adapter.send_busy_action_card(
        event=event, message="Hermes is already working on a task.", running_agent=SimpleNamespace(),
    )
    sent_request = fake_adapter._client.sent_messages[0]
    labels = [btn.text for row in sent_request.reply_markup.rows for btn in row.buttons]
    assert labels, "busy card must carry action buttons"
    _assert_emoji_free(*labels, sent_request.message or "")

    # The post-action card edits (inject / answer-now / stop) are user-facing
    # text too: they must stay emoji-free as well.
    agent = Mock()
    agent.is_busy = Mock(return_value=True)
    agent.steer = Mock(return_value=True)
    fake_runner = Mock()
    fake_runner._peek_session_state = Mock(return_value=SimpleNamespace(turn=SimpleNamespace(agent=agent)))
    fake_runner._interrupt_running_agent_for_busy_event = AsyncMock()
    fake_adapter.gateway_runner = fake_runner
    fake_adapter._mtproto_rich_request = AsyncMock()

    for action, token in (("inject", "emojitok1"), ("now", "emojitok2"), ("stop", "emojitok3")):
        event_obj = SimpleNamespace(source=source, text="Please also check humidity")
        fake_adapter._busy_action_tokens[token] = {
            "session_key": "agent:main:telegram:dm:12345",
            "event": event_obj,
            "text": event_obj.text,
            "created_at": 1000.0,
        }
        cb_event = Mock()
        cb_event.message_id = 557
        cb_event.answer = AsyncMock()
        await fake_adapter._handle_busy_action_callback(cb_event, source, f"hm:busy:{action}:{token}")
        edit_request = fake_adapter._mtproto_rich_request.await_args.args[0]
        _assert_emoji_free(edit_request.message or "")


@pytest.mark.asyncio
async def test_handle_busy_action_cancel_removes_only_the_new_message(fake_adapter):
    """Cancel my message: the pending/queued new event is removed, the
    running agent is not interrupted, steered or released."""
    source = SimpleNamespace(chat_id="12345", user_id="12345", thread_id=None, profile="main", platform=Platform.TELEGRAM, chat_type="dm")
    agent = Mock()
    event_obj = SimpleNamespace(source=source, text="hi (accidental duplicate)", message_id="999")
    other = SimpleNamespace(source=source, text="earlier queued", message_id="998")
    token = "canceltok1"
    session_key = "agent:main:telegram:dm:12345"
    fake_adapter._busy_action_tokens[token] = {
        "session_key": session_key, "event": event_obj,
        "text": event_obj.text, "created_at": 1000.0,
    }
    fake_adapter._pending_messages = {session_key: event_obj}
    state = SimpleNamespace(
        turn=SimpleNamespace(agent=agent),
        conversation=SimpleNamespace(queued_events=[other, event_obj]),
    )
    fake_runner = Mock()
    fake_runner._peek_session_state = Mock(return_value=state)
    fake_adapter.gateway_runner = fake_runner
    cb_event = Mock()
    cb_event.message_id = 558
    cb_event.answer = AsyncMock()
    fake_adapter._mtproto_rich_request = AsyncMock()
    fake_adapter.delete_message = AsyncMock(return_value=True)
    fake_adapter.handle_message = AsyncMock()

    await fake_adapter._handle_busy_action_callback(cb_event, source, f"hm:busy:cancel:{token}")

    assert session_key not in fake_adapter._pending_messages
    assert state.conversation.queued_events == [other]
    agent.interrupt.assert_not_called()
    agent.steer.assert_not_called()
    fake_runner._release_running_agent_state.assert_not_called()
    fake_runner._interrupt_running_agent_for_busy_event.assert_not_called()
    cb_event.answer.assert_called_once()
    assert token not in fake_adapter._busy_action_tokens
    # Only the busy card (558) is deleted — never the user's own message (999),
    # and the card is deleted, not edited into a "cancelled" card.
    fake_adapter.delete_message.assert_awaited_once_with("12345", "558")
    fake_adapter._mtproto_rich_request.assert_not_awaited()
    # No turn can dispatch for the cancelled message when the current task
    # finishes: the pending slot the drain pops is empty, the queue holds
    # only the earlier event, and nothing was handed to the turn path.
    assert fake_adapter._pending_messages.pop(session_key, None) is None
    assert event_obj not in state.conversation.queued_events
    fake_adapter.handle_message.assert_not_awaited()


def _cancel_setup(fake_adapter, event_obj, *, pending=None, queued=(), turn=None):
    source = event_obj.source
    token = "canceltokx"
    session_key = "agent:main:telegram:dm:12345"
    fake_adapter._busy_action_tokens[token] = {
        "session_key": session_key, "event": event_obj,
        "text": event_obj.text, "created_at": 1000.0,
    }
    fake_adapter._pending_messages = dict(pending or {})
    state = SimpleNamespace(
        turn=turn or SimpleNamespace(agent=Mock(), event=None, follow_up_event=None),
        conversation=SimpleNamespace(queued_events=list(queued)),
    )
    fake_runner = Mock()
    fake_runner._peek_session_state = Mock(return_value=state)
    fake_adapter.gateway_runner = fake_runner
    cb_event = Mock()
    cb_event.message_id = 558
    cb_event.answer = AsyncMock()
    fake_adapter.delete_message = AsyncMock(return_value=True)
    return source, session_key, state, cb_event, f"hm:busy:cancel:{token}"


@pytest.mark.asyncio
async def test_cancel_with_nothing_queued_is_honest_and_keeps_other_pending(fake_adapter):
    """Nothing removed -> no success claim; an unrelated pending message survives."""
    source = SimpleNamespace(chat_id="12345", user_id="12345", thread_id=None, profile="main", platform=Platform.TELEGRAM, chat_type="dm")
    event_obj = SimpleNamespace(source=source, text="cancel me", message_id="999")
    other = SimpleNamespace(source=source, text="keep me", message_id="998")
    src, key, _state, cb, data = _cancel_setup(
        fake_adapter, event_obj, pending={"agent:main:telegram:dm:12345": other})
    await fake_adapter._handle_busy_action_callback(cb, src, data)
    assert fake_adapter._pending_messages[key] is other
    answer = cb.answer.await_args.args[0]
    assert "was cancelled" not in answer
    assert "already" in answer
    assert cb.answer.await_args.kwargs.get("alert") is True


@pytest.mark.asyncio
async def test_cancel_strips_merged_segment_and_debounce_burst_steer_copies(fake_adapter):
    """Merged identity: cancelled text absorbed into other events/buffers is stripped,
    the surviving text stays, and only then is success claimed."""
    source = SimpleNamespace(chat_id="12345", user_id="12345", thread_id=None, profile="main", platform=Platform.TELEGRAM, chat_type="dm")
    event_obj = SimpleNamespace(source=source, text="cancel me", message_id="999")
    merged = SimpleNamespace(source=source, text="keep this\n\ncancel me", message_id="1000")
    agent = Mock()
    agent._pending_steer = "cancel me"
    agent._pending_steer_parts = []
    turn = SimpleNamespace(agent=agent, event=SimpleNamespace(text="main", message_id="1"),
                           follow_up_event=None)
    src, key, state, cb, data = _cancel_setup(fake_adapter, event_obj, queued=[merged], turn=turn)
    debounce_event = SimpleNamespace(source=source, text="cancel me", message_id="999")
    fake_adapter._text_debounce = {key: SimpleNamespace(
        event=debounce_event, queued=[], cancel_timer=Mock())}
    burst_head = SimpleNamespace(source=source, text="burst keep\ncancel me", message_id="1001")
    fake_adapter._shared_bursts = {key: SimpleNamespace(
        head=burst_head, absorbed=[event_obj],
        timer=Mock(), done=Mock(done=Mock(return_value=True)))}
    await fake_adapter._handle_busy_action_callback(cb, src, data)
    assert merged.text == "keep this"
    assert state.conversation.queued_events == [merged]
    assert key not in fake_adapter._text_debounce
    assert burst_head.text == "burst keep"
    assert agent._pending_steer is None
    assert "was cancelled" in cb.answer.await_args.args[0]
    agent.interrupt.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_already_started_follow_up_interrupts_honestly(fake_adapter):
    """Follow-up already drained/running: interrupt it and say so, never claim queued-cancel."""
    source = SimpleNamespace(chat_id="12345", user_id="12345", thread_id=None, profile="main", platform=Platform.TELEGRAM, chat_type="dm")
    event_obj = SimpleNamespace(source=source, text="cancel me", message_id="999")
    agent = Mock()
    turn = SimpleNamespace(agent=agent, event=SimpleNamespace(text="main", message_id="1"),
                           follow_up_event=event_obj)
    src, _key, _state, cb, data = _cancel_setup(fake_adapter, event_obj, turn=turn)
    await fake_adapter._handle_busy_action_callback(cb, src, data)
    agent.interrupt.assert_called_once()
    answer = cb.answer.await_args.args[0]
    assert "already started" in answer
    assert "keeps running" not in answer
