"""Checkpoint-gate behaviour contracts (audit 5.35/6.25): gates pause
durably, decisions resume/revise/reject exactly as recorded, unknown
gates/decisions fail, and only legacy unbound cards retain their former deny-on-timeout.
"""
from datetime import UTC, datetime, timedelta

import pytest

from gateway.web_designer import checkpoints, machine, store


def _running_record(tmp_path):
    record = store.create_run(home=str(tmp_path / "home"), thread_id="t1",
                              user_id="u1", chat_id="c1")
    store.start_run(record)
    store.complete_stage(record, "load_gate", data={"decision": "load"})
    record.stage = "intake"
    store.save_run(record)
    return record


def _advance(record, stage, data):
    machine.advance(record, stage, data=data)
    if record.status == "awaiting_checkpoint":
        _decide(record, stage, "approve")


def _decide(record, gate, decision, **kwargs):
    bound = record.stage_data.get("pending_checkpoint") or {}
    return checkpoints.record_decision(record, gate, decision,
        checkpoint_id=bound.get("checkpoint_id"), **kwargs)


def test_a_gate_pauses_durably_and_approve_resumes(tmp_path):
    record = _running_record(tmp_path)
    _advance(record, "intake",
             {"purpose": "p", "audience": "a", "primary_action": "go"})
    checkpoints.request_checkpoint(record, "brief", payload={"brief": "v1"})
    assert record.status == "awaiting_checkpoint"
    assert record.stage_data["pending_checkpoint"]["gate"] == "brief"
    reloaded = store.load_run(str(tmp_path / "home"), record.run_id)
    assert reloaded.status == "awaiting_checkpoint"
    _decide(record, "brief", "approve")
    assert record.status == "running"
    assert record.checkpoint_decisions[0]["decision"] == "approve"


def test_unknown_gates_and_decisions_fail(tmp_path):
    record = _running_record(tmp_path)
    with pytest.raises(ValueError):
        checkpoints.request_checkpoint(record, "delivery")
    with pytest.raises(ValueError):
        _decide(record, "brief", "approve")
    checkpoints.request_checkpoint(record, "brief")
    with pytest.raises(ValueError):
        _decide(record, "brief", "maybe")


def test_approve_with_changes_needs_changes_and_reopens_the_stage(tmp_path):
    record = _running_record(tmp_path)
    _advance(record, "intake",
             {"purpose": "p", "audience": "a", "primary_action": "go"})
    _advance(record, "brief",
             {"problem": "p", "audience": "a", "primary_action": "go",
              "success_measure": "m", "tone": "calm", "non_goals": [],
              "intent": "i"})
    _advance(record, "scope_freeze",
             {"pages": ["home"], "features": [], "out_of_scope": [],
              "delivery_form": "static site"})
    _advance(record, "research",
             {"note": "n", "sources": ["https://example.com"]})
    _advance(record, "ia",
             {"sitemap": ["home"], "navigation": ["home"], "flows": ["f"]})
    checkpoints.request_checkpoint(record, "wireframe")
    with pytest.raises(ValueError):
        _decide(record, "wireframe",
                                    "approve_with_changes")
    _decide(
        record, "wireframe", "approve_with_changes",
        changes=["add a pricing section"], return_stage="wireframe")
    assert record.status == "running"
    assert record.stage == "wireframe"
    assert "wireframe" not in record.completed_stages
    machine.advance(record, "wireframe",
                    data={"pages": [{"name": "home", "sections": ["hero"]}]})
    assert record.status == "awaiting_checkpoint"
    _decide(record, "wireframe", "approve")
    assert record.stage == "copy"


def test_reject_returns_to_the_gate_stage_with_the_reason(tmp_path):
    record = _running_record(tmp_path)
    _advance(record, "intake",
             {"purpose": "p", "audience": "a", "primary_action": "go"})
    checkpoints.request_checkpoint(record, "brief")
    _decide(record, "brief", "reject",
                                changes="wrong audience", return_stage="brief")
    assert record.status == "running"
    assert record.stage == "brief"
    decision = record.checkpoint_decisions[0]
    assert decision["decision"] == "reject"
    assert decision["reason"] == "wrong audience"


