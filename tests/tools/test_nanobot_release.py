"""Hermes nanobot V2 regression tests. Network/model stand-in; production registry/scheduler paths."""
import json
import sys
import threading
import time
from types import ModuleType, SimpleNamespace

import pytest

from agent.delegation_context import is_delegated_child_context
from tools import nanobot_tool as nano, schemas
from tools.registry import registry


@pytest.fixture
def runtime(monkeypatch):
    cfg = {"max_per_turn": 100, "max_parallel": 2}
    monkeypatch.setattr(nano, "_load_config", lambda: cfg)
    for name, fn in (
        ("_load_config", dict), ("_get_max_concurrent_children", lambda: 4),
        ("_get_max_concurrent_per_model", lambda: 2),
        ("_resolve_child_runtime", lambda *args, **kwargs: {
            "model": "fixture", "provider": "openai", "api_mode": "chat_completions",
            "base_url": "http://127.0.0.1:9/v1", "api_key": "fixture-only",
        }),
    ):
        monkeypatch.setattr(nano.delegate_tool_config, name, fn)
    parent = SimpleNamespace(valid_tool_names={"read_file", "nanobot"}, _current_turn_id="turn",
                             _active_children_lock=threading.Lock(), _active_children=[],
                             _interrupt_requested=False)
    state = SimpleNamespace(children=[], active=0, peak=0, answer=lambda child, text: text,
                            lock=threading.Lock(), fail=False)
    defs = [{"function": {"name": n}} for n in ("read_file", "search_files", "web_search", "patch")]
    monkeypatch.setattr(schemas, "_last_resolved_tool_names", ["parent"])
    def available(*args):
        schemas._publish_names(defs)
        return defs
    monkeypatch.setattr(schemas, "_get_tool_definitions", available)

    class Child:
        def __init__(self, **kwargs):
            assert is_delegated_child_context()
            if state.fail:
                raise RuntimeError("constructor failed")
            self.tools = schemas.get_tool_definitions()
            self.valid_tool_names = {x["function"]["name"] for x in self.tools}
            self.session_id = "fixture"
            self.closed = threading.Event()
            self.stop = threading.Event()
            self.model = "fixture"
            self.kwargs = kwargs
            self.session_total_tokens = 4
            with state.lock:
                state.children.append(self)

        def run_conversation(self, text):
            assert is_delegated_child_context()
            with state.lock:
                state.active += 1
                state.peak = max(state.peak, state.active)
            try:
                return {"completed": True, "final_response": state.answer(self, text)}
            finally:
                with state.lock:
                    state.active -= 1

        def interrupt(self, *args, **kwargs):
            self.stop.set()
            return True

        def close(self):
            self.closed.set()

    fake = ModuleType("run_agent")
    fake.AIAgent = Child
    monkeypatch.setitem(sys.modules, "run_agent", fake)
    provider_load = ModuleType("hermes_cli.runtime_provider_backends")
    provider_load._is_external_process_provider = lambda provider: provider == "external-fixture"
    monkeypatch.setitem(sys.modules, "hermes_cli.runtime_provider_backends", provider_load)
    return parent, state, cfg


def dispatch(p, **args):
    return registry.dispatch("nanobot", args, parent_agent=p)


def test_child_builder_registry_and_parent_schema_isolation(runtime):
    p, state, _ = runtime
    assert dispatch(p, task="summarize", allow_web=False) == "summarize"
    child = state.children[0]
    assert child.valid_tool_names == {"read_file"}
    assert child.kwargs["enabled_toolsets"] == [nano.NANOBOT_TOOLSET_NO_WEB]
    assert child.closed.is_set() and child._persist_disabled
    assert schemas._last_resolved_tool_names == ["parent"]
    assert p.valid_tool_names == {"read_file", "nanobot"} and not p._active_children


def test_failed_build_refunds_reserved_start(runtime):
    p, state, cfg = runtime
    cfg["max_per_turn"] = 1
    state.fail = True
    assert "constructor failed" in dispatch(p, task="A")
    state.fail = False
    assert dispatch(p, task="B") == "B"
    assert "limit reached" in dispatch(p, task="C")


