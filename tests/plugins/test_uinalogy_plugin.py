"""UInalogy plugin tests: gating, engine checks, dispatch, store.

Fake spawner only; no live network, no model. The dedicated agent's
JSON is fabricated here to prove parsing, verification, storage and
the refusal paths -- live proof is a real target run on a host.
"""

import json

import pytest

from plugins.uinalogy.dispatcher import run_uinalogy, toolsets_for
from plugins.uinalogy.engine import (
    OUTPUTS, PASS_IDS, UinalogyError, contrast_ratio, coverage,
    engine_manifest, fixed_vs_selected, gate_output, motion_check,
    parse_agent_output, revisit_diff, single_html_verdict, spacing_scale,
    stands_high, target_size_check, type_scale, validate_target,
)
from plugins.uinalogy.prompts import build_context, build_goal
from plugins.uinalogy.store import RunStore


def _agent_json(**overrides):
    data = {
        "passes": {pid: f"{pid} measured" for pid in PASS_IDS},
        "claims": [{"claim": "hero headline 64px",
                    "confidence": "measured",
                    "evidence": "h1, 1440, computed style, 64px",
                    "location": "hero"}],
        "evidence": [{"pass_id": "hero", "element": "h1",
                      "viewport": "1440", "method": "computed style",
                      "value": "64px", "confidence": "measured"}],
        "anatomy": {"purpose": {"verdict": "strong",
                                "earning_fact": "one CTA, hero claim"}},
        "concept": {"one_sentence_concept": "a stage for one claim"},
        "difference_tests": {
            t: {"result": "pass", "evidence": "measured"}
            for t in ("five_second", "squint_grayscale", "removal",
                      "swap", "memory", "phone", "cost")},
        "laws": [{"name": "Fitts", "result": "match",
                  "location": "hero CTA", "measured": "48px target",
                  "fixed_or_selected": "fixed, repeated 6 times"}],
        "findings": ["signature device present"],
        "opinion": ["opinion: calm surface"],
        "custom_designs": [],
        "highest_leverage_fixes": ["a", "b", "c"],
        "do_not_touch": ["x", "y", "z"],
        "not_checked": [],
        "output_content": None,
        "rea_web_loaded": False,
        "rea_web_reason": "study only, engine enough",
    }
    data.update(overrides)
    return json.dumps(data)


class FakeSpawner:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def spawn(self, goal, context, toolsets):
        self.calls.append((goal, context, toolsets))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture()
def store(tmp_path):
    s = RunStore(tmp_path / "runs.db")
    yield s
    s.close()


# -- gating ---------------------------------------------------------------

def test_study_is_findings_only():
    gate = gate_output(None, owner_asked=False)
    assert gate["mode"] == "study" and gate["output"] is None


def test_output_refused_without_owner_ask():
    with pytest.raises(UinalogyError, match="gated"):
        gate_output(1, owner_asked=False)


def test_output_allowed_when_owner_asked():
    gate = gate_output(3, owner_asked=True, mode="output")
    assert gate["output"] == 3 and gate["gated"] is True


def test_addon_modes_are_owner_triggers():
    for mode in ("design_to_code", "reverse_engineer"):
        assert gate_output(None, owner_asked=False, mode=mode)["mode"] == mode


def test_bad_output_and_mode_refuse():
    with pytest.raises(UinalogyError):
        gate_output(6, owner_asked=True)
    with pytest.raises(UinalogyError):
        gate_output(None, owner_asked=False, mode="whatever")


def test_target_validation():
    assert validate_target("https://example.com/x")["host"] == "example.com"
    for bad in ("example.com", "ftp://example.com", "",
                "https://user:pass@example.com"):
        with pytest.raises(UinalogyError):
            validate_target(bad)


# -- pure checks ------------------------------------------------------------

def test_fixed_vs_selected_needs_repetition():
    result = fixed_vs_selected([8, 8, 8, 16, 16, 13])
    assert result["fixed"] == {8: 3}
    assert result["selected_once"] == {16: 2, 13: 1}
    assert result["system_ratio"] == 0.5


def test_contrast_wcag():
    assert contrast_ratio("#000000", "#ffffff")["ratio"] == 21.0
    weak = contrast_ratio("#aaaaaa", "#ffffff")
    assert weak["aa_text"] is False


