"""Tests for the critique plugin (plugins/critique/), Step 1.

Behaviour contracts: read-only allowlists, risk-based level selection with
no builder downgrade, mandatory ledger lifecycle, ignore authority,
fingerprint dedupe, malformed critic output blocking PASS, severity verdict.
"""

import json
import sqlite3
import time

import pytest

from plugins.critique import dispatcher, ledger as ledger_mod
from plugins.critique.dispatcher import (
    SLICE_ALLOWLISTS, WRITE_CAPABLE_TOOLS, WRITE_CAPABLE_TOOLSETS,
    build_manifest, parse_critic_output, run_audit, select_level, verdict_for,
)
from plugins.critique.ledger import FindingsLedger, LedgerError, fingerprint, redact_evidence


def _finding(**over):
    base = {
        "category": "correctness", "severity": "major", "anchor": "delete_record",
        "evidence": "delete removes the first row, not the named row",
        "standard": "code.live_path", "reference": "live delete path",
        "why": "user data loss", "fix": "repair the selector",
        "proof": "recheck delete by id removes only that row", "found_by": "sanity",
    }
    return {**base, **over}


@pytest.fixture
def ledger():
    led = FindingsLedger(conn=sqlite3.connect(":memory:", check_same_thread=False))
    yield led
    led.close()


class FakeSpawner:
    """Returns queued critic JSON; records the toolsets it was handed."""

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = []

    def spawn(self, goal, context, toolsets):
        self.calls.append({"goal": goal, "context": context, "toolsets": toolsets})
        out = self.outputs.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


def _critic_json(findings, checked=("slice",), not_checked=()):
    return json.dumps({"findings": findings, "checked": list(checked),
                       "not_checked": list(not_checked)})


def _manifest():
    return build_manifest(content=b"artifact v1", provenance={"purpose": "user"})


# -- read-only allowlist ----------------------------------------------------

def test_every_slice_allowlist_is_read_only():
    for slice_name, entry in SLICE_ALLOWLISTS.items():
        assert not (WRITE_CAPABLE_TOOLS & set(entry["tools"])), slice_name
        assert not (WRITE_CAPABLE_TOOLSETS & set(entry["toolsets"])), slice_name
        assert dispatcher.validate_allowlist(slice_name) is entry


# -- level selection --------------------------------------------------------

@pytest.mark.parametrize("signal", ["auth", "payment", "deletion", "migration",
                                    "deploy", "public_surface"])
def test_risk_signals_force_level_3(signal):
    assert select_level([signal])["level"] >= 3


def test_builder_cannot_downgrade_below_risk_floor():
    sel = select_level(["auth"], requested_level=1, requested_by="builder")
    assert sel["level"] == 3
    assert "downgrade" in sel["reason"]


def test_user_force_wins_and_reason_recorded():
    sel = select_level(["auth"], requested_level=2, requested_by="user")
    assert sel["level"] == 2
    assert "user forced" in sel["reason"]


def test_builder_can_raise_level():
    assert select_level([], requested_level=2, requested_by="builder")["level"] == 2


# -- ledger lifecycle -------------------------------------------------------

def test_ledger_transitions_open_fixed_resolved_reopened(ledger):
    row = ledger.upsert_finding("hash1", _finding(), iteration=1, baseline=True)
    assert row["status"] == "OPEN" and row["baseline"] == 1
    row = ledger.mark_fixed_pending_verify(row["id"])
    assert row["status"] == "FIXED_PENDING_VERIFY"
    with pytest.raises(LedgerError):
        ledger.resolve(row["id"], "")  # builder claim alone never resolves
    row = ledger.resolve(row["id"], "recheck: delete by id removed only that row")
    assert row["status"] == "RESOLVED"
    # Seen again on the next iteration: reopened, not duplicated.
    row = ledger.upsert_finding("hash1", _finding(), iteration=2)
    assert row["status"] == "REOPENED"
    assert len(ledger.list_findings("hash1")) == 1


def test_fingerprint_dedupe_and_anchor_normalization(ledger):
    a = ledger.upsert_finding("h", _finding(anchor="Delete Record!"), iteration=1)
    b = ledger.upsert_finding("h", _finding(anchor="delete-record"), iteration=2)
    assert a["id"] == b["id"] and b["last_iteration"] == 2
    assert fingerprint("correctness", "Delete Record!", "code.live_path") == \
        fingerprint("correctness", "delete-record", "code.live_path")
    with pytest.raises(LedgerError):
        fingerprint("made_up_category", "x", "code.live_path")