@pytest.mark.parametrize("total", [5, 10, 100])
def test_batch_preserves_order_and_owner_parallel_capacity(runtime, total):
    p, state, _cfg = runtime
    gate = threading.Barrier(2)
    def answer(child, text):
        if text in {"0","1"}:
            gate.wait(2)
        return text
    state.answer = answer
    out = json.loads(dispatch(p, task=list(map(str, range(total))), allow_web=False))
    assert out["route"] == "nanobot"
    assert state.peak == 2 and state.active == 0
    assert len({x["job"] for x in out["jobs"]}) == total
    assert [(x["status"], x["result"]) for x in out["jobs"]] == [
        ("completed", str(i)) for i in range(total)]
    assert all(c.closed.is_set() for c in state.children) and not p._active_children


def test_default_quota_blocks_large_batch_before_start(runtime):
    p, state, cfg = runtime
    cfg.pop("max_per_turn")
    assert "no jobs started" in dispatch(p, task=["tiny"]*6)
    assert not state.children


def test_cancel_outstanding_child_before_accepting_result(runtime):
    p, state, _ = runtime
    entered = threading.Event()
    def answer(c, t):
        entered.set()
        c.stop.wait(2)
        return "late"
    state.answer = answer
    output = []
    thread = threading.Thread(target=lambda: output.append(dispatch(p, task="slow", timeout_seconds=0)))
    thread.start()
    assert entered.wait(2)
    with p._active_children_lock:
        handles = list(p._active_children)
    assert len(handles) == 1
    handles[0].hard_interrupt()
    thread.join(3)
    assert output == ["Couldn't do that: parent stopped"]
    assert handles[0].finished.is_set() and state.children[0].closed.is_set()


def test_non_cooperative_timeout_retains_worker_until_actual_exit(runtime, monkeypatch):
    p, state, cfg = runtime
    cfg["max_parallel"] = 1
    monkeypatch.setattr(nano, "_TIMEOUT_GRACE_SECONDS", 0.01)
    release = threading.Event()
    state.answer = lambda c, t: (release.wait(5), "late success")[1]
    try:
        assert dispatch(p, task="slow", timeout_seconds=1) == "Couldn't do that: timed out after 1s; worker still stopping"
        assert len(p._active_children) == 1 and not state.children[0].closed.is_set()
        assert "not started" in dispatch(p, task="next")
    finally:
        release.set()
    assert state.children[0].closed.wait(2)
    deadline = time.monotonic() + 2
    while p._active_children and time.monotonic() < deadline:
        time.sleep(.01)
    assert not p._active_children


def test_grace_period_late_success_reported_as_timeout(runtime):
    p, state, _ = runtime
    state.answer = lambda c, t: (c.stop.wait(3), "late success")[1]
    assert dispatch(p, task="stalled", timeout_seconds=1) == "Couldn't do that: timed out after 1s"
    assert state.children[0].closed.is_set()


def test_in_memory_draft_bytes_not_applied(runtime):
    p, state, _ = runtime
    state.answer = lambda c,t: "  cat\n"
    out = json.loads(dispatch(p, task="fix spelling", draft_text="  cta\n"))
    assert out["status"] == "proposed" and out["applied"] is False
    assert out["replacement_text"] == "  cat\n"
    assert out["line_diff"][-2:] == ["-  cta", "+  cat"]
    assert not state.children[0].tools


def test_budget_override_is_local_and_larger_timeout_reaches_worker(runtime, monkeypatch):
    p, _state, _ = runtime
    seen = []
    orig = nano._run_nanobot_child
    def run(child,task,timeout,cfg,parent,turn):
        seen.append((timeout, cfg.get("max_tokens")))
        return orig(child,task,timeout,cfg,parent,turn)
    monkeypatch.setattr(nano, "_run_nanobot_child", run)
    assert dispatch(p, task="A", timeout_seconds=300, max_tokens=100) == "A"
    assert dispatch(p, task="B") == "B"
    assert seen == [(300,100),(120,None)]


