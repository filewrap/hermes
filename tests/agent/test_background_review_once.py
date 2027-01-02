"""run_background_review_once: synchronous fence run with caller caps.

The fork phase itself is covered by the existing background-review
tests; here the wrapper's contract is pinned: caller max_iterations and
review_memory reach the fork phase, the final assistant text and action
summary come back, errors surface instead of raising, and the wall-clock
cap interrupts a stuck fork.
"""
import threading
from types import SimpleNamespace

import agent.background_review as br


def _agent():
    return SimpleNamespace(memory_notifications="on")


def test_once_returns_final_text_and_passes_caps(monkeypatch):
    seen = {}

    def fake_fork(agent, snapshot, prompt, task_cfg, review_run, st,
                  review_memory=False, explicit=False,
                  write_origin="background_review", media=None,
                  max_iterations=br._REVIEW_MAX_ITERATIONS):
        seen.update(max_iterations=max_iterations,
                    review_memory=review_memory, explicit=explicit,
                    task_cfg=task_cfg)
        st.review_messages = [
            {"role": "assistant", "content": "Patterns: verify first."}]
        st.review_usage = {"input_tokens": 42}

    monkeypatch.setattr(br, "_run_review_fork", fake_fork)
    result = br.run_background_review_once(
        _agent(), [{"role": "user", "content": "material"}], "prompt",
        max_iterations=24, timeout_seconds=30,
        task_cfg={"max_input_tokens": 250_000}, review_memory=True)
    assert result["final_text"] == "Patterns: verify first."
    assert result["usage"] == {"input_tokens": 42}
    assert result["timed_out"] is False and result["error"] is None
    assert seen == {"max_iterations": 24, "review_memory": True,
                    "explicit": False,
                    "task_cfg": {"max_input_tokens": 250_000}}


def test_once_surfaces_error_instead_of_raising(monkeypatch):
    def fake_fork(*args, **kwargs):
        raise RuntimeError("provider down")

    monkeypatch.setattr(br, "_run_review_fork", fake_fork)
    result = br.run_background_review_once(
        _agent(), [], "prompt", timeout_seconds=30, task_cfg={})
    assert result["error"] == "RuntimeError: provider down"
    assert result["final_text"] == ""


def test_once_wall_clock_cap_interrupts_stuck_fork(monkeypatch):
    release = threading.Event()
    interrupted = []

    def fake_fork(agent, snapshot, prompt, task_cfg, review_run, st, **kwargs):
        st.review_agent = SimpleNamespace()
        release.wait(timeout=30)
        st.review_messages = [{"role": "assistant", "content": "partial"}]

    def fake_interrupt(review_agent, **kwargs):
        interrupted.append(review_agent)
        release.set()

    monkeypatch.setattr(br, "_run_review_fork", fake_fork)
    monkeypatch.setattr(br, "_interrupt_background_review", fake_interrupt)
    result = br.run_background_review_once(
        _agent(), [], "prompt", timeout_seconds=0.2, task_cfg={})
    assert result["timed_out"] is True
    assert len(interrupted) == 1
    assert result["final_text"] == "partial"