def test_ignore_authority_user_only_for_major_critical(ledger):
    row = ledger.upsert_finding("h", _finding(severity="critical"), iteration=1)
    with pytest.raises(LedgerError):
        ledger.ignore(row["id"], actor="builder", reason="later", expiry=time.time() + 60)
    with pytest.raises(LedgerError):
        ledger.ignore(row["id"], actor="user", reason="", expiry=time.time() + 60)
    row = ledger.ignore(row["id"], actor="user", reason="accepted risk",
                        expiry=time.time() + 3600)
    assert row["status"] == "IGNORED" and row["ignored_by"] == "user"


def test_drop_keeps_row_and_critical_needs_refuting_evidence(ledger):
    row = ledger.upsert_finding("h", _finding(severity="critical"), iteration=1)
    with pytest.raises(LedgerError):
        ledger.drop(row["id"], reason="not real")
    row = ledger.drop(row["id"], reason="not real",
                      refuting_evidence="live path shows selector keyed by id")
    assert row["status"] == "DROPPED"
    assert len(ledger.list_findings("h")) == 1  # kept, with reason


def test_evidence_secret_redaction(ledger):
    secret = "api_key=sk-live-1234567890abcdef"
    row = ledger.upsert_finding("h", _finding(evidence=f"config shows {secret}"), iteration=1)
    assert "sk-live-1234567890abcdef" not in row["evidence"]
    assert "sk-live" not in redact_evidence(secret)


# -- verdict and parsing ----------------------------------------------------

def test_verdict_rules():
    crit = [{"severity": "critical"}]
    major = [{"severity": "major"}]
    minor = [{"severity": "minor"}]
    assert verdict_for(1, crit, coverage_complete=True) == "FAIL"
    assert verdict_for(2, major, coverage_complete=True) == "CONDITIONAL"
    assert verdict_for(2, minor, coverage_complete=True) == "PASS"
    assert verdict_for(4, [], coverage_complete=True) == "NO CRITICAL FOUND"
    assert verdict_for(4, minor, coverage_complete=True) == "NO CRITICAL FOUND"
    assert verdict_for(1, [], coverage_complete=False) == "INCOMPLETE"
    assert verdict_for(1, [], coverage_complete=True, known_type=False) == "CONDITIONAL"


def test_malformed_output_is_error_not_empty():
    assert "error" in parse_critic_output("not json")
    assert "error" in parse_critic_output(json.dumps({"findings": [{"category": "x"}]}))
    assert "error" in parse_critic_output(_critic_json([_finding(category="invented")]))


# -- run_audit end to end with a fake spawner --------------------------------

def test_run_audit_level2_writes_ledger_and_reports(ledger):
    spawner = FakeSpawner([_critic_json([_finding()])])
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="code",
                       purpose="delete by id", manifest=_manifest(),
                       requested_level=2, requested_by="builder")
    assert report["verdict"] == "CONDITIONAL"  # one major open
    assert report["baseline"] is True
    assert report["exposed_tools"]["sequence_flow"] == [
        "read_file", "search_files", "web_search", "web_extract"]
    assert spawner.calls[0]["toolsets"] == ("nanobot_readonly",)
    assert len(ledger.list_findings(report["manifest"]["artifact_hash"])) == 1
    # Second run is not baseline, and the same finding dedupes.
    spawner2 = FakeSpawner([_critic_json([_finding()])])
    report2 = run_audit(ledger=ledger, spawner=spawner2, artifact_type="code",
                        purpose="delete by id", manifest=_manifest(),
                        requested_level=2, requested_by="builder", iteration=2)
    assert report2["baseline"] is False
    assert len(ledger.list_findings(report["manifest"]["artifact_hash"])) == 1


def test_malformed_critic_output_blocks_pass(ledger):
    spawner = FakeSpawner(["garbage, not json"])
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="code",
                       purpose="x", manifest=_manifest(), requested_level=1,
                       requested_by="builder")
    assert report["verdict"] == "INCOMPLETE"
    assert report["unaudited_slices"] == ["sanity"]