def test_valid_text_that_looks_like_error_is_not_a_failed_job(runtime):
    p, _state, _ = runtime
    out = json.loads(dispatch(p, task=["Couldn't do that: quoting the source"]))
    assert out["jobs"][0]["status"] == "completed"

def test_superseded_parent_turn_cannot_start_old_queued_work(runtime):
    p, state, cfg = runtime
    assert nano._single("late", p, cfg, None, None, None, None, None, None,
                        expected_turn="superseded") == ("not_started", "Couldn't do that: parent stopped")
    assert not state.children


def test_false_green_child_receipt_does_not_win(runtime):
    _p, _state, _cfg = runtime
    result = {"completed": True, "interrupted": True, "final_response":"late"}
    assert nano._settle_nanobot_result(None, result, 10, 30, time.monotonic())[1] == "cancelled"
    result = {"completed": True, "error":"model reported failure","final_response":"late"}
    assert nano._settle_nanobot_result(None, result, 10, 30, time.monotonic())[1] == "failed"


def test_cold_and_warm_parallel_schema_scopes_leave_parent_untouched(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    defs = [{"function": {"name": x}} for x in ("read_file", "search_files")]
    monkeypatch.setattr(schemas, "_tool_defs_cache", {})
    monkeypatch.setattr(schemas, "_tool_defs_expiry", {})
    monkeypatch.setattr(schemas, "_last_resolved_tool_names", ["parent-only"])
    monkeypatch.setattr(schemas, "_tool_defs_cache_key", lambda *a: ("fixture",))
    def compute(*args, **kwargs):
        schemas._publish_names(defs)
        return defs
    monkeypatch.setattr(schemas, "_compute_tool_definitions", compute)
    gate = threading.Barrier(2)
    def resolve(name):
        with schemas.scoped_leaf_schema(frozenset({name})):
            gate.wait(2)
            for _ in range(3):
                got = schemas.get_tool_definitions(quiet_mode=True)
                assert [d["function"]["name"] for d in got] == [name]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(resolve, ("read_file", "search_files")))
    assert schemas._last_resolved_tool_names == ["parent-only"]
    assert schemas.get_tool_definitions(quiet_mode=True) == defs
    assert schemas._last_resolved_tool_names == ["read_file", "search_files"]


def test_five_concurrent_when_owner_model_and_worker_capacity_allow(runtime, monkeypatch):
    p, state, cfg = runtime
    cfg.update(max_per_turn=5, max_parallel=5)
    monkeypatch.setattr(nano.delegate_tool_config, "_get_max_concurrent_children", lambda: 5)
    monkeypatch.setattr(nano.delegate_tool_config, "_get_max_concurrent_per_model", lambda: 5)
    five = threading.Barrier(5)
    def answer(child, text):
        five.wait(3)
        return text
    state.answer = answer
    out = json.loads(dispatch(p, task=["a","b","c","d","e"], allow_web=False))
    assert [j["result"] for j in out["jobs"]] == list("abcde")
    assert state.peak == 5 and all(c.closed.is_set() for c in state.children)
    assert "limit reached" in dispatch(p, task="six")


def test_explicit_stop_forwards_real_child_hard_cancel():
    seen = []
    child = SimpleNamespace(hard_interrupt=lambda msg, *, tool_reason: seen.append((msg, tool_reason)))
    handle = nano._LeafHandle(child)
    handle.hard_interrupt("stop", tool_reason="owner stopped")
    assert seen == [("stop", "owner stopped")] and handle.cancelled.is_set()
    assert not handle.finished.is_set()


