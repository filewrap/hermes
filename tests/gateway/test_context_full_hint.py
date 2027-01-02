"""Context-full hint (Pending List V2 item 3): one self-deleting hint per approach.

Fires once when usage reaches 90% of the compressor's effective threshold,
stays silent while the session remains near/full, re-arms after usage drops
(compression / new session / larger window), and deletes itself after ~120s.
"""

import asyncio
from types import SimpleNamespace

import pytest

from gateway.context_full_hint import (
    HINT_DELETE_AFTER_SECONDS,
    ContextFullHintTracker,
    context_full_hint_enabled,
    schedule_context_full_hint,
    send_context_full_hint,
)

# Window 200K, compression threshold 100K (50%): hint at 90K, re-arm below 80K.
WINDOW = 200_000
THRESHOLD = 100_000


def observe(tracker, used, key="s1", threshold=THRESHOLD, window=WINDOW):
    return tracker.observe(
        key, used_tokens=used, threshold_tokens=threshold, context_length=window)


def test_below_threshold_nothing():
    tracker = ContextFullHintTracker()
    assert observe(tracker, 50_000) is None
    assert observe(tracker, 89_999) is None


def test_fires_once_crossing_near_limit_not_again_while_full():
    tracker = ContextFullHintTracker()
    text = observe(tracker, 90_000)
    assert text is not None
    assert "compression threshold" in text
    assert "45% of the window" in text  # window %, like the footer shows
    assert "compression will run soon" in text
    # Next turns while full / still climbing: no per-turn spam.
    assert observe(tracker, 95_000) is None
    assert observe(tracker, 120_000) is None
    assert observe(tracker, 90_000) is None


def test_hysteresis_hovering_does_not_refire():
    tracker = ContextFullHintTracker()
    assert observe(tracker, 92_000) is not None
    assert observe(tracker, 85_000) is None  # below trigger, above re-arm
    assert observe(tracker, 95_000) is None  # back over: still the same approach


def test_rearms_after_drop_and_fires_on_next_approach():
    tracker = ContextFullHintTracker()
    assert observe(tracker, 95_000) is not None
    assert observe(tracker, 30_000) is None  # compression dropped usage: re-arm
    assert observe(tracker, 91_000) is not None


def test_rearms_on_post_compression_sentinel():
    tracker = ContextFullHintTracker()
    assert observe(tracker, 95_000) is not None
    assert observe(tracker, -1) is None  # awaiting real usage after compression
    assert observe(tracker, 95_000) is not None


def test_zero_usage_is_unknown_and_changes_nothing():
    tracker = ContextFullHintTracker()
    assert observe(tracker, 0) is None
    assert observe(tracker, 95_000) is not None
    assert observe(tracker, 0) is None  # no-usage turn must not re-arm
    assert observe(tracker, 95_000) is None


def test_window_fallback_when_threshold_unknown():
    tracker = ContextFullHintTracker()
    assert observe(tracker, 170_000, threshold=0) is None
    text = observe(tracker, 185_000, threshold=0)
    assert text is not None and "nearly full (92%)" in text
    assert observe(tracker, 190_000, threshold=0) is None


def test_sessions_are_independent():
    tracker = ContextFullHintTracker()
    assert observe(tracker, 95_000, key="a") is not None
    assert observe(tracker, 95_000, key="b") is not None
    assert observe(tracker, 95_000, key="a") is None


def test_config_gates():
    # Default on; progress_notices (default off) must NOT gate the ordered hint.
    assert context_full_hint_enabled({}) is True
    assert context_full_hint_enabled({"compression": {"progress_notices": False}}) is True
    assert context_full_hint_enabled({"compression": {"context_full_hint": False}}) is False
    assert context_full_hint_enabled({"compression": {"context_full_hint": "off"}}) is False
    # No compression coming -> no hint claiming one is.
    assert context_full_hint_enabled({"compression": {"enabled": False}}) is False
    assert context_full_hint_enabled(None) is True
    assert context_full_hint_enabled({"compression": "junk"}) is True


class _Adapter:
    def __init__(self, *, send_ok=True, delete_raises=False):
        self.sent = []
        self.deleted = []
        self.send_ok = send_ok
        self.delete_raises = delete_raises

    async def send(self, chat_id, text, metadata=None):
        self.sent.append((chat_id, text, metadata))
        return SimpleNamespace(
            success=self.send_ok, message_id="m1" if self.send_ok else None, error="nope")

    async def delete_message(self, chat_id, message_id):
        if self.delete_raises:
            raise RuntimeError("delete blew up")
        self.deleted.append((chat_id, message_id))
        return True