def test_spawn_refusal_is_incomplete_never_write_fallback(ledger):
    spawner = FakeSpawner([dispatcher.SpawnRefused("toolsets would broaden parent permissions")])
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="code",
                       purpose="x", manifest=_manifest(),
                       requested_level=2, requested_by="builder")
    assert report["verdict"] == "INCOMPLETE"
    assert spawner.calls[0]["toolsets"] == ("nanobot_readonly",)


def test_risk_floor_forces_level3_execution(ledger):
    spawner = SliceSpawner({"logic": [_critic_json([])], "spec_compliance": [_critic_json([])],
                            "live_path_state": [_critic_json([])], "lead": [_critic_json([])]})
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="code",
                       purpose="auth change", manifest=_manifest(), signals=["auth"],
                       requested_level=1, requested_by="builder")
    assert report["level"] == 3
    assert report["verdict"] == "PASS"
    assert {c["slice"] for c in spawner.calls} == {
        "logic", "spec_compliance", "live_path_state", "lead"}


def test_register_registers_critique_tool():
    import plugins.critique as critique

    registered = {}

    class FakeCtx:
        def register_tool(self, **kw):
            registered.update(kw)

        def register_command(self, name, handler=None, **kw):
            registered["command"] = name

    critique.register(FakeCtx())
    assert registered["name"] == "critique_run"
    assert registered["toolset"] == "critique"
    assert registered["schema"]["name"] == "critique_run"


# -- Levels 3-4, visual protocol, seeded faults, discovery -------------------

import re
import threading


class SliceSpawner:
    """Fake spawner keyed by slice name parsed from the goal; thread-safe."""

    def __init__(self, outputs):
        self.outputs = {k: list(v) for k, v in outputs.items()}
        self.calls = []
        self._lock = threading.Lock()

    def spawn(self, goal, context, toolsets):
        slice_name = re.search(r"Your slice: (\w+)\.", goal).group(1)
        with self._lock:
            self.calls.append({"slice": slice_name, "goal": goal,
                               "context": context, "toolsets": toolsets})
            out = self.outputs[slice_name].pop(0)
        if isinstance(out, Exception):
            raise out
        return out


def _visual_manifest(**over):
    base = dict(content=b"landing v1", viewport="390x844", device_profile="phone",
                cache_state="cold", scroll_steps=[{"y": 0}, {"y": 800}],
                timestamps=[0.0, 1.2], spacing_measurements=[{"gap": 24}],
                evidence_bundle=["bundle/shot1.png", "bundle/trace.json"],
                provenance={"purpose": "user"})
    return build_manifest(**{**base, **over})


def test_level3_parallel_crew_lead_dedupe_and_drop(ledger):
    dup = _finding()
    false_alarm = _finding(category="accuracy", anchor="readme_claim",
                           standard="code.evidence", severity="minor")
    spawner = SliceSpawner({
        "logic": [_critic_json([dup])],
        "spec_compliance": [_critic_json([dup, false_alarm])],  # duplicate across slices
        "live_path_state": [_critic_json([])],
        "lead": [json.dumps({"findings": [], "checked": ["lead"], "not_checked": [],
                             "dropped": [{"category": "accuracy", "anchor": "readme_claim",
                                          "standard": "code.evidence",
                                          "reason": "claim matches live output",
                                          "refuting_evidence": "output named in artifact"}]})],
    })
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="code",
                       purpose="delete by id", manifest=_manifest(),
                       requested_level=3, requested_by="builder")
    assert report["verdict"] == "CONDITIONAL"  # one major remains open
    rows = ledger.list_findings(report["manifest"]["artifact_hash"])
    assert len(rows) == 2  # duplicate deduped by fingerprint, dropped row kept
    assert {r["status"] for r in rows} == {"OPEN", "DROPPED"}
    assert report["dropped"] and report["dropped"][0]["reason"]
    assert all(c["toolsets"] == ("nanobot_readonly",) for c in spawner.calls)


def test_level3_specialist_failure_skips_lead_and_is_incomplete(ledger):
    spawner = SliceSpawner({
        "logic": [dispatcher.SpawnRefused("refused")],
        "spec_compliance": [_critic_json([])], "live_path_state": [_critic_json([])],
        "lead": [_critic_json([])],
    })
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="code",
                       purpose="x", manifest=_manifest(),
                       requested_level=3, requested_by="builder")
    assert report["verdict"] == "INCOMPLETE"
    assert "logic" in report["unaudited_slices"]
    assert "lead" not in {c["slice"] for c in spawner.calls}


