"""Verify exact local project/viewport journey learning, not model promises."""

import pytest

from gateway.web_designer import rehearsal, regressions, store


def project(tmp_path):
    rec = store.create_run(home=tmp_path/"profile", thread_id="test-thread", user_id="tester", chat_id="chat")
    store.start_run(rec)
    return rec


def sample(rec, outcome, build, *, label="inspect print", target="gallery-entry"):
    steps = rehearsal.validate_journey([
        {"action": "scroll_to", "test_id": target}, {"action": "expect_visible", "test_id": target},
    ])
    views = []
    for width in rehearsal.WIDTHS:
        failing = width == rehearsal.WIDTHS[0] and outcome == "failed"
        views.append({"width": width, "status": "failed" if failing else "passed", "steps": [
            {**step, "index": i, "result": "failed" if failing and i==1 else "passed"}
            for i, step in enumerate(steps)
        ], "metrics": {"viewport": width, "content_width": width},
                      "findings": ["visibility failed"] if failing else []})
    return {"run_id": rec.run_id, "journey": label, "build_id": build*64, "status": outcome,
            "steps": steps, "viewports": views}


def save(rec, receipt):
    item = regressions.observation(rec, receipt)
    store.append_audit(rec, "designer_rehearsal", {"regression_observation": item})
    return item


def test_pass_alone_is_not_a_learned_regression(tmp_path):
    rec = project(tmp_path)
    assert save(rec, sample(rec,"passed","a"))
    assert not regressions.cases(rec)


def test_dedup_same_journey_recheck_only_on_changed_build_and_reopen(tmp_path):
    rec = project(tmp_path)
    case_id = save(rec, sample(rec,"failed","a"))["case_id"]
    assert save(rec, sample(rec,"failed","a",label="renamed"))["case_id"] == case_id
    save(rec, sample(rec,"passed","a"))
    save(rec, sample(rec,"passed","b",target="different"))
    known = regressions.cases(store.load_run(rec.home, rec.run_id))
    assert list(known) == [case_id]
    assert known[case_id]["status"] == "awaiting_changed_build_recheck"
    label, steps = regressions.replay(known,case_id)
    assert label == "inspect print" and steps[1] == {"action":"expect_visible","test_id":"gallery-entry"}
    save(rec, sample(rec,"passed","b",label=label,target=steps[1]["test_id"]))
    known = regressions.cases(rec)
    assert known[case_id]["status"] == "verified"
    assert known[case_id]["last_verified_build"] == "b"*64
    assert "steps" not in regressions.summary(known)[0]
    save(rec, sample(rec,"failed","c"))
    assert regressions.cases(rec)[case_id]["status"] == "awaiting_changed_build_recheck"


def test_other_project_cannot_replay_a_copied_record(tmp_path):
    a = project(tmp_path)
    b = project(tmp_path)
    proof = save(a, sample(a, "failed", "a"))
    store.append_audit(b, "designer_rehearsal", {"regression_observation": proof})
    with pytest.raises(ValueError, match="current run"):
        regressions.replay(regressions.cases(b), proof["case_id"])


@pytest.mark.parametrize("damage", [
    lambda r: r.update(status="unavailable"),
    lambda r: r["viewports"].pop(),
    lambda r: r["viewports"][0]["steps"].pop(),
    lambda r: r["viewports"][0]["metrics"].update(content_width=9999),
    lambda r: r["viewports"][0]["steps"][0].update(test_id="different"),
    lambda r: r["viewports"][1].update(width=375),
    lambda r: r["steps"][0].update(test_id="a + script"),
])
def test_invalid_observation_does_not_upgrade_a_fail(tmp_path, damage):
    rec = project(tmp_path)
    case_id = save(rec, sample(rec, "failed","a"))["case_id"]
    result = sample(rec, "passed","b")
    damage(result)
    assert save(rec, result) is None
    assert regressions.cases(rec)[case_id]["status"] == "awaiting_changed_build_recheck"


def test_registered_tool_replays_same_steps_and_keeps_human_gate(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from tools import web_designer_tool as api

    rec = project(tmp_path)
    rec.completed_stages = ["build"]
    store.save_run(rec)
    who = SimpleNamespace(gateway_session_key=rec.thread_id, user_id=rec.user_id, chat_id=rec.chat_id)
    monkeypatch.setattr(api, "_home", lambda: rec.home)
    first = sample(rec, "failed", "a")
    verified = sample(rec, "passed", "b")
    run = api._handler("web_designer_rehearse")

    def render_pending(owner, journey, steps, *, active):
        assert active() and owner.run_id == rec.run_id
        assert journey == first["journey"] and steps == first["steps"]
        return first

    def render_fixed(owner, journey, steps, *, active):
        assert active() and journey == first["journey"] and steps == first["steps"]
        return verified

    monkeypatch.setattr(rehearsal, "rehearse", render_pending)
    reply = json.loads(run({"run_id":rec.run_id, "journey":first["journey"], "steps":first["steps"]},
                           parent_agent=who))
    [recorded] = reply["recorded_regressions"]
    assert recorded["status"] == "awaiting_changed_build_recheck"
    args = {"run_id":rec.run_id, "replay_regression_id":recorded["case_id"]}
    assert "error" in json.loads(run({**args, "steps":first["steps"]}, parent_agent=who))
    assert "error" in json.loads(run(args, parent_agent=SimpleNamespace(
        gateway_session_key=rec.thread_id, user_id="other", chat_id=rec.chat_id)))
    monkeypatch.setattr(rehearsal, "rehearse", render_fixed)
    reply = json.loads(run(args, parent_agent=who))
    assert reply["recorded_regressions"][0]["status"] == "verified"
    latest = store.load_run(rec.home, rec.run_id)
    assert latest.revision == rec.revision and latest.checkpoint_decisions == []