@pytest.mark.asyncio
async def test_send_schedules_delete_after_about_two_minutes_and_executes_it():
    adapter = _Adapter()
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    tasks = set()
    ok = await send_context_full_hint(adapter, "c1", "hint", task_sink=tasks, sleep=fake_sleep)
    assert ok is True
    assert adapter.sent == [("c1", "hint", None)]
    assert len(tasks) == 1
    await asyncio.gather(*tasks)
    assert sleeps == [HINT_DELETE_AFTER_SECONDS]
    assert HINT_DELETE_AFTER_SECONDS == 120.0
    assert adapter.deleted == [("c1", "m1")]


@pytest.mark.asyncio
async def test_delete_failure_is_harmless():
    adapter = _Adapter(delete_raises=True)

    async def fake_sleep(delay):
        return None

    tasks = set()
    assert await send_context_full_hint(adapter, "c1", "hint", task_sink=tasks, sleep=fake_sleep)
    await asyncio.gather(*tasks)  # must not raise


@pytest.mark.asyncio
async def test_send_failure_reports_false_and_schedules_no_delete():
    adapter = _Adapter(send_ok=False)
    tasks = set()
    assert await send_context_full_hint(adapter, "c1", "hint", task_sink=tasks) is False
    assert tasks == set()
    assert adapter.deleted == []


# ---------------------------------------------------------------------------
# Gateway wiring: schedule_context_full_hint registers one post-delivery send
# ---------------------------------------------------------------------------

def _wiring(monkeypatch, config=None):
    import gateway.run as gateway_run
    from gateway import session_finite

    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: config or {})
    monkeypatch.setattr(session_finite, "finite_turn_required", lambda: False)

    registered = []
    adapter = _Adapter()
    adapter.register_post_delivery_callback = (
        lambda key, cb, generation=None: registered.append((key, cb, generation)))
    gateway = SimpleNamespace(
        _delivery_adapter_for=lambda source: adapter,
        _event_thread_metadata=lambda event, source: {"thread": "t1"},
    )
    source = SimpleNamespace(platform="telegram", chat_id="c1", is_bot=False)
    event = SimpleNamespace(source=source)

    def schedule(used, *, src=source, failed=False):
        schedule_context_full_hint(
            gateway, event, src, "s1", 7,
            {"last_prompt_tokens": used, "compression_threshold_tokens": THRESHOLD,
             "context_length": WINDOW, "failed": failed},
            False,
        )

    return gateway, adapter, registered, schedule, source


@pytest.mark.asyncio
async def test_wiring_registers_once_then_rearms_after_drop(monkeypatch):
    gateway, adapter, registered, schedule, _source = _wiring(monkeypatch)
    schedule(50_000)
    assert registered == []
    schedule(95_000)
    assert len(registered) == 1
    assert registered[0][0] == "s1" and registered[0][2] == 7
    schedule(99_000)  # still full: no second hint
    assert len(registered) == 1

    await registered[0][1]()  # post-delivery: hint lands under the reply
    assert len(adapter.sent) == 1
    assert adapter.sent[0][0] == "c1"
    assert "compression will run soon" in adapter.sent[0][1]
    assert adapter.sent[0][2] == {"thread": "t1"}
    # Self-delete is scheduled (real 120s sleep): pending, not yet deleted.
    assert len(gateway._context_full_hint_tasks) == 1
    assert adapter.deleted == []
    for task in list(gateway._context_full_hint_tasks):
        task.cancel()

    schedule(20_000)  # compression dropped usage
    schedule(96_000)  # next approach fires again
    assert len(registered) == 2


def test_wiring_bot_peer_and_failed_turn_do_not_consume_the_hint(monkeypatch):
    _gateway, _adapter, registered, schedule, _source = _wiring(monkeypatch)
    bot = SimpleNamespace(platform="telegram", chat_id="c1", is_bot=True)
    schedule(95_000, src=bot)
    schedule(95_000, failed=True)
    assert registered == []
    schedule(95_000)  # a later eligible turn still gets the hint
    assert len(registered) == 1


def test_wiring_config_off_does_not_consume_the_hint(monkeypatch):
    _gateway, _adapter, registered, schedule, _source = _wiring(
        monkeypatch, config={"compression": {"context_full_hint": False}})
    schedule(95_000)
    assert registered == []