def test_level4_attack_devils_dispute_and_user_override(ledger):
    crit = _finding(severity="critical")
    spawner = SliceSpawner({
        "logic": [_critic_json([])], "spec_compliance": [_critic_json([])],
        "live_path_state": [_critic_json([])],
        "attack": [_critic_json([crit])],
        "devils_advocate": [_critic_json([_finding(
            category="premise", anchor="purpose", standard="code.spec",
            severity="major", evidence="premise shields a needed decision")])],
        "lead": [_critic_json([])],
        # dispute wave: one sequential spawn per open critical/major
        "dispute": [_critic_json([]), _critic_json([])],
    })
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="code",
                       purpose="delete by id", manifest=_manifest(),
                       requested_level=4, requested_by="builder",
                       user_override={"actor": "user", "reason": "ship anyway, tracked"})
    assert report["verdict"] == "FAIL"  # override recorded, verdict not rewritten
    assert report["override"]["actor"] == "user"
    assert len(ledger.list_overrides(report["manifest"]["artifact_hash"])) == 1
    slices = [c["slice"] for c in spawner.calls]
    assert slices.count("dispute") == 2 and slices[-2:] == ["dispute", "dispute"]


def test_level4_no_critical_wording_and_builder_override_refused(ledger):
    spawner = SliceSpawner({"accuracy": [_critic_json([])], "logic": [_critic_json([])],
                            "requirement_fit": [_critic_json([])],
                            "attack": [_critic_json([])],
                            "devils_advocate": [_critic_json([])],
                            "lead": [_critic_json([])]})
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="text",
                       purpose="doc", manifest=_manifest(),
                       requested_level=4, requested_by="builder")
    assert report["verdict"] == "NO CRITICAL FOUND"
    with pytest.raises(LedgerError):
        ledger.record_override("h", 4, actor="builder", reason="ship it")


def test_visual_sequence_slice_unaudited_without_capture_bundle(ledger):
    spawner = SliceSpawner({"visual_sequence": [_critic_json([])]})
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="visual",
                       purpose="landing", manifest=_manifest(),
                       requested_level=2, requested_by="builder")
    assert report["verdict"] == "INCOMPLETE"
    assert report["unaudited_slices"] == ["visual_sequence"]
    assert spawner.calls == []  # never spawned without the evidence bundle
    assert any("capture protocol missing" in n for n in report["not_checked"])


def test_visual_level3_with_bundle_runs_and_sequence_finding_kept(ledger):
    seq = _finding(category="sequence_flow", anchor="hero", standard="visual.arrival",
                   evidence="bundle trace shows layout flash at 0.3s")
    spawner = SliceSpawner({"arrival": [_critic_json([seq])],
                            "scroll_spacing": [_critic_json([])],
                            "markup_style_script": [_critic_json([])],
                            "lead": [_critic_json([])]})
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="visual",
                       purpose="landing", manifest=_visual_manifest(),
                       requested_level=3, requested_by="builder")
    assert report["verdict"] == "CONDITIONAL"
    assert len(report["open_findings"]) == 1
    assert report["exposed_tools"]["arrival"][-1] == "vision_analyze"


def test_sequence_finding_rejected_without_bundle(ledger):
    seq = _finding(category="spacing_rhythm", anchor="hero", standard="visual.spacing")
    spawner = SliceSpawner({"sanity": [_critic_json([seq])]})
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="visual",
                       purpose="landing", manifest=_manifest(),
                       requested_level=1, requested_by="builder")
    assert report["verdict"] == "INCOMPLETE"
    assert report["open_findings"] == []
    assert any("rejected" in n for n in report["not_checked"])


