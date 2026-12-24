"""Real registry entries operate only on the admitted conversation's own run."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.web_designer import store
from gateway.web_designer.judgers.checkers import diff_screenshots
from gateway.web_designer.judgers.common import load_project
from tools import web_designer_tool as api
from tools.registry import registry


@pytest.fixture
def run(tmp_path, monkeypatch):
    record = store.create_run(home=tmp_path, thread_id="thread", user_id="owner", chat_id="chat")
    store.start_run(record)
    monkeypatch.setattr(api, "_home", lambda: str(tmp_path))
    (Path(record.project_dir) / "index.html").write_text("<!doctype html><h1>Notebook</h1>")
    return record


def _registered(name, run, **kw):
    params = {"run_id": run.run_id}
    if name == "judge":
        params["judger"] = "responsive"
    return json.loads(registry.get_entry(f"web_designer_{name}").handler(params, **kw))


def _bound(**overrides):
    return SimpleNamespace(**({"gateway_session_key": "thread", "user_id": "owner",
                               "chat_id": "chat"} | overrides))


def test_owner_registered_status_judge_and_stop(run):
    caller = _bound()
    assert _registered("status", run, parent_agent=caller)["status"] == "running"
    result = _registered("judge", run, parent_agent=caller)
    assert result["judger"] == "responsive"
    assert result["measured"]["screenshot_evidence"] == "unavailable"
    assert _registered("stop", run, parent_agent=caller)["status"] == "stopped"
    assert store.load_run(run.home, run.run_id).status == "stopped"


@pytest.mark.parametrize("context", [
    {}, {"parent_agent": None}, {"parent_agent": _bound(user_id="guest")},
    {"parent_agent": _bound(gateway_session_key="other-thread")},
    {"parent_agent": _bound(chat_id="other-chat")}, {"parent_agent": _bound(user_id="")},
])
def test_registered_tools_require_exact_bound_caller(run, context):
    errors = [_registered(name, run, **context)["error"] for name in ("status", "judge", "stop")]
    assert len(set(errors)) == 1
    assert store.load_run(run.home, run.run_id).status == "running"


def test_legacy_internal_helpers_remain_available_from_local_python(run):
    assert json.loads(api.web_designer_status(run.run_id))["status"] == "running"
    assert json.loads(api.web_designer_judge(run.run_id, "responsive"))["judger"] == "responsive"
    assert json.loads(api.web_designer_stop(run.run_id))["status"] == "stopped"


def test_stop_cannot_share_an_earlier_identity_snapshot(run):
    snapshot = store.load_run(run.home, run.run_id)
    snapshot.thread_id = "other-thread"
    with pytest.raises(ValueError, match="identity changed"):
        store.stop_latest(snapshot, by="owner")
    assert store.load_run(run.home, run.run_id).status == "running"


def test_legacy_evidence_and_run_root_tokens_remain_available(run):
    project = Path(run.project_dir)
    baseline = project.parent / "baseline"
    baseline.mkdir()
    (project.parent / "tokens.json").write_text('{"palette": {"foreground": "#141414"}}')
    shot = project / "375.png"
    shot.touch()
    run.tokens_path = "tokens.json"
    run.stage_data["preview"] = {"screenshots": [str(shot)], "baselines": str(baseline)}
    inputs = api._judge_inputs(run)
    assert inputs["screenshots"] == [str(shot)]
    assert inputs["baselines"] == str(baseline)
    assert inputs["tokens"]["palette"]["foreground"] == "#141414"


@pytest.mark.parametrize("shape", ["list", "map"])
def test_unavailable_evidence_is_not_read_or_fetched(run, tmp_path, shape):
    project = Path(run.project_dir)
    unrelated = tmp_path / "separate-project"
    unrelated.mkdir()
    (unrelated / "tokens.json").write_text('{"palette": {"foreground": "#141414"}}')
    run.tokens_path = str(unrelated / "tokens.json")
    shots = [str(project / "1440.png"), str(project / "768.png"), "https://example.invalid/375.png"]
    if shape == "map":
        shots = dict(zip(("1440", "768", "375"), shots))
    run.stage_data["preview"] = {"screenshots": shots, "baselines": str(unrelated)}
    store.save_run(run)
    inputs = api._judge_inputs(run)
    assert inputs["screenshots"] is inputs["baselines"] is inputs["tokens"] is None
    result = _registered("judge", run, parent_agent=_bound())
    assert result["measured"]["screenshot_evidence"] == "unavailable"


def test_baseline_image_discovery_only_uses_local_regular_files(run, tmp_path):
    pil = pytest.importorskip("PIL.Image")
    project = Path(run.project_dir)
    baseline = project.parent / "baseline"
    baseline.mkdir()
    other_image = tmp_path / "unrelated.png"
    pil.new("RGB", (4, 4), "white").save(other_image)
    (baseline / "1440.png").symlink_to(other_image)
    pil.new("RGB", (4, 4), "white").save(project / "1440.png")
    assert diff_screenshots(baseline, project, (1440,))["available"] is False
    (baseline / "1440.png").unlink()
    pil.new("RGB", (4, 4), "black").save(baseline / "1440.png")
    result = diff_screenshots(baseline, project, (1440,))
    assert result["available"] and result["measured"]["visual_diff"]["1440"]["mismatch_pct"] == 100


def test_source_scan_uses_owned_files_not_project_shortcuts(run, tmp_path):
    project = Path(run.project_dir)
    other = tmp_path / "notes.css"
    other.write_text(".other{color:teal}")
    (project / "linked.css").symlink_to(other)
    parsed = load_project(project)
    assert set(parsed.files) == {"index.html"}


def test_performance_config_detection_uses_owned_project_files(run):
    from gateway.web_designer.judgers.performance import judge

    project = Path(run.project_dir)
    local_budget = project / "budget.json"
    notes = project.parent / "notes.json"
    notes.write_text('{"performanceBudget": {"js": 120}}')
    local_budget.symlink_to(notes)
    assert any("no budget config file" in f.actual for f in judge(project).findings)
    local_budget.unlink()
    local_budget.write_text(notes.read_text())
    assert not any("no budget config file" in f.actual for f in judge(project).findings)


def test_registered_uses_live_runtime_actor_not_cached_route_user(run, monkeypatch):
    from gateway.session_context import clear_session_vars, set_session_vars

    cached = SimpleNamespace(_gateway_session_key="thread", _chat_id="chat", _user_id="owner")
    monkeypatch.setenv("HERMES_SESSION_ACTOR_ID", "owner")
    # An ambient variable or cached AIAgent alone cannot authorize a real tool.
    assert "error" in _registered("status", run, parent_agent=cached)
    for actor, expect_ok in (("owner", True), ("different-user", False), ("", False)):
        tokens = set_session_vars(platform="telegram", session_key="thread", chat_id="chat",
                                  user_id="owner", actor_id=actor)
        try:
            assert ("status" in _registered("status", run, parent_agent=cached)) is expect_ok
            assert ("judger" in _registered("judge", run, parent_agent=cached)) is expect_ok
            if not expect_ok:
                assert "error" in _registered("stop", run, parent_agent=cached)
        finally:
            clear_session_vars(tokens)
    tokens = set_session_vars(platform="telegram", session_key="thread", chat_id="chat",
                              user_id="owner", actor_id="owner")
    try:
        assert _registered("stop", run, parent_agent=cached)["status"] == "stopped"
    finally:
        clear_session_vars(tokens)


def test_start_denies_unbound_or_cross_user_resume_details(run):
    def initiate(agent):
        return json.loads(api.web_designer_start("Design a website for my pottery studio", parent_agent=agent))
    unbound = initiate(_bound(user_id=""))
    assert unbound["status"] == "declined" and unbound["reason"] == "not_admitted"
    other = initiate(_bound(user_id="guest"))
    assert other["status"] == "declined" and run.run_id not in str(other)
    own = initiate(_bound())
    assert own["reason"] == "active_run" and run.run_id in own["redirect"]
