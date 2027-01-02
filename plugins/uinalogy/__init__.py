"""uinalogy plugin: dedicated UI-analogy sub-agent for Hermes.

General plugin, not a delegation backend. Registers one tool,
uinalogy_run. The dedicated agent spawns read/operate-only through
PluginContext.subagent_lifecycle (browser + web + vision; file +
terminal join only for owner-asked build outputs/add-ons), works the
twelve passes test -> crawl -> read -> measure -> verify, and a second
spawn verifies findings against the evidence ledger before signing.
Run state persists in the mandatory store under plugin-data. Five
outputs are gated: findings only unless the owner asked for that one,
for that target. Add-ons design-to-code and reverse-engineer-website
(REA-Web) widen study/build area; the original engine, anatomy, laws,
verification and gating stay unchanged.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from .dispatcher import LifecycleSpawner, run_uinalogy
from .engine import UinalogyError, engine_manifest
from .rea import REA_SCRIPTS, run_rea_script
from .store import RunStore

_CTX: Any = None

TOOL_SCHEMA = {
    "name": "uinalogy_run",
    "description": (
        "Run the dedicated UInalogy sub-agent at one target website: "
        "test, crawl, read, measure, verify across twelve passes at "
        "1440/768/390, nine-layer anatomy, concept extraction, seven "
        "difference tests, law-by-law check, evidence ledger. Every "
        "claim labelled measured/inferred/unknown. Findings only by "
        "default; outputs 1-5 (design.md, per-section md, single-HTML "
        "copy, 7-level recon zip, compare loop) are gated and run "
        "only when owner_asked is true for that output and target. "
        "Add-on modes design_to_code (screenshot to website) and "
        "reverse_engineer (case study + build the same, REA-Web) "
        "widen study/build area; original engine unchanged. Never "
        "logs in, pays, or submits personal data unless the owner "
        "ordered it for that target."
    ),
    "parameters": {
        "type": "object",
        "required": ["target"],
        "properties": {
            "target": {"type": "string",
                       "description": "Target website URL (http/https)."},
            "mode": {"type": "string",
                     "enum": ["study", "output", "design_to_code",
                              "reverse_engineer"],
                     "description": "study = findings only (default)."},
            "output": {"type": "integer", "minimum": 1, "maximum": 5,
                       "description": "Gated output number, only with "
                                      "owner_asked."},
            "owner_asked": {"type": "boolean",
                            "description": "True only when the owner "
                                           "asked for this output, for "
                                           "this target."},
            "scope": {"type": "string",
                      "description": "Owner scope, e.g. hero and "
                                     "footer only."},
            "live_scroll_input": {
                "type": "string",
                "description": "Parent live-scroll pass as extra input "
                               "for the agent to verify; never a "
                               "replacement for its measurement."},
            "screenshot_note": {
                "type": "string",
                "description": "Screenshot/mockup description for "
                               "design_to_code mode."},
            "manifest": {"type": "boolean",
                         "description": "Return the engine manifest "
                                        "instead of running."},
        },
    },
}


def _make_store() -> RunStore:
    return RunStore()  # plugin_db("uinalogy", "runs.db") under plugin-data


def _make_spawner() -> LifecycleSpawner:
    if _CTX is None:
        raise RuntimeError("uinalogy plugin not registered")
    return LifecycleSpawner(_CTX.subagent_lifecycle)


def uinalogy_run(args: dict[str, Any], **_kw: Any) -> str:
    """Tool handler. Gating is enforced in code, not in the prompt:
    an output without owner_asked refuses before any spawn."""
    try:
        if args.get("manifest"):
            return json.dumps({"success": True,
                               "manifest": engine_manifest()},
                              default=str)
        store = _make_store()
        try:
            report = run_uinalogy(
                store=store, spawner=_make_spawner(),
                target=str(args.get("target") or ""),
                mode=str(args.get("mode") or "study"),
                output=(int(args["output"])
                        if args.get("output") is not None else None),
                owner_asked=bool(args.get("owner_asked")),
                scope=str(args.get("scope") or ""),
                live_scroll_input=str(args.get("live_scroll_input") or ""),
                screenshot_note=str(args.get("screenshot_note") or ""))
        finally:
            store.close()
        return json.dumps({"success": report["status"] == "COMPLETE",
                           "report": report}, default=str)
    except UinalogyError as exc:
        return json.dumps({"success": False, "error": str(exc),
                           "status": "REFUSED"})
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc),
                           "status": "INCOMPLETE"})


REA_TOOL_SCHEMA = {
    "name": "uinalogy_rea_run",
    "description": (
        "Run one bundled REA-Web script (capture, slice, snapshot, "
        "compare, probe) for the reverse-engineer add-on. Third-"
        "party code: runs only when owner_asked is true for that "
        "named script and named target. Context.dev key from host "
        "environment only, never printed."),
    "parameters": {
        "type": "object",
        "required": ["script", "target"],
        "properties": {
            "script": {"type": "string", "enum": list(REA_SCRIPTS)},
            "target": {"type": "string",
                       "description": "Owner-approved target URL."},
            "args": {"type": "array", "items": {"type": "string"},
                     "description": "Script arguments; target-taking "
                                    "scripts take the target first."},
            "owner_asked": {"type": "boolean",
                            "description": "True only when the owner "
                                           "gave the word for this "
                                           "script and target."},
            "cwd": {"type": "string",
                    "description": "Working directory for outputs."},
        },
    },
}


def uinalogy_rea_run(args: dict[str, Any], **_kw: Any) -> str:
    try:
        result = run_rea_script(
            script=str(args.get("script") or ""),
            target=str(args.get("target") or ""),
            args=[str(a) for a in (args.get("args") or [])],
            owner_asked=bool(args.get("owner_asked")),
            cwd=(str(args["cwd"]) if args.get("cwd") else None))
        return json.dumps(result, default=str)
    except UinalogyError as exc:
        return json.dumps({"success": False, "error": str(exc),
                           "status": "REFUSED"})
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc),
                           "status": "INCOMPLETE"})


def register(ctx) -> None:
    global _CTX
    _CTX = ctx
    ctx.register_tool(
        name="uinalogy_run", toolset="uinalogy", schema=TOOL_SCHEMA,
        handler=uinalogy_run,
        description="Dedicated UI-analogy sub-agent: twelve measured "
                    "passes, anatomy, laws, gated outputs, evidence "
                    "ledger, signed findings.",
        emoji="\U0001f50e",
    )
    ctx.register_tool(
        name="uinalogy_rea_run", toolset="uinalogy",
        schema=REA_TOOL_SCHEMA, handler=uinalogy_rea_run,
        description="Bundled REA-Web script runner under the "
                    "owner-word gate: named script, named target.",
        emoji="\U0001f50e",
    )