def test_target_spacing_type_motion():
    assert target_size_check(48, 48)["thumb_target_44"] is True
    assert target_size_check(20, 48)["wcag_floor_24"] is False
    assert spacing_scale([8, 16, 24])["base"] == 8
    assert spacing_scale([8, 13])["off_scale"] == [13]
    assert "scale" in type_scale([16, 20, 25, 31])["verdict"]
    assert motion_check(120, "linear")["linear_break"] is True
    assert motion_check(200, "ease-out")["band"] == "small"


def test_coverage_names_missing_passes():
    cov = coverage(["arrive", "frame"])
    assert cov["complete"] is False and "laws" in cov["missing"]
    assert coverage(PASS_IDS)["complete"] is True


def test_stands_high_needs_core_tests():
    tests = {t: {"result": "pass"} for t in
             ("five_second", "squint_grayscale", "removal", "swap",
              "memory", "phone", "cost")}
    assert stands_high(tests)["stands_high"] is True
    tests["swap"] = {"result": "fail"}
    assert stands_high(tests)["core_difference"] is False


def test_single_html_certainty_gate():
    assert single_html_verdict(["backend/API dependency"])["yes"] is False
    assert single_html_verdict([], certainty=99.0)["yes"] is False
    assert single_html_verdict([], certainty=99.99)["yes"] is True


def test_revisit_diff():
    diff = revisit_diff({"a": 1, "b": 2}, {"a": 1, "b": 3, "c": 4})
    assert diff["changed"] == {"b": {"was": 2, "now": 3}}
    assert diff["added"] == {"c": 4} and diff["unchanged"] == ["a"]


def test_parse_rejects_unlabelled_and_evidenceless():
    bad = json.loads(_agent_json())
    bad["claims"] = [{"claim": "x", "confidence": "sure"}]
    assert "error" in parse_agent_output(json.dumps(bad))
    bad["claims"] = [{"claim": "x", "confidence": "measured"}]
    assert "error" in parse_agent_output(json.dumps(bad))
    assert "error" in parse_agent_output("not json")


def test_manifest_carries_whole_engine():
    manifest = engine_manifest()
    assert len(manifest["passes"]) == 12
    assert len(manifest["anatomy"]) == 9
    assert len(manifest["difference_tests"]) == 7
    assert manifest["law_count"] >= 50
    assert set(manifest["outputs"]) == {"1", "2", "3", "4", "5"}
    assert set(manifest["addons"]) == {"design_to_code",
                                       "reverse_engineer"}


def test_context_carries_engine_and_fits_lifecycle():
    context = build_context(target="https://example.com", mode="study")
    assert len(context) < 32_000
    for needle in ("TWELVE PASSES", "NINE-LAYER ANATOMY", "Fitts",
                   "ALWAYS-KEEP-UP", "findings only"):
        assert needle in context
    assert "Findings only" in build_goal(
        target="https://example.com", mode="study")


def test_toolsets_by_mode():
    assert toolsets_for("study", None) == ("browser", "web", "vision")
    assert "terminal" in toolsets_for("output", 5)
    assert "terminal" not in toolsets_for("output", 1)
    assert "file" in toolsets_for("reverse_engineer", None)


# -- dispatch + store ---------------------------------------------------------

def test_study_run_signs_and_stores(store):
    spawner = FakeSpawner([_agent_json(), _agent_json()])
    report = run_uinalogy(store=store, spawner=spawner,
                          target="https://example.com")
    assert report["status"] == "COMPLETE" and report["signed"] is True
    assert report["coverage"]["complete"] is True
    assert len(spawner.calls) == 2  # study + verification
    run = store.get_run(report["run_id"])
    assert run["status"] == "COMPLETE"
    assert store.evidence_for(report["run_id"])
    assert store.claims_for(report["run_id"])
    assert store.outputs_for(report["run_id"]) == []


def test_unasked_output_content_dropped(store):
    spawner = FakeSpawner([
        _agent_json(output_content="sneaky design.md"),
        _agent_json(output_content="sneaky design.md")])
    report = run_uinalogy(store=store, spawner=spawner,
                          target="https://example.com")
    assert report["output_content"] is None
    assert store.outputs_for(report["run_id"]) == []


def test_asked_output_saved(store):
    spawner = FakeSpawner([
        _agent_json(output_content="# design.md tokens"),
        _agent_json(output_content="# design.md tokens")])
    report = run_uinalogy(store=store, spawner=spawner,
                          target="https://example.com", mode="output",
                          output=1, owner_asked=True)
    assert report["output_saved"] == 1
    assert store.outputs_for(report["run_id"])[0]["content"].startswith(
        "# design.md")