@pytest.fixture
def artifact_host(runtime, monkeypatch, tmp_path):
    import os
    import tempfile
    from types import ModuleType
    from hermes_scope import LOCAL_OWNER, LOCAL_TENANT, Scope, push_state

    monkeypatch.delenv("HERMES_IGNORE_USER_CONFIG", raising=False)
    p, state, _ = runtime
    base = tmp_path / "projects"
    base.mkdir()
    project = base / "approved"
    project.mkdir()
    other = base / "other"
    other.mkdir()
    source = project / "source.txt"
    source.write_text("untouched")
    home = tmp_path / "owner-profile"
    home.mkdir(mode=0o700)
    config = home / "config.yaml"
    config.write_text(json.dumps({"nanobot":{"draft_artifact_project":str(project)}}))
    config.chmod(0o600)
    storage = tmp_path / "host-temp"
    storage.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(storage))
    read_profile = ModuleType("hermes_cli.config")
    read_profile.get_config_path = lambda: config
    read_profile.read_config_doc = lambda path: json.loads(path.read_text())
    cwd = ModuleType("agent.runtime_cwd")
    cwd.scoped_session_cwd = lambda: ""
    terminal = ModuleType("terminal_backends.terminal_scope")
    terminal.terminal_env = lambda name, default: os.environ.get(name, default)
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setitem(sys.modules, "terminal_backends.terminal_scope", terminal)
    monkeypatch.setitem(sys.modules, "hermes_cli.config", read_profile)
    monkeypatch.setitem(sys.modules, "agent.runtime_cwd", cwd)
    p.platform, p.session_cwd = "cli", str(project)
    if not hasattr(os, "geteuid") or not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("native artifact writer requires POSIX")
    with push_state(scope=Scope(LOCAL_TENANT, str(home), LOCAL_OWNER)):
        yield SimpleNamespace(parent=p, state=state, project=project, other=other, source=source,
                              config=config, storage=storage, home=home)


def save(host, task="fix spelling", draft="cta"):
    return dispatch(host.parent, task=task, draft_text=draft, save_draft=True, allow_web=True)


def test_actual_sibling_draft_artifacts_are_private_distinct_and_do_not_apply(artifact_host):
    from hashlib import sha256
    from pathlib import Path
    from stat import S_IMODE
    host = artifact_host
    host.state.answer = lambda child, text: text.splitlines()[0] + ": café\n"
    results = [json.loads(save(host, name)) for name in ("first", "second")]
    paths = [Path(r["artifact"]["path"]) for r in results]
    assert paths[0].parent != paths[1].parent
    for result, path in zip(results, paths, strict=True):
        expected = result["replacement_text"].encode("utf-8")
        assert result["status"] == "proposed" and result["applied"] is False
        assert path.parent.parent == host.storage and path.name == "draft.txt"
        assert path.read_bytes() == expected and result["artifact"]["bytes"] == len(expected)
        assert result["artifact"]["sha256"] == sha256(expected).hexdigest()
        assert S_IMODE(path.stat().st_mode) == 0o600
        assert S_IMODE(path.parent.stat().st_mode) == 0o700
    assert not any(c.tools for c in host.state.children)
    assert list(host.project.iterdir()) == [host.source] and host.source.read_text() == "untouched"


def test_owner_opt_in_does_not_change_the_default_dry_run(artifact_host):
    h = artifact_host
    result = json.loads(dispatch(h.parent, task="rewrite", draft_text="cta"))
    assert "artifact" not in result and not list(h.storage.iterdir())


@pytest.mark.parametrize("mode", ["no_scope", "other_project", "remote_platform", "remote_terminal", "delegated", "unapproved", "symlink_profile"])
def test_draft_write_refuses_before_worker_start(artifact_host, mode, monkeypatch):
    from agent.delegation_context import delegated_child_context
    from hermes_scope import push_state
    h = artifact_host
    if mode == "no_scope":
        with push_state(scope=None):
            result = save(h)
    elif mode == "delegated":
        with delegated_child_context("delegated-fixture"):
            result = save(h)
    else:
        if mode == "other_project":
            h.parent.session_cwd = str(h.other)
        if mode == "remote_platform":
            h.parent.platform = "telegram"
        if mode == "remote_terminal":
            monkeypatch.setenv("TERMINAL_ENV", "ssh")
        if mode == "unapproved":
            h.config.write_text("{}")
        if mode == "symlink_profile":
            alternate = h.other / "alternate.yaml"
            h.config.rename(alternate)
            h.config.symlink_to(alternate)
        result = save(h)
    assert result.startswith("Couldn't do that: draft artifact refused:")
    assert not list(h.storage.iterdir()) and not h.state.children


