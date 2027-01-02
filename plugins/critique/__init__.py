"""critique plugin: configurable 4-level critique audit for Hermes.

General plugin, not a delegation backend. Registers one tool, critique_run,
and one user slash command, /critique (force-level, ignore, resolve,
mark-fixed, list) -- the user-only surfaces live on the command, never on
the model tool, so the builder cannot fake user authority. Critics spawn
read-only through PluginContext.subagent_lifecycle with the one spawner
contract (allowed_toolsets + exact_toolsets + blocked_tools); findings
persist in the mandatory ledger under plugin-data. All four levels
execute: specialist crews spawn as a parallel batch from the parent, Lead
synthesis at Levels 3-4, dispute wave at Level 4. No budgets anywhere.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Optional

from .dispatcher import LifecycleSpawner, build_manifest, run_audit
from .ledger import FindingsLedger, LedgerError

_CTX: Any = None

TOOL_SCHEMA = {
    "name": "critique_run",
    "description": (
        "Run a critique audit on a frozen artifact snapshot. Read-only specialist "
        "critics raise dropped facts and ignored bugs with evidence, standard, "
        "reference, why, fix, and proof. Findings persist in a ledger; verdict is "
        "by severity. All four levels execute; risk signals (auth, payment, deletion, "
        "migration, deploy, public surface) force Level 3+ selection."
    ),
    "parameters": {
        "type": "object",
        "required": ["artifact_type", "purpose"],
        "properties": {
            "artifact_type": {"type": "string", "enum": ["code", "text", "visual", "generic"]},
            "purpose": {"type": "string"},
            "artifact_hash": {"type": "string"},
            "content_text": {"type": "string"},
            "build_id": {"type": "string"},
            "files": {"type": "array", "items": {"type": "string"}},
            "url": {"type": "string"},
            "environment": {"type": "string"},
            "viewport": {"type": "string"},
            "seed": {"type": "string"},
            "cache_state": {"type": "string"},
            "device_profile": {"type": "string"},
            "scroll_steps": {"type": "array", "items": {"type": "object"}},
            "timestamps": {"type": "array", "items": {"type": "number"}},
            "spacing_measurements": {"type": "array", "items": {"type": "object"}},
            "evidence_bundle": {"type": "array", "items": {"type": "string"}},
            "signals": {"type": "array", "items": {"type": "string"}},
            "requested_level": {"type": "integer", "minimum": 1, "maximum": 4},
            "iteration": {"type": "integer", "minimum": 1},
        },
    },
}


def _make_ledger() -> FindingsLedger:
    return FindingsLedger()  # plugin_db("critique", "findings.db") under plugin-data


def _make_spawner() -> LifecycleSpawner:
    if _CTX is None:
        raise RuntimeError("critique plugin not registered")
    return LifecycleSpawner(_CTX.subagent_lifecycle)


def critique_run(args: dict[str, Any], **_kw: Any) -> str:
    """Tool handler. Model-supplied level requests count as builder requests:
    they can raise the level, never downgrade below the risk floor. Only the
    user forces a level, through surfaces outside this tool."""
    try:
        content_text = str(args.get("content_text") or "")
        files = list(args.get("files") or [])
        if not content_text and files:
            # Critics judge the artifact itself: read the named files
            # (bounded) instead of handing critics a hash and file names.
            parts = []
            for name in files:
                try:
                    text = Path(str(name)).read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    text = f"<unreadable: {exc}>"
                parts.append(f"--- {name} ---\n{text[:6_000]}")
            content_text = "\n".join(parts)[:24_000]
        manifest = build_manifest(
            artifact_hash=str(args.get("artifact_hash") or ""),
            content=content_text.encode(),
            build_id=str(args.get("build_id") or ""),
            files=files,
            url=str(args.get("url") or ""),
            environment=str(args.get("environment") or ""),
            viewport=str(args.get("viewport") or ""),
            seed=str(args.get("seed") or ""),
            cache_state=str(args.get("cache_state") or ""),
            device_profile=str(args.get("device_profile") or ""),
            scroll_steps=list(args.get("scroll_steps") or []),
            timestamps=list(args.get("timestamps") or []),
            spacing_measurements=list(args.get("spacing_measurements") or []),
            evidence_bundle=list(args.get("evidence_bundle") or []),
            provenance={"purpose": "caller", "artifact": "caller"},
        )
        requested = args.get("requested_level")
        ledger = _make_ledger()
        forced = ledger.pop_forced_level()  # /critique force-level, user-only
        if forced is not None:
            requested, requested_by = forced, "user"
        else:
            requested_by = "builder" if requested is not None else "system"
        try:
            report = run_audit(
                ledger=ledger, spawner=_make_spawner(),
                artifact_type=str(args.get("artifact_type") or "generic"),
                purpose=str(args.get("purpose") or ""), manifest=manifest,
                signals=list(args.get("signals") or []),
                requested_level=int(requested) if requested is not None else None,
                requested_by=requested_by,
                iteration=int(args.get("iteration") or 1),
            )
        finally:
            ledger.close()
        return json.dumps({"success": True, "report": report}, default=str)
    except Exception as exc:
        return json.dumps({"success": False, "error": str(exc), "verdict": "INCOMPLETE"})


_COMMAND_HELP = """Usage: /critique <subcommand>
  force-level <1-4>                 force the level of the next audit (user only)
  list                              recent findings with ids
  ignore <id> <days> <reason...>    ignore a finding until expiry (user only)
  mark-fixed <id>                   mark fixed, pending recheck
  resolve <id> <proof...>           resolve on recheck proof
