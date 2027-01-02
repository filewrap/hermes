"""UInalogy dispatcher: spawn the dedicated agent, verify, store, report.

One dedicated sub-agent drives the engine at one target. It spawns
through PluginContext.subagent_lifecycle (the public plugin seam,
verified against agent/subagent_lifecycle.py: launch(request) with
allowed_toolsets + exact_toolsets + blocked_tools -- the one spawner
contract both this plugin and critique use -- wait() with no timeout,
result().summary). A second spawn verifies the findings against the evidence
ledger before anything is signed. A refused spawn or malformed output
is INCOMPLETE coverage, never empty findings and never a pass.

Toolsets by mode:
- study / output 1,2,4: browser + web + vision. The agent operates the
  real site; state writes belong to the parent store, so the child
  needs no file write path.
- output 3,5 and both add-ons: file + terminal join, because building
  is the asked work. Still gated: these modes only exist when the
  owner asked for that output/add-on for that target.

Blocked in every mode: messaging, cron, memory writes, skill editing,
further delegation, browser vault/dialog (no login, no personal data
unless the owner orders it for that target -- that order changes the
brief, not a silent tool grant).
"""

from __future__ import annotations

from typing import Any, Optional

from .engine import (
    UinalogyError, coverage, gate_output, parse_agent_output,
    revisit_diff, stands_high, validate_target,
)
from .prompts import (
    build_context, build_goal, build_verify_context, build_verify_goal,
)
from .store import RunStore

STUDY_TOOLSETS = ("browser", "web", "vision")
BUILD_TOOLSETS = ("browser", "web", "vision", "file", "terminal")

BLOCKED_TOOLS = (
    "send_message", "cronjob_manage", "memory", "skill_manage",
    "delegate_task", "nanobot", "browser_vault", "browser_dialog",
    "image_generate",
)

# Lifecycle context limit is a core mechanic (32k); extras trim first,
# registry text never does.
_CONTEXT_LIMIT = 32_000


class SpawnRefused(RuntimeError):
    """The spawner refused or failed; the run is INCOMPLETE, never passed."""


class LifecycleSpawner:
    """Spawn seam over PluginContext.subagent_lifecycle."""

    def __init__(self, service: Any):
        self._service = service

    def spawn(self, goal: str, context: str,
              toolsets: tuple[str, ...]) -> str:
        from agent.subagent_lifecycle import SubagentLaunchRequest
        if len(context) > _CONTEXT_LIMIT:
            context = context[:_CONTEXT_LIMIT]
        try:
            handle = self._service.launch(SubagentLaunchRequest(
                goal=goal, context=context, role="leaf",
                allowed_toolsets=tuple(toolsets),
                exact_toolsets=True,
                blocked_tools=BLOCKED_TOOLS))
            self._service.wait(handle)  # no timeout
            result = self._service.result(handle)
        except Exception as exc:
            raise SpawnRefused(str(exc)) from exc
        if not result.ready or result.summary is None:
            raise SpawnRefused(
                f"UInalogy agent did not complete: "
                f"{result.error_classification}")
        return result.summary


def toolsets_for(mode: str, output: Optional[int]) -> tuple[str, ...]:
    if mode in ("design_to_code", "reverse_engineer"):
        return BUILD_TOOLSETS
    if output in (3, 5):
        return BUILD_TOOLSETS
    return STUDY_TOOLSETS


def run_uinalogy(*, store: RunStore, spawner: Any, target: str,
                 mode: str = "study", output: Optional[int] = None,
                 owner_asked: bool = False, scope: str = "",
                 live_scroll_input: str = "",
                 screenshot_note: str = "",
                 verify: bool = True) -> dict[str, Any]:
    """One run end to end. Gate first, spawn, verify, store, report.

    Findings only unless a gated output was owner-asked. State is
    written before the report returns, so what was left behind is on
    disk either way.
    """
    checked = validate_target(target)
    gate = gate_output(output, owner_asked=owner_asked, mode=mode)
    run_id = store.start_run(target=checked["url"], host=checked["host"],
                             mode=gate["mode"], output=gate["output"],
                             scope=scope)
    previous = store.previous_run(checked["host"], before_id=run_id)
    report: dict[str, Any] = {
        "run_id": run_id, "target": checked["url"],
        "host": checked["host"], "mode": gate["mode"],
        "output": gate["output"], "gate": gate["reason"],
        "status": "INCOMPLETE", "not_checked": [],
    }
    try:
        context = build_context(
            target=checked["url"], mode=gate["mode"],
            output=gate["output"], scope=scope,
            live_scroll_input=live_scroll_input,
            previous_report=(previous or {}).get("report"),
            screenshot_note=screenshot_note)
        raw = spawner.spawn(
            build_goal(target=checked["url"], mode=gate["mode"],
                       output=gate["output"]),
            context, toolsets_for(gate["mode"], gate["output"]))
    except Exception as exc:
        report["not_checked"].append(f"dedicated agent spawn failed: {exc}")
        store.finish_run(run_id, status="INCOMPLETE",
                         coverage="spawn refused", report=report)
        return report

    parsed = parse_agent_output(raw)
    if "error" in parsed:
        report["not_checked"].append(parsed["error"])
        store.finish_run(run_id, status="INCOMPLETE",
                         coverage="malformed agent output", report=report)
        return report

    evidence = parsed.pop("evidence", []) if "evidence" in parsed else []
    # Evidence rides in claims/passes when the agent folds it there;
    # explicit ledger rows win when present.
    if verify:
        try:
            verified_raw = spawner.spawn(
                build_verify_goal(target=checked["url"]),
                build_verify_context(target=checked["url"],
                                     report=parsed, evidence=evidence),
                STUDY_TOOLSETS)
            verified = parse_agent_output(verified_raw)
            if "error" in verified:
                report["not_checked"].append(
                    f"verification malformed, findings unsigned: "
                    f"{verified['error']}")
                parsed["signed"] = False
            else:
                evidence = verified.pop("evidence", evidence) \
                    if "evidence" in verified else evidence
                parsed = verified
                parsed["signed"] = True
        except Exception as exc:
            report["not_checked"].append(
                f"verification spawn failed, findings unsigned: {exc}")
            parsed["signed"] = False
    else:
        parsed["signed"] = False
        report["not_checked"].append("verification pass skipped by caller")

    cov = coverage((parsed.get("passes") or {}).keys())
    report.update(parsed)
    report["coverage"] = cov
    report["stands_high"] = stands_high(parsed.get("difference_tests") or {})
    report["status"] = "COMPLETE" if cov["complete"] else "INCOMPLETE"
    if previous:
        report["revisit_diff"] = revisit_diff(
            (previous.get("report") or {}).get("passes") or {},
            parsed.get("passes") or {})
    # Gated output content is stored only for the asked output; an
    # unasked output_content from the agent is dropped, named plainly.
    output_content = parsed.get("output_content")
    if output_content and gate["output"]:
        store.save_output(run_id, gate["output"], str(output_content))
        report["output_saved"] = gate["output"]
    elif output_content:
        report["output_content"] = None
        report["not_checked"].append(
            "agent returned output_content with no gated output asked; "
            "dropped, findings only")
    if evidence:
        store.add_evidence(run_id, evidence)
    if parsed.get("claims"):
        store.add_claims(run_id, parsed["claims"])
    store.finish_run(
        run_id, status=report["status"], coverage=cov["verdict"],
        report=report,
        rea_web_loaded=bool(parsed.get("rea_web_loaded")),
        rea_web_reason=str(parsed.get("rea_web_reason") or ""))
    return report
