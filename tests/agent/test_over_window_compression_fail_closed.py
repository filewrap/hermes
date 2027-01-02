"""Fork-only remainder of the over-window fail-closed suite.

Upstream replaced this file with
``tests/agent/compaction/test_compaction_d6d_properties/test_routing_config_preflight.py``
(property 5: no-progress preflight fails closed only over the window; the
over-window pre-commit wait is bounded by one idle budget). What upstream does
not cover is the fork's lock-skip arm (live case 2026-11-22): a pass that
no-ops because another path holds the compression lock fails closed only when
the request exceeds the window, and maps to a soft ``compression_deferred``
result, never ``compression_exhausted``. Only those tests are kept here.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.turn_context import PreflightCompressionTimedOut
from agent.compaction.turn.preflight_flow import CompactionOutcome, _run_preflight_passes


def _agent(*, context_length):
    compressor = SimpleNamespace(
        protect_first_n=3, protect_last_n=3, threshold_tokens=65_536, context_length=context_length,
        summary_target_ratio=0.5, should_compress=lambda tokens: tokens >= 65_536,
    )
    agent = SimpleNamespace(
        context_compressor=compressor, session_id="s1", model="m", max_compression_attempts=3,
        _emit_status=MagicMock(), _compression_blocked_transient=None, _compression_skipped_due_to_lock=None,
        _interrupt_requested=False, _last_compression_timed_out=None,
    )
    agent._compress_context = lambda msgs, system, **kw: (msgs, system)  # a pass that reclaims nothing
    return agent


def _preflight(agent, request_tokens):
    out = CompactionOutcome(
        messages=[{"role": "user", "content": "hi"}], active_system_prompt="sys",
        conversation_history=None, current_turn_user_idx=0,
    )
    with patch("agent.turn_context._preflight_request_tokens", return_value=request_tokens), patch(
        "agent.context_engine.automatic_compaction_status_message", return_value=""
    ):
        _run_preflight_passes(agent, out, agent.context_compressor, request_tokens, "sys", "t")
    return out


def _lock_skipping_agent(*, context_length):
    """A compressor double whose pass no-ops because another path holds
    the session's compression lock (the #69870 signal)."""
    agent = _agent(context_length=context_length)

    def _compress(msgs, system, **kw):
        agent._compression_skipped_due_to_lock = "pid=4242:tid=1:agent=deadbeef:nonce=abcd1234"
        return msgs, system

    agent._compress_context = _compress
    return agent


def test_lock_skip_preflight_fails_closed_only_when_the_request_exceeds_the_window():
    """Live case (2026-11-22): hygiene abandoned the inline wait, then
    preflight and pre-API both lost the lock to the detached hygiene
    worker and the turn sent a ~344k-token request over a 272k window.
    A lock-skip on an over-window request now ends the turn instead."""
    from agent.turn_context import PreflightCompressionLockDeferred

    with pytest.raises(PreflightCompressionLockDeferred, match="already running"):
        _preflight(_lock_skipping_agent(context_length=131_072), 356_113)

    # Over threshold but inside the window: the defer stands, no raise —
    # the request is sent as-is, exactly as a lock-skip always behaved.
    outcome = _preflight(_lock_skipping_agent(context_length=1_000_000), 356_113)
    assert outcome.blocked is False
    assert outcome.messages == [{"role": "user", "content": "hi"}]
    # Window unresolvable (0): never guess — the previous behaviour stands.
    assert _preflight(_lock_skipping_agent(context_length=0), 356_113).blocked is False


def test_lock_deferred_preflight_maps_to_soft_deferred_result():
    """The lock-deferred preflight must end as ``compression_deferred``,
    never ``compression_exhausted`` — the gateway rotates the session on
    exhaustion, and a lock-skip is the opposite case: another path is
    shrinking the same session concurrently (#69870 / #49874)."""
    from agent.conversation_loop import _preflight_timeout_result
    from agent.turn_context import PreflightCompressionLockDeferred

    agent = SimpleNamespace(_compression_skipped_due_to_lock="pid=4242:holder", session_id="s1")
    deferred = _preflight_timeout_result(
        agent, PreflightCompressionLockDeferred("already running"),
        [{"role": "user", "content": "hi"}],
    )
    assert deferred.get("compression_deferred") is True
    assert not deferred.get("compression_exhausted")
    assert deferred.get("failed") is False
    assert deferred.get("completed") is False
    assert "already running" in deferred.get("final_response", "")

    # The plain timeout keeps its exhaustion shape.
    timed_out = _preflight_timeout_result(
        agent, PreflightCompressionTimedOut("timed out"),
        [{"role": "user", "content": "hi"}],
    )
    assert timed_out.get("compression_exhausted") is True
    assert not timed_out.get("compression_deferred")