"""


def critique_command(raw_args: str) -> str:
    """User slash-command surface. The model cannot invoke slash commands,
    so ignore/force-level authority here is genuinely the user's."""
    argv = str(raw_args or "").strip().split()
    if not argv or argv[0] in ("help", "-h", "--help"):
        return _COMMAND_HELP
    ledger = _make_ledger()
    try:
        cmd, rest = argv[0], argv[1:]
        if cmd == "force-level" and len(rest) == 1:
            level = ledger.set_forced_level(int(rest[0]), actor="user")
            return f"Next critique audit forced to Level {level} (user)."
        if cmd == "list":
            rows = ledger.list_all_findings()
            if not rows:
                return "No critique findings recorded."
            return "\n".join(
                f"#{r['id']} [{r['status']}] {r['severity']} {r['category']} "
                f"{r['standard']}" for r in rows)
        if cmd == "ignore" and len(rest) >= 3:
            row = ledger.ignore(int(rest[0]), actor="user",
                                reason=" ".join(rest[2:]),
                                expiry=time.time() + float(rest[1]) * 86_400)
            return f"Finding #{row['id']} IGNORED until expiry (user)."
        if cmd == "mark-fixed" and len(rest) == 1:
            row = ledger.mark_fixed_pending_verify(int(rest[0]))
            return f"Finding #{row['id']} FIXED_PENDING_VERIFY."
        if cmd == "resolve" and len(rest) >= 2:
            row = ledger.resolve(int(rest[0]), " ".join(rest[1:]))
            return f"Finding #{row['id']} RESOLVED."
        return _COMMAND_HELP
    except (LedgerError, ValueError) as exc:
        return f"critique: {exc}"
    finally:
        # Tests inject a shared ledger via _make_ledger; closing is the
        # production path. A closed in-memory ledger would break the
        # caller's next command, so only close file-backed ledgers.
        if getattr(ledger, "_file_backed", True):
            ledger.close()


def register(ctx) -> None:
    global _CTX
    _CTX = ctx
    ctx.register_tool(
        name="critique_run", toolset="critique", schema=TOOL_SCHEMA,
        handler=critique_run,
        description="Run a read-only critique audit with a persistent findings ledger.",
        emoji="\U0001f50d",
    )
    register_command = getattr(ctx, "register_command", None)
    if register_command is not None:
        register_command(
            "critique", handler=critique_command,
            description="Critique audit user controls: force-level, list, "
                        "ignore, mark-fixed, resolve.",
            args_hint="<force-level|list|ignore|mark-fixed|resolve> ...")
