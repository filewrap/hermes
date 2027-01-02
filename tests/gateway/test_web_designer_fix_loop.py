"""Fix-loop behaviour contracts (audit 6.24): blockers before defects,
verified progress can continue past the old retry count. Regressions,
missing evidence, cancellation and no progress stop rather than loop.
"""
from gateway.web_designer import fix_loop, store
import pytest
from gateway.web_designer.types import Finding, Verdict


def _finding(rule, severity, location="home"):
    return Finding(rule_id=rule, judger="visual", severity=severity,
                   location=location, expected="pass", actual="fail",
                   evidence="shot.png")


def _verdict(findings):
    return Verdict(judger="visual", passed=not findings, findings=findings,
                   measured={"checked_rules":["R001", "R005", "R006", "R007", "R009", "R010", "R099"]})


def _running_record(tmp_path):
    record = store.create_run(home=str(tmp_path / "home"), thread_id="t1",
                              user_id="u1", chat_id="c1")
    store.start_run(record)
    return record


def test_a_blocker_fixed_in_one_cycle_is_not_escalated(tmp_path):
    record = _running_record(tmp_path)
    calls = []

    def fix(rec, finding):
        calls.append(finding["rule_id"])
        return {"changed": True}

    result = fix_loop.run_fix_loop(
        record, [_verdict([_finding("R001", "blocker")])], fix,
        rejudge_fn=lambda rec, f: [_verdict([])])
    assert result["escalated"] == []
    assert result["fixed"][0]["rule_id"] == "R001"
    assert calls == ["R001"]


def test_blockers_run_before_defects(tmp_path):
    record = _running_record(tmp_path)
    seen = []
    findings = [_finding("R009", "defect"), _finding("R001", "blocker")]

    def fix(rec, finding):
        seen.append(finding["rule_id"])
        return True

    fix_loop.run_fix_loop(record, [_verdict(findings)], fix,
                          rejudge_fn=lambda rec, f: [_verdict(
                              findings[:1] if f["rule_id"] == "R001" else [])])
    assert seen == ["R001", "R009"]


def test_verified_progress_can_continue_past_the_old_three_attempt_cap(tmp_path):
    record = _running_record(tmp_path)
    blocker = _finding("R001", "blocker")
    defects = [_finding(f"R{i:03}", "defect") for i in range(5, 8)]
    remaining = [*defects, blocker]

    def rejudge(rec, finding):
        remaining.pop(0)
        return [_verdict(remaining[:])]

    result = fix_loop.run_fix_loop(record, [_verdict(remaining[:])],
                                  lambda rec, f: True, rejudge_fn=rejudge)
    assert record.fix_attempts["R001@home"] == 4
    assert {item["rule_id"] for item in result["fixed"]} == {"R001", "R005", "R006", "R007"}
    assert not result["escalated"]

def test_a_fix_that_adds_a_blocker_rolls_back_first(tmp_path):
    record = _running_record(tmp_path)
    store.complete_stage(record, "build", data={"files": ["index.html"]})
    record.stage = "preview"
    store.save_run(record)

    def fix(rec, finding):
        return True

    def rejudge(rec, finding):
        return [_verdict([_finding("R001", "blocker"),
                          _finding("R099", "blocker", location="nav")])]

    result = fix_loop.run_fix_loop(
        record, [_verdict([_finding("R001", "blocker")])], fix,
        rejudge_fn=rejudge)
    audit = store.read_audit(record)
    assert any(e.get("event") == "fix_rollback" for e in audit)
    assert result["escalated"][0]["rule_id"] == "R001"


def test_no_change_halts_without_spending_a_fixed_retry_quota(tmp_path):
    record = _running_record(tmp_path)
    calls = {"n": 0}

    def fix(rec, finding):
        calls["n"] += 1
        return False

    stuck = _finding("R001", "blocker")
    result = fix_loop.run_fix_loop(
        record, [_verdict([stuck])], fix,
        rejudge_fn=lambda rec, f: [_verdict([_finding("R001", "blocker")])])
    assert result.get("halted") == "no_progress"
    assert calls["n"] == 1
    assert result["escalated"][0]["rule_id"] == "R001"


@pytest.mark.parametrize("rejudge", [
    lambda *_: [],
    lambda *_: [Verdict("visual", False, unjudged=True)],
    lambda *_: [Verdict("visual", False)],
    lambda *_: [Verdict("visual", False, unchecked=["R001"])],
    lambda *_: [Verdict("content", True)],
    lambda *_: [Verdict("visual", True)],  # A bare pass does not prove a rule was checked.
    lambda *_: [Verdict("visual", True, measured={"checked_rules": ["R009"]})],
])
def test_unavailable_recheck_never_passes(tmp_path, rejudge):
    r = _running_record(tmp_path)
    results = fix_loop.run_fix_loop(r, [_verdict([_finding("R001", "blocker")])],
                                   lambda *_: True, rejudge_fn=rejudge)
    assert results["halted"] == "insufficient_rejudge_evidence"
    assert not results["fixed"] and r.fix_attempts["R001@home"] == 1


def test_rejudge_exception_stops_and_preserves_the_issue(tmp_path):
    r = _running_record(tmp_path)

    def rejudge(*_):
        raise OSError("fixture rejudge failure")

    results = fix_loop.run_fix_loop(r, [_verdict([_finding("R001", "blocker")])],
                                   lambda *_: True, rejudge_fn=rejudge)
    assert results["halted"] == "rejudge_failed"
    assert not results["fixed"] and r.fix_attempts["R001@home"] == 1


def test_stop_prevents_starting_the_next_callback(tmp_path):
    r = _running_record(tmp_path)

    def stop(*_):
        stored = store.load_run(r.home, r.run_id)
        store.transition(stored, "stopped")
        return True

    def should_not_run(*_):
        pytest.fail("rejudge called after stop")

    results = fix_loop.run_fix_loop(r, [_verdict([_finding("R001", "blocker")])],
                                   stop, rejudge_fn=should_not_run)
    assert results["halted"] == "cancelled"
    assert store.load_run(r.home, r.run_id).status == "stopped"


@pytest.mark.parametrize("mutation,reason", [
    ("none", "unchanged_build_evidence"), ("during", "build_changed_during_rejudge"),
    ("before", None),
])
def test_public_build_digests_prove_changed_and_stable_bytes(tmp_path, mutation, reason):
    from pathlib import Path

    rec = _running_record(tmp_path)
    path = Path(rec.project_dir) / "index.html"
    path.write_text("<p>broken</p>")
    rec.stage_data["build"] = {"preview_assets": ["index.html"]}
    store.save_run(rec)

    def fix(*_):
        if mutation != "none":
            path.write_text("<p>fixed</p>")
        return True

    def rejudge(*_):
        if mutation == "none":
            pytest.fail("identical build was rejudged")
        if mutation == "during":
            path.write_text("<p>unstable</p>")
        return _verdict([])

    res = fix_loop.run_fix_loop(rec, [_verdict([_finding("R001", "defect")])], fix,
                                rejudge_fn=rejudge)
    assert res.get("halted") == reason
    assert bool(res["fixed"]) == (reason is None)