def test_artifact_missing_or_batch_input_allocates_nothing(artifact_host):
    h = artifact_host
    assert "single draft_text" in dispatch(h.parent, task="one", save_draft=True)
    assert "single draft_text" in dispatch(h.parent, task=["one", "two"], draft_text="text", save_draft=True)
    assert not list(h.storage.iterdir()) and not h.state.children


def test_cancelled_draft_removes_its_private_workspace_before_return(artifact_host, monkeypatch):
    from tools import nanobot_draft_artifact as writer
    h = artifact_host
    h.state.answer = lambda child, text: "corrected"
    seen = []
    def stop(_fd):
        seen.append(list(h.storage.iterdir()))
        h.parent._interrupt_requested = True
    monkeypatch.setattr(writer.os, "fsync", stop)
    assert "parent stopped; no draft was published" in save(h)
    assert len(seen) == 1 and len(seen[0]) == 1
    assert not list(h.storage.iterdir()) and h.source.read_text() == "untouched"


def test_disk_failure_does_not_leave_artifact_or_receipt(artifact_host, monkeypatch):
    from tools import nanobot_draft_artifact as writer
    h = artifact_host
    def fail(_fd):
        raise OSError("fixture disk full")
    monkeypatch.setattr(writer.os, "fsync", fail)
    assert save(h) == "Couldn't do that: draft artifact publication failed"
    assert not list(h.storage.iterdir())


def test_revoking_owner_project_before_publication_prevents_file(artifact_host):
    h = artifact_host
    def revoke(child, text):
        h.config.write_text("{}")
        return "corrected"
    h.state.answer = revoke
    assert save(h).startswith("Couldn't do that: draft artifact refused")
    assert not list(h.storage.iterdir())


def test_oversized_draft_never_creates_workspace(artifact_host):
    h = artifact_host
    h.state.answer = lambda child, text: "🙂" * (nano.TASK_MAX_CHARS + 1)
    assert "artifact size limit" in save(h)
    assert not list(h.storage.iterdir())


@pytest.mark.parametrize("overlay", [
    {"api_mode": "codex_app_server"},
    {"base_url": "acp://fixture"},
    {"provider": "external-fixture"},
    {"requested_provider": "external-fixture"},
    {"acp_command": "inert-fixture-marker"},
    {"fallback_model": [{"provider": "external-fixture", "model": "fallback"}], "api_key": None},
])
def test_draft_rejects_unbound_or_host_process_before_provider_construction(artifact_host, monkeypatch, overlay):
    host = artifact_host
    route = {"model":"fixture", "provider":"openai", "api_mode":"chat_completions",
             "base_url":"http://127.0.0.1:9/v1", "api_key":"fixture-only"}
    route.update(overlay)
    monkeypatch.setattr(nano.delegate_tool_config, "_resolve_child_runtime", lambda *a, **kw: route)
    assert "explicit HTTP inference route without a host process" in save(host)
    assert not host.state.children and not list(host.storage.iterdir())
    assert dispatch(host.parent, task="ordinary read only") == "ordinary read only"


def test_draft_http_route_does_not_inherit_fallback_or_background_review(artifact_host, monkeypatch):
    host = artifact_host
    fallback = [{"provider":"external-fixture", "model":"fallback"}]
    route = {"model":"fixture", "provider":"openai", "api_mode":"chat_completions", "fallback_model":fallback,
             "base_url":"http://127.0.0.1:9/v1", "api_key":"fixture-only"}
    monkeypatch.setattr(nano.delegate_tool_config, "_resolve_child_runtime", lambda *a, **kw: route)
    assert json.loads(save(host))["artifact"]["bytes"] > 0
    draft_agent = host.state.children[-1]
    assert draft_agent.kwargs["fallback_model"] == []
    assert draft_agent.kwargs["skip_background_review"] is True
    assert not draft_agent.tools
    assert dispatch(host.parent, task="ordinary") == "ordinary"
    ordinary = host.state.children[-1]
    assert ordinary.kwargs["fallback_model"] is fallback
    assert "skip_background_review" not in ordinary.kwargs
