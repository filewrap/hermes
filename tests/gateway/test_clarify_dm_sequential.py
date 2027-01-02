"""DM clarify delivery is announced and numbered, one question at a time.

Real ``TurnRunner._clarify_callback_sync`` + real ``approval.clarify_gateway``
+ a real gateway loop thread, as in ``test_clarify_delivery_fallback``. The
adapter records every send in order and answers each card as it is rendered,
so the recorded order is the order the user would see: announcement first,
then question 1, its answer, question 2, and so on — all inside the one
clarify call. Group delivery and a single DM question keep the existing
asking-card design: no announcement, no numbering.
"""

import asyncio
import threading
from types import SimpleNamespace

import pytest

from gateway.platforms.base import BasePlatformAdapter, SendResult
from approval import clarify_gateway as cm


def _questions(*texts):
    return [{"qid": f"q{i}", "question": text, "choices": ["alpha", "beta"],
             "multi_select": False} for i, text in enumerate(texts)]


class _RecordingAdapter(BasePlatformAdapter):
    """Native card override; records sends in order, answers each card on render."""

    def __init__(self, announce_fails=False):
        self.events: list[tuple[str, str]] = []
        self.announce_fails = announce_fails

    def pause_typing_for_chat(self, chat_id):
        return None

    def resume_typing_for_chat(self, chat_id):
        return None

    async def send_clarify(self, chat_id, question, choices, clarify_id, session_key, metadata=None):
        self.events.append(("card", question))
        cm.resolve_gateway_clarify(clarify_id, choices[0])
        return SendResult(success=True, message_id=f"card-{clarify_id}")

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.events.append(("text", content))
        if self.announce_fails:
            return SendResult(success=False, error="Timed out")
        return SendResult(success=True, message_id="t1")

    async def connect(self):
        return True

    async def disconnect(self):
        return None

    async def get_chat_info(self, chat_id):
        return {}


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)


def _runner(adapter, loop, monkeypatch, chat_type):
    from gateway.run_turn_runner import TurnRunner

    runner = object.__new__(TurnRunner)
    runner._ctx = SimpleNamespace(
        _status_adapter=adapter, _status_chat_id="42", _status_thread_metadata=None,
        session_key="sk-dm-sequential", stream_consumer_holder=[None], _loop_for_step=loop,
        mute_notification_reply=False,
        source=SimpleNamespace(platform="telegram", chat_type=chat_type,
                               user_id="7", user_name="Owner", message_id="99", is_bot=False))
    runner._close_native_stream_boundary = lambda *a, **k: None
    monkeypatch.setattr(cm, "get_clarify_timeout", lambda: 5)
    return runner


def test_dm_questions_are_announced_then_asked_one_by_one_numbered(loop, monkeypatch):
    adapter = _RecordingAdapter()
    reply = _runner(adapter, loop, monkeypatch, "dm")._clarify_callback_sync(
        _questions("First?", "Second?", "Third?"))
    assert reply == {"answers": {"q0": "alpha", "q1": "alpha", "q2": "alpha"},
                     "outcome": "submitted"}
    kinds = [kind for kind, _ in adapter.events]
    assert kinds == ["text", "card", "card", "card"]
    assert "3 questions" in adapter.events[0][1]
    cards = [text for kind, text in adapter.events if kind == "card"]
    assert cards[0].startswith("Question 1 of 3: First?")
    assert cards[1].startswith("Question 2 of 3: Second?")
    assert cards[2].startswith("Question 3 of 3: Third?")


def test_group_questions_keep_the_existing_card_design(loop, monkeypatch):
    adapter = _RecordingAdapter()
    reply = _runner(adapter, loop, monkeypatch, "group")._clarify_callback_sync(
        _questions("First?", "Second?"))
    assert reply["outcome"] == "submitted"
    assert [kind for kind, _ in adapter.events] == ["card", "card"]
    assert adapter.events[0][1].startswith("First?")
    assert adapter.events[1][1].startswith("Second?")


def test_single_dm_question_is_not_announced_or_numbered(loop, monkeypatch):
    adapter = _RecordingAdapter()
    reply = _runner(adapter, loop, monkeypatch, "dm")._clarify_callback_sync(
        _questions("Only?"))
    assert reply == {"answers": {"q0": "alpha"}, "outcome": "submitted"}
    assert [kind for kind, _ in adapter.events] == ["card"]
    assert adapter.events[0][1].startswith("Only?")


def test_failed_announcement_never_blocks_the_questions(loop, monkeypatch):
    adapter = _RecordingAdapter(announce_fails=True)
    reply = _runner(adapter, loop, monkeypatch, "dm")._clarify_callback_sync(
        _questions("First?", "Second?"))
    assert reply == {"answers": {"q0": "alpha", "q1": "alpha"}, "outcome": "submitted"}
    cards = [text for kind, text in adapter.events if kind == "card"]
    assert cards[0].startswith("Question 1 of 2: First?")
    assert cards[1].startswith("Question 2 of 2: Second?")