def test_seeded_fault_measurement_two_iterations(ledger):
    """Held-out seeded faults: precision, false positives, missed, repeat.

    Seeded ground truth (not used to write standards): 4 faults. The fake
    critic finds 3 true + 1 false in iteration 1, repeats the same set in
    iteration 2. Pipeline measurement only; live-model quality not claimed.
    """
    seeded = {_finding(anchor=f"fault_{i}")["anchor"] for i in range(4)}
    found = [_finding(anchor=f"fault_{i}") for i in range(3)]
    false_pos = _finding(anchor="not_a_fault", category="accuracy", standard="code.evidence")
    outputs = [_critic_json(found + [false_pos])] * 2
    anchors = []
    for iteration in (1, 2):
        report = run_audit(ledger=ledger, spawner=FakeSpawner([outputs[iteration - 1]]),
                           artifact_type="code", purpose="seeded", manifest=_manifest(),
                           requested_level=1, requested_by="builder", iteration=iteration)
        anchors.append({r["fingerprint"] for r in report["open_findings"]})
    rows = ledger.list_findings(report["manifest"]["artifact_hash"])
    assert len(rows) == 4  # 3 true + 1 false, deduped across iterations
    true_found = 3
    precision = true_found / len(rows)
    missed = len(seeded) - true_found
    repeat_rate = len(anchors[0] & anchors[1]) / len(anchors[0])
    assert precision == 0.75 and missed == 1 and repeat_rate == 1.0


def test_lifecycle_spawner_request_is_exact_and_read_only():
    from plugins.critique.dispatcher import LifecycleSpawner

    seen = {}

    class FakeService:
        def launch(self, request):
            seen["request"] = request
            return "handle"

        def wait(self, handle):
            seen["waited"] = True

        def result(self, handle):
            return type("R", (), {"ready": True, "summary": "{}", "error_classification": None})()

    assert LifecycleSpawner(FakeService()).spawn("g", "c", ("nanobot_readonly",)) == "{}"
    req = seen["request"]
    assert req.allowed_toolsets == ("nanobot_readonly",)
    assert req.exact_toolsets is True and req.role == "leaf"
    assert {"write_file", "patch", "terminal", "delegate_task"} <= set(req.blocked_tools)