def test_spawn_refusal_is_incomplete_never_pass(store):
    spawner = FakeSpawner([RuntimeError("no browser toolset")])
    report = run_uinalogy(store=store, spawner=spawner,
                          target="https://example.com")
    assert report["status"] == "INCOMPLETE"
    assert "spawn failed" in report["not_checked"][0]


def test_malformed_output_is_incomplete(store):
    spawner = FakeSpawner(["prose, no json"])
    report = run_uinalogy(store=store, spawner=spawner,
                          target="https://example.com")
    assert report["status"] == "INCOMPLETE"


def test_revisit_diff_against_saved_run(store):
    first = run_uinalogy(
        store=store, spawner=FakeSpawner([_agent_json(), _agent_json()]),
        target="https://example.com")
    changed = json.loads(_agent_json())
    changed["passes"]["hero"] = "hero changed"
    second = run_uinalogy(
        store=store,
        spawner=FakeSpawner([json.dumps(changed), json.dumps(changed)]),
        target="https://example.com")
    assert first["run_id"] != second["run_id"]
    assert "hero" in second["revisit_diff"]["changed"]


def test_outputs_registry_complete():
    assert set(OUTPUTS) == {1, 2, 3, 4, 5}
    assert OUTPUTS[3]["certainty_required"] == 99.99
    assert len(OUTPUTS[4]["levels"]) == 7


def test_uinalogy_spawner_uses_exact_blocked_contract():
    """One spawner contract both plugins use: exact_toolsets + blocked_tools,
    both accepted and enforced by the lifecycle (not rejected)."""
    from plugins.uinalogy.dispatcher import BLOCKED_TOOLS, LifecycleSpawner
    seen = {}

    class FakeService:
        def launch(self, request):
            seen["request"] = request
            return "handle"

        def wait(self, handle):
            return None

        def result(self, handle):
            return type("R", (), {"ready": True, "summary": "{}",
                                  "error_classification": None})()

    assert LifecycleSpawner(FakeService()).spawn(
        "g", "c", ("browser", "web", "vision")) == "{}"
    req = seen["request"]
    assert req.exact_toolsets is True
    assert req.blocked_tools == BLOCKED_TOOLS
    assert req.allowed_toolsets == ("browser", "web", "vision")


def test_rea_web_bundled_and_gated():
    from plugins.uinalogy.rea import (
        REA_SCRIPTS, bundled_rea_dir, run_rea_script)
    root = bundled_rea_dir()
    for name in REA_SCRIPTS:
        assert (root / "scripts" / f"{name}.mjs").is_file()
    assert (root / "SKILL.md").is_file()
    assert (root / "LICENSE").is_file()
    assert (root / "scripts" / "package.json").is_file()
    # No owner word: refuse before any execution.
    with pytest.raises(UinalogyError, match="owner"):
        run_rea_script(script="capture", target="https://example.com",
                       args=["https://example.com"], owner_asked=False)
    # Named script only.
    with pytest.raises(UinalogyError, match="script"):
        run_rea_script(script="rm", target="https://example.com",
                       args=[], owner_asked=True)
    # Named target only: args must carry the approved target.
    with pytest.raises(UinalogyError, match="target"):
        run_rea_script(script="probe", target="https://example.com",
                       args=["https://other.example"], owner_asked=True)


def test_rea_capture_needs_context_key_from_host_env(monkeypatch):
    from plugins.uinalogy.rea import run_rea_script
    monkeypatch.delenv("CONTEXT_DEV_API_KEY", raising=False)
    with pytest.raises(UinalogyError, match="CONTEXT_DEV_API_KEY"):
        run_rea_script(script="capture", target="https://example.com",
                       args=["https://example.com"], owner_asked=True)


def test_rea_runner_scrubs_key_and_passes_env_only(monkeypatch):
    from plugins.uinalogy import rea
    monkeypatch.setenv("CONTEXT_DEV_API_KEY", "sekret-value")
    seen = {}

    class Done:
        returncode = 0
        stdout = "ok sekret-value done"
        stderr = ""

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        seen["env_key"] = kw["env"].get("CONTEXT_DEV_API_KEY")
        return Done()

    monkeypatch.setattr(rea.subprocess, "run", fake_run)
    monkeypatch.setattr(rea, "_ensure_deps", lambda root: None)
    out = rea.run_rea_script(
        script="capture", target="https://example.com",
        args=["https://example.com", "--env-file", "/tmp/x"],
        owner_asked=True)
    assert out["success"] is True
    assert "sekret-value" not in out["stdout"]
    assert seen["env_key"] == "sekret-value"
    assert "--env-file" not in seen["cmd"]  # host env only, no key files