def test_a_timeout_is_a_durable_deny_not_an_approval(tmp_path):
    record = _running_record(tmp_path)
    record.stage_data["pending_checkpoint"] = {
        "gate": "brief", "stage": "brief", "payload": {},
        "requested_at": (datetime.now(UTC) - timedelta(minutes=31)).isoformat(),
    }
    store.transition(record, "awaiting_checkpoint")
    assert checkpoints.check_timeout(record, "brief") is True
    assert record.status == "paused"
    assert record.checkpoint_decisions[0]["decision"] == "timeout_deny"
    # Never re-asked: nothing pending any more.
    assert checkpoints.check_timeout(record, "brief") is False
    reloaded = store.load_run(str(tmp_path / "home"), record.run_id)
    assert reloaded.status == "paused"

def test_versioned_wait_survives_time_and_restart(tmp_path):
    record = _running_record(tmp_path)
    checkpoints.request_checkpoint(record, "brief", payload={"intent": "redesign"})
    pending = dict(record.stage_data["pending_checkpoint"])
    future = (datetime.now(UTC) + timedelta(days=365)).isoformat()
    assert not checkpoints.check_timeout(record, "brief", now=future)
    assert store.reset_on_boot(record.home) == []
    reopened = store.load_run(record.home, record.run_id)
    assert reopened.stage_data["pending_checkpoint"] == pending
    assert reopened.status == "awaiting_checkpoint" and not reopened.checkpoint_decisions


def test_request_replacement_cannot_consume_previous_decision(tmp_path):
    record = _running_record(tmp_path)
    checkpoints.request_checkpoint(record, "preview", payload={"description":"first"})
    old = record.stage_data["pending_checkpoint"]["checkpoint_id"]
    _decide(record, "preview", "reject")
    checkpoints.request_checkpoint(record, "preview", payload={"description":"second"})
    current = record.stage_data["pending_checkpoint"]["checkpoint_id"]
    assert old != current
    for token in (None, old):
        with pytest.raises(ValueError, match="identify"):
            checkpoints.record_decision(record, "preview", "approve", checkpoint_id=token)
    _decide(record, "preview", "approve")
    assert [d["checkpoint_id"] for d in record.checkpoint_decisions] == [old, current]


@pytest.mark.parametrize("gate", ["brief", "wireframe", "direction", "preview"])
def test_cancel_beats_inflight_gate_response(tmp_path, gate):
    record = _running_record(tmp_path)
    checkpoints.request_checkpoint(record, gate)
    waiting = store.load_run(record.home, record.run_id)
    machine.stop_run(record, by="owner")
    with pytest.raises(store.StaleRun):
        _decide(waiting, gate, "approve")
    saved = store.load_run(record.home, record.run_id)
    assert saved.status == "stopped" and not saved.checkpoint_decisions
    assert "pending_checkpoint" not in saved.stage_data


def test_concurrent_progress_and_cancel_always_end_stopped(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    record = _running_record(tmp_path)
    progress = store.load_run(record.home, record.run_id)
    ready = Barrier(2)
    def update():
        ready.wait()
        progress.stage_data["progress"] = {"percent": 40}
        try:
            store.save_run(progress)
        except store.StaleRun:
            pass
    with ThreadPoolExecutor() as ex:
        worker = ex.submit(update)
        ready.wait()
        machine.stop_run(record, by="owner")
        worker.result()
    saved = store.load_run(record.home, record.run_id)
    assert saved.status == "stopped"
    with pytest.raises(store.StaleRun):
        store.save_run(progress)
    machine.stop_run(record, by="owner")
    assert store.load_run(record.home, record.run_id).revision == saved.revision


def test_remains_unchanged_until_current_decision(tmp_path):
    record = _running_record(tmp_path)
    checkpoints.request_checkpoint(record, "brief", payload={"brief": "first"})
    other = store.load_run(record.home, record.run_id)
    other.stage_data["pending_checkpoint"]["payload"]["brief"] = "changed"
    with pytest.raises(store.StaleRun):
        store.save_run(other)
    assert store.load_run(record.home, record.run_id).stage_data["pending_checkpoint"]["payload"]["brief"] == "first"