def test_real_plugin_discovery_registers_critique_tool(tmp_path, monkeypatch):
    """Real PluginManager discovery with a temp HERMES_HOME, critique enabled."""
    import hermes_yaml as yaml
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(
        yaml.safe_dump({"plugins": {"enabled": ["critique"]}}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_cli import plugins as pmod
    mgr = pmod.PluginManager()
    mgr.discover_and_load()
    assert "critique" in mgr._plugins
    loaded = mgr._plugins["critique"]
    assert loaded.enabled, loaded.error
    assert "critique_run" in mgr._plugin_tool_names


# -- critic-fix round: context, content, risk, enforcement, user surfaces ----

def test_l3_crew_threads_inherit_parent_contextvars(ledger):
    """ThreadPoolExecutor must propagate the parent ContextVar binding
    (subagent parent / profile scope), or L3/L4 spawns lose the parent."""
    import contextvars
    var = contextvars.ContextVar("critique_test_parent", default=None)
    seen = {}

    class CtxSpawner(SliceSpawner):
        def spawn(self, goal, context, toolsets):
            seen[re.search(r"Your slice: (\w+)\.", goal).group(1)] = var.get()
            return super().spawn(goal, context, toolsets)

    spawner = CtxSpawner({s: [_critic_json([])] for s in
                          ("logic", "spec_compliance", "live_path_state", "lead")})
    token = var.set("parent-agent")
    try:
        run_audit(ledger=ledger, spawner=spawner, artifact_type="code",
                  purpose="x", manifest=_manifest(),
                  requested_level=3, requested_by="builder")
    finally:
        var.reset(token)
    assert seen and all(v == "parent-agent" for v in seen.values()), seen


def test_critics_receive_artifact_content_and_purpose(ledger):
    spawner = FakeSpawner([_critic_json([])])
    manifest = build_manifest(content=b"def pick_record(row_id):\n    return rows.pop(0)\n",
                              files=["app/records.py"])
    run_audit(ledger=ledger, spawner=spawner, artifact_type="code",
              purpose="return exactly the named record", manifest=manifest,
              requested_level=1, requested_by="builder")
    ctx = spawner.calls[0]["context"]
    assert "rows.pop(0)" in ctx  # content, not hash only
    assert "return exactly the named record" in ctx  # purpose


def test_risk_derived_from_files_and_content_not_caller_signals(ledger):
    spawner = SliceSpawner({s: [_critic_json([])] for s in
                            ("logic", "spec_compliance", "live_path_state", "lead")})
    manifest = build_manifest(
        content=b"def login(password): check token; delete session row",
        files=["app/auth.py"])
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="code",
                       purpose="x", manifest=manifest, signals=[],
                       requested_level=1, requested_by="builder")
    assert report["level"] >= 3
    assert {"auth", "deletion"} <= set(report["selection"]["triggers"])


def test_finding_requires_nonempty_evidence_reference_why_and_registry_standard():
    for field in ("evidence", "reference", "why"):
        assert "error" in parse_critic_output(_critic_json([_finding(**{field: "  "})])), field
    assert "error" in parse_critic_output(
        _critic_json([_finding(standard="invented.standard")]))
    assert "error" not in parse_critic_output(_critic_json([_finding()]))


def test_ledger_rejects_empty_evidence_and_unknown_standard(ledger):
    with pytest.raises(LedgerError):
        ledger.upsert_finding("h", _finding(evidence=""), iteration=1)
    with pytest.raises(LedgerError):
        ledger.upsert_finding("h", _finding(standard="nope.nope"), iteration=1)


def test_pass_not_possible_with_empty_checked(ledger):
    spawner = FakeSpawner([json.dumps({"findings": [], "checked": [],
                                       "not_checked": []})])
    report = run_audit(ledger=ledger, spawner=spawner, artifact_type="code",
                       purpose="x", manifest=_manifest(),
                       requested_level=1, requested_by="builder")
    assert report["verdict"] == "INCOMPLETE"


def test_severity_downgrade_needs_refuting_evidence(ledger):
    row = ledger.upsert_finding("h", _finding(severity="critical"), iteration=1)
    row = ledger.upsert_finding("h", _finding(severity="minor"), iteration=2)
    assert row["severity"] == "critical"  # silent downgrade refused
    row = ledger.upsert_finding(
        "h", _finding(severity="minor",
                      refuting_evidence="live path keys the selector by id"),
        iteration=3)
    assert row["severity"] == "minor"
    # Dropping a major also needs refuting evidence, not only critical.
    major = ledger.upsert_finding("h", _finding(anchor="other", severity="major"),
                                  iteration=1)
    with pytest.raises(LedgerError):
        ledger.drop(major["id"], reason="not real")


def test_ignore_expiry_reopens_finding(ledger):
    row = ledger.upsert_finding("h", _finding(severity="major"), iteration=1)
    with pytest.raises(LedgerError):
        ledger.ignore(row["id"], actor="user", reason="later",
                      expiry=time.time() - 1)  # already expired
    row = ledger.ignore(row["id"], actor="user", reason="accepted for now",
                        expiry=time.time() + 3600)
    assert row["status"] == "IGNORED"
    reopened = ledger.list_findings("h", now=time.time() + 7200)
    assert reopened[0]["status"] == "OPEN"


def test_level4_coverage_includes_level3_crew_plus_attack(ledger):
    from plugins.critique.dispatcher import CREWS
    for artifact_type in ("code", "text", "visual", "generic"):
        assert set(CREWS[3][artifact_type]) <= set(CREWS[4][artifact_type])
        assert {"attack", "devils_advocate"} <= set(CREWS[4][artifact_type])


def test_user_command_force_level_ignore_resolve_mark_fixed(ledger, monkeypatch):
    import plugins.critique as critique
    monkeypatch.setattr(critique, "_make_ledger", lambda: ledger)
    row = ledger.upsert_finding("h", _finding(severity="critical"), iteration=1)
    out = critique.critique_command(f"ignore {row['id']} 7 accepted risk for now")
    assert "IGNORED" in out
    out = critique.critique_command(f"mark-fixed {row['id']}")
    assert "FIXED_PENDING_VERIFY" in out
    out = critique.critique_command(f"resolve {row['id']} recheck passed live")
    assert "RESOLVED" in out
    out = critique.critique_command("force-level 4")
    assert "4" in out
    assert ledger.pop_forced_level() == 4
    assert ledger.pop_forced_level() is None  # consumed once


def test_register_registers_user_command():
    import plugins.critique as critique
    registered = {}

    class FakeCtx:
        def register_tool(self, **kw):
            registered["tool"] = kw

        def register_command(self, name, handler=None, **kw):
            registered["command"] = (name, handler, kw)

    critique.register(FakeCtx())
    assert registered["command"][0] == "critique"
    assert callable(registered["command"][1])
