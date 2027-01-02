"""Critique dispatcher: level selection, crew, read-only allowlists, verdict.

Code plus config, not an agent. No budgets anywhere: an audit runs to
completion, and a failed or refused critic slice reports INCOMPLETE coverage,
never a pass. Critics get read-only toolsets only; there is no fallback to a
write-capable toolset when a spawn is refused.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import re
import time
from typing import Any, Callable, Optional

from .ledger import OPEN_STATUSES, FindingsLedger
from .prompts import build_context, build_goal
from .standards import (
    CATEGORIES, REGISTRY_VERSION, is_known_type, is_registry_standard, standards_for)

EXECUTABLE_LEVELS = (1, 2, 3, 4)

# Tools a critic must never hold. The allowlist is checked against this set in
# code, so a future slice edit cannot quietly hand a critic a write path.
WRITE_CAPABLE_TOOLS = frozenset({
    "write_file", "patch", "terminal", "process_manage", "execute_code",
    "browser_exec", "browser_cdp", "browser_dialog", "browser_vault",
    "delegate_task", "nanobot", "send_message", "cronjob_manage", "memory",
    "skill_manage", "image_generate",
})
WRITE_CAPABLE_TOOLSETS = frozenset({
    "terminal", "file", "browser", "code_execution", "delegation", "memory",
    "cronjob", "skills", "image_gen", "debugging",
})

_READONLY_TOOLS = ("read_file", "search_files", "web_search", "web_extract")

# Slice -> (toolsets handed to the spawner, exact tools those expose).
# nanobot_readonly is the existing read-only precedent in tools/toolsets.py.
SLICE_ALLOWLISTS: dict[str, dict[str, tuple[str, ...]]] = {
    "sanity": {"toolsets": ("nanobot_readonly",), "tools": _READONLY_TOOLS},
    "sequence_flow": {"toolsets": ("nanobot_readonly",), "tools": _READONLY_TOOLS},
    "visual_sequence": {"toolsets": ("nanobot_readonly", "vision"),
                        "tools": _READONLY_TOOLS + ("vision_analyze",)},
    "logic": {"toolsets": ("nanobot_readonly",), "tools": _READONLY_TOOLS},
    "spec_compliance": {"toolsets": ("nanobot_readonly",), "tools": _READONLY_TOOLS},
    "live_path_state": {"toolsets": ("nanobot_readonly",), "tools": _READONLY_TOOLS},
    "accuracy": {"toolsets": ("nanobot_readonly",), "tools": _READONLY_TOOLS},
    "requirement_fit": {"toolsets": ("nanobot_readonly",), "tools": _READONLY_TOOLS},
    "arrival": {"toolsets": ("nanobot_readonly", "vision"),
                "tools": _READONLY_TOOLS + ("vision_analyze",)},
    "scroll_spacing": {"toolsets": ("nanobot_readonly", "vision"),
                       "tools": _READONLY_TOOLS + ("vision_analyze",)},
    "markup_style_script": {"toolsets": ("nanobot_readonly",), "tools": _READONLY_TOOLS},
    "attack": {"toolsets": ("nanobot_readonly",), "tools": _READONLY_TOOLS},
    "devils_advocate": {"toolsets": ("nanobot_readonly",), "tools": _READONLY_TOOLS},
    "lead": {"toolsets": ("nanobot_readonly",), "tools": _READONLY_TOOLS},
    "dispute": {"toolsets": ("nanobot_readonly",), "tools": _READONLY_TOOLS},
}


def validate_allowlist(slice_name: str) -> dict[str, tuple[str, ...]]:
    entry = SLICE_ALLOWLISTS[slice_name]
    bad_tools = WRITE_CAPABLE_TOOLS & set(entry["tools"])
    bad_sets = WRITE_CAPABLE_TOOLSETS & set(entry["toolsets"])
    if bad_tools or bad_sets:
        raise ValueError(f"slice {slice_name} allowlist is not read-only: {bad_tools} {bad_sets}")
    return entry


# Crew per level and artifact type. Parent spawns the batch; Lead never spawns.
CREWS: dict[int, dict[str, tuple[str, ...]]] = {
    1: {"code": ("sanity",), "text": ("sanity",), "visual": ("sanity",), "generic": ("sanity",)},
    2: {"code": ("sequence_flow",), "text": ("sequence_flow",),
        "visual": ("visual_sequence",), "generic": ("sequence_flow",)},
    3: {"code": ("logic", "spec_compliance", "live_path_state"),
        "text": ("accuracy", "logic", "requirement_fit"),
        "visual": ("arrival", "scroll_spacing", "markup_style_script"),
        "generic": ("logic", "spec_compliance", "live_path_state")},
    # Level 4 coverage is never thinner than Level 3: the full specialist
    # crew runs, then attack + Devil's Advocate, then Lead, then dispute.
    4: {"code": ("logic", "spec_compliance", "live_path_state",
                 "attack", "devils_advocate"),
        "text": ("accuracy", "logic", "requirement_fit",
                 "attack", "devils_advocate"),
        "visual": ("arrival", "scroll_spacing", "markup_style_script",
                   "attack", "devils_advocate"),
        "generic": ("logic", "spec_compliance", "live_path_state",
                    "attack", "devils_advocate")},
}

# Deterministic risk triggers: any one forces Level 3 or above.
RISK_TRIGGERS = {
    "auth": 3, "payment": 3, "deletion": 3, "migration": 3,
    "deploy": 3, "public_surface": 3, "security_boundary": 3,
    "data_loss": 3, "irreversible": 4,
}


# Risk is derived from the artifact itself (file paths + content + url),
# never only from caller-supplied signals: a caller omitting "auth" does
# not lower the floor. Caller signals can only add triggers.
_RISK_PATTERNS = {
    "auth": r"\b(auth|login|logout|password|passwd|credential|session|token|permission|oauth)\b",
    "payment": r"\b(payment|billing|checkout|invoice|stripe|charge|refund|subscription)\b",
    "deletion": r"\b(delete|deletion|destroy|unlink|rmtree|drop\s+table|truncate)\b",
    "migration": r"\b(migration|migrate|alter\s+table|schema\s+change)\b",
    "deploy": r"\b(deploy|deployment|production|release\s+to)\b",
    "security_boundary": r"\b(security|encryption|secret|api[_-]?key|access\s+control)\b",
    "data_loss": r"\b(data\s+loss|overwrite|wipe)\b",
    "irreversible": r"\b(irreversible|permanent(ly)?\s+delete|drop\s+database|purge)\b",
}


def derive_signals(files=None, content_text: str = "", url: str = "") -> list[str]:
    """Deterministic risk triggers read off the artifact, not the caller."""
    haystack = "\n".join([*(files or []), content_text or ""]).lower()
    found = [name for name, pattern in _RISK_PATTERNS.items()
             if re.search(pattern, haystack)]
    if url:
        found.append("public_surface")
    return sorted(set(found))


def select_level(signals: Optional[list[str]] = None, requested_level: Optional[int] = None,
                 requested_by: str = "system", default_level: int = 2) -> dict[str, Any]:
    """Risk-based level selection. User force wins; builder cannot downgrade."""
    matched = [s for s in (signals or []) if s in RISK_TRIGGERS]
    risk_floor = max([RISK_TRIGGERS[s] for s in matched], default=1)
    if requested_level is not None and requested_by == "user":
        return {"level": requested_level, "risk_floor": risk_floor, "triggers": matched,
                "reason": f"user forced Level {requested_level}"}
    wanted = requested_level if requested_level is not None else default_level
    level = max(wanted, risk_floor)
    if level > wanted:
        reason = (f"risk triggers {matched} force Level {risk_floor}; "
                  f"{requested_by} request for Level {wanted} refused as a downgrade")
    elif matched:
        reason = f"risk triggers {matched}; Level {level} meets the floor"
    else:
        reason = f"no risk triggers; Level {level} selected"
    return {"level": level, "risk_floor": risk_floor, "triggers": matched, "reason": reason}


def build_manifest(*, artifact_hash: str = "", content: bytes = b"", build_id: str = "",
                   files: Optional[list[str]] = None, url: str = "", environment: str = "",
                   viewport: str = "", seed: str = "", cache_state: str = "",
                   device_profile: str = "", scroll_steps: Optional[list] = None,
                   timestamps: Optional[list] = None, spacing_measurements: Optional[list] = None,
                   evidence_bundle: Optional[list[str]] = None,
                   provenance: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """Frozen snapshot manifest. Provenance names who supplied each field."""
    if not artifact_hash and content:
        artifact_hash = hashlib.sha256(content).hexdigest()
    if not artifact_hash:
        raise ValueError("snapshot manifest requires an artifact hash or content to hash")
    # Critics receive the artifact content itself, not the hash alone.
    # Capped so manifest + standards + findings fit the lifecycle context
    # limit; the hash still covers the full content.
    content_text = content.decode("utf-8", "replace") if content else ""
    return {
        "artifact_hash": artifact_hash, "build_id": build_id, "files": files or [],
        "content_text": content_text[:12_000],
        "content_chars": len(content_text),
        "content_truncated": len(content_text) > 12_000,
        "derived_signals": derive_signals(files, content_text, url),
        "url": url, "environment": environment, "viewport": viewport, "seed": seed,
        "cache_state": cache_state, "captured_at": time.time(),
        "capture": {
            "viewport": viewport, "device_profile": device_profile,
            "cache_state": cache_state, "scroll_steps": scroll_steps or [],
            "timestamps": timestamps or [],
            "spacing_measurements": spacing_measurements or [],
            "evidence_bundle": evidence_bundle or [],
        },
        "provenance": provenance or {},
    }


# Visual sequence claims need the full capture protocol; without it those
# slices are unaudited and sequence findings are rejected, never guessed.
VISUAL_CAPTURE_FIELDS = ("viewport", "device_profile", "cache_state", "scroll_steps",
                         "timestamps", "spacing_measurements", "evidence_bundle")
SEQUENCE_SLICES = frozenset({"visual_sequence", "arrival", "scroll_spacing"})
SEQUENCE_CATEGORIES = frozenset({"sequence_flow", "spacing_rhythm"})


def visual_capture_missing(manifest: dict[str, Any]) -> list[str]:
    capture = manifest.get("capture") or {}
    return [f for f in VISUAL_CAPTURE_FIELDS if not capture.get(f)]


_REQUIRED_FINDING_KEYS = ("category", "severity", "anchor", "evidence", "standard",
                          "reference", "why", "fix", "proof")


def parse_critic_output(text: str) -> dict[str, Any]:
    """Parse one critic's JSON. Malformed output is an error, never empty findings."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        return {"error": f"malformed critic output: {exc}"}
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        return {"error": "malformed critic output: findings list missing"}
    checked = data.get("checked")
    if (not isinstance(checked, list) or not checked
            or any(not str(c).strip() for c in checked)):
        return {"error": "malformed critic output: checked must name what was checked"}
    for finding in data["findings"]:
        if not isinstance(finding, dict) or any(k not in finding for k in _REQUIRED_FINDING_KEYS):
            return {"error": "malformed critic output: finding missing required keys"}
        if finding["category"] not in CATEGORIES:
            return {"error": f"malformed critic output: unknown category {finding['category']!r}"}
        if str(finding["severity"]).lower() not in ("critical", "major", "minor"):
            return {"error": f"malformed critic output: bad severity {finding['severity']!r}"}
        for field in ("evidence", "reference", "why", "anchor", "fix", "proof"):
            if not str(finding.get(field) or "").strip():
                return {"error": f"malformed critic output: finding has empty {field}"}
        if not is_registry_standard(str(finding.get("standard") or "")):
            return {"error": "malformed critic output: standard "
                             f"{finding.get('standard')!r} not in registry v{REGISTRY_VERSION}"}
    dropped = data.get("dropped") or []
    if not isinstance(dropped, list) or any(not isinstance(d, dict) for d in dropped):
        return {"error": "malformed critic output: dropped must be a list of objects"}
    return {"findings": data["findings"], "checked": list(checked),
            "not_checked": list(data.get("not_checked") or []), "dropped": dropped}


def verdict_for(level: int, open_findings: list[dict], *, coverage_complete: bool,
                known_type: bool = True) -> str:
    if not coverage_complete:
        return "INCOMPLETE"
    severities = {f["severity"] for f in open_findings}
    if "critical" in severities:
        return "FAIL"
    if "major" in severities or not known_type:
        return "CONDITIONAL"
    if level >= 4:
        return "NO CRITICAL FOUND"  # Level 4 never approves; only the user overrides.
    return "PASS"


class SpawnRefused(RuntimeError):
    """The spawner refused or failed; the slice is unaudited, never passed."""


class LifecycleSpawner:
    """Spawn seam over PluginContext.subagent_lifecycle.

    Verified against agent/subagent_lifecycle.py: launch(request) with
    allowed_toolsets plus exact_toolsets=True and blocked_tools naming
    every write-capable tool (the one spawner contract both critique and
    uinalogy use), wait() with no timeout,
    result().summary. The lifecycle validator accepts a composite-expanded
    subset (read-only tools the parent already holds narrow, never broaden),
    and exact narrowing stops inherited MCP toolsets being appended, so a
    critic holds only the read-only allowlist. A refusal surfaces as
    SpawnRefused and an INCOMPLETE verdict; never a write-capable fallback.
    """

    def __init__(self, service: Any):
        self._service = service

    def spawn(self, goal: str, context: str, toolsets: tuple[str, ...]) -> str:
        from agent.subagent_lifecycle import SubagentLaunchRequest
        try:
            handle = self._service.launch(SubagentLaunchRequest(
                goal=goal, context=context, role="leaf", allowed_toolsets=tuple(toolsets),
                exact_toolsets=True,
                blocked_tools=tuple(sorted(WRITE_CAPABLE_TOOLS))))
            self._service.wait(handle)  # no timeout: no budgets
            result = self._service.result(handle)
        except Exception as exc:
            raise SpawnRefused(str(exc)) from exc
        if not result.ready or result.summary is None:
            raise SpawnRefused(f"critic did not complete: {result.error_classification}")
        return result.summary


def _spawn_slice(spawner: Any, slice_name: str, goal: str, context: str) -> dict[str, Any]:
    """One critic spawn; refusal or malformed output is unaudited, never empty."""
    allowlist = validate_allowlist(slice_name)
    try:
        raw = spawner.spawn(goal, context, allowlist["toolsets"])
    except Exception as exc:
        return {"slice": slice_name, "error": str(exc)}
    parsed = parse_critic_output(raw)
    if "error" in parsed:
        return {"slice": slice_name, "error": parsed["error"]}
    return {"slice": slice_name, **parsed}


def _context_for(ledger: FindingsLedger, artifact_hash: str, manifest: dict,
                 standards: list[dict], report: dict, extra: Optional[dict] = None,
                 purpose: str = "") -> str:
    open_findings = ledger.list_findings(artifact_hash, OPEN_STATUSES)
    context = build_context(manifest, standards, open_findings, extra, purpose=purpose)
    while len(context) > 32_000 and open_findings:  # lifecycle context limit, a core mechanic
        open_findings = open_findings[1:]
        context = build_context(manifest, standards, open_findings, extra, purpose=purpose)
        report["not_checked"].append("oldest open ledger findings trimmed to lifecycle context limit")
    if len(context) > 32_000 and manifest.get("content_text"):
        trimmed = {**manifest, "content_text": manifest["content_text"][:4_000],
                   "content_truncated": True}
        context = build_context(trimmed, standards, open_findings, extra, purpose=purpose)
        report["not_checked"].append("artifact content trimmed to lifecycle context limit")
    return context


def _apply_result(ledger: FindingsLedger, artifact_hash: str, result: dict, report: dict,
                  *, iteration: int, baseline: bool, visual_bundle: bool) -> None:
    slice_name = result["slice"]
    if "error" in result:
        report["unaudited_slices"].append(slice_name)
        report["not_checked"].append(f"slice {slice_name} unaudited: {result['error']}")
        return
    report["checked"].extend(result["checked"])
    report["not_checked"].extend(result["not_checked"])
    for finding in result["findings"]:
        if not visual_bundle and finding["category"] in SEQUENCE_CATEGORIES:
            report["unaudited_slices"].append(slice_name)
            report["not_checked"].append(
                f"sequence finding from {slice_name} rejected: no capture evidence bundle")
            continue
        ledger.upsert_finding(artifact_hash, {**finding, "found_by": slice_name},
                              iteration=iteration, baseline=baseline)
    for drop in result.get("dropped") or []:
        _apply_drop(ledger, artifact_hash, drop, report)


def _apply_drop(ledger: FindingsLedger, artifact_hash: str, drop: dict, report: dict) -> None:
    """Lead/dispute drop: row stays in the ledger with its reason."""
    from .ledger import LedgerError, fingerprint
    try:
        fp = fingerprint(str(drop["category"]), str(drop["anchor"]), str(drop["standard"]))
        row = ledger.get(artifact_hash, fp)
        ledger.drop(row["id"], reason=str(drop.get("reason") or ""),
                    refuting_evidence=str(drop.get("refuting_evidence") or ""))
        report.setdefault("dropped", []).append(
            {"fingerprint": fp, "reason": str(drop.get("reason") or "")})
    except (KeyError, LedgerError) as exc:
        report["not_checked"].append(f"drop refused, finding stays open: {exc}")


def run_audit(*, ledger: FindingsLedger, spawner: Any, artifact_type: str, purpose: str,
              manifest: dict[str, Any], signals: Optional[list[str]] = None,
              requested_level: Optional[int] = None, requested_by: str = "system",
              iteration: int = 1, user_override: Optional[dict] = None) -> dict[str, Any]:
    """Run one audit iteration and return the report. State writes go to the ledger.

    Levels 3-4 spawn their crew as one parallel batch from here (the parent);
    the Lead Critic is spawned after, by the parent, and never spawns itself.
    Level 4 then disputes open critical/major findings sequentially.
    """
    from concurrent.futures import ThreadPoolExecutor
    derived = sorted(set(manifest.get("derived_signals") or []) | set(derive_signals(
        manifest.get("files"), manifest.get("content_text") or "",
        manifest.get("url") or "")))
    selection = select_level(sorted(set(signals or []) | set(derived)),
                             requested_level, requested_by)
    selection["derived_signals"] = derived
    level = selection["level"]
    artifact_hash = manifest["artifact_hash"]
    baseline = ledger.is_baseline(artifact_hash)
    crew = CREWS[level].get(artifact_type, CREWS[level]["generic"])
    missing_capture = visual_capture_missing(manifest) if artifact_type == "visual" else []
    visual_bundle = not missing_capture
    report: dict[str, Any] = {
        "level": level, "selection": selection, "artifact_type": artifact_type,
        "purpose": purpose, "manifest": manifest, "baseline": baseline,
        "registry_version": REGISTRY_VERSION, "checked": [], "not_checked": [],
        "exposed_tools": {}, "unaudited_slices": [], "dropped": [],
    }
    standards = standards_for(artifact_type)
    runnable = []
    for slice_name in crew:
        report["exposed_tools"][slice_name] = list(validate_allowlist(slice_name)["tools"])
        if slice_name in SEQUENCE_SLICES and missing_capture:
            report["unaudited_slices"].append(slice_name)
            report["not_checked"].append(
                f"slice {slice_name} unaudited: capture protocol missing {missing_capture}")
        else:
            runnable.append(slice_name)

    # Contexts are built on the parent thread (ledger reads, report notes);
    # worker threads only spawn. Each worker runs inside a copy of the
    # parent context so ContextVar bindings (active subagent parent,
    # profile scope) reach the lifecycle launch -- a bare
    # ThreadPoolExecutor.map loses them and the spawn fails closed or,
    # worse, resolves the wrong parent.
    contexts = {name: _context_for(ledger, artifact_hash, manifest, standards,
                                   report, purpose=purpose) for name in runnable}

    def one(slice_name: str) -> dict[str, Any]:
        return _spawn_slice(spawner, slice_name,
                            build_goal(level, slice_name, artifact_type),
                            contexts[slice_name])

    if len(runnable) == 1:
        results = [one(runnable[0])]
    elif runnable:  # parallel crew batch from the parent
        with ThreadPoolExecutor(max_workers=len(runnable)) as pool:
            futures = [pool.submit(contextvars.copy_context().run, one, name)
                       for name in runnable]
            results = [future.result() for future in futures]
    else:
        results = []
    for result in results:  # apply in crew order, deterministic ledger writes
        _apply_result(ledger, artifact_hash, result, report,
                      iteration=iteration, baseline=baseline, visual_bundle=visual_bundle)

    if level >= 3 and not report["unaudited_slices"]:
        report["exposed_tools"]["lead"] = list(validate_allowlist("lead")["tools"])
        raw = [{"slice": r["slice"], "findings": r.get("findings", [])} for r in results]
        context = _context_for(ledger, artifact_hash, manifest, standards, report,
                               {"specialist_findings_untrusted_data": raw},
                               purpose=purpose)
        lead = _spawn_slice(spawner, "lead", build_goal(level, "lead", artifact_type), context)
        _apply_result(ledger, artifact_hash, lead, report,
                      iteration=iteration, baseline=baseline, visual_bundle=visual_bundle)

    if level >= 4 and not report["unaudited_slices"]:
        report["exposed_tools"]["dispute"] = list(validate_allowlist("dispute")["tools"])
        disputed = [f for f in ledger.list_findings(artifact_hash, OPEN_STATUSES)
                    if f["severity"] in ("critical", "major")]
        for finding in disputed:  # sequential dispute wave, critical/major only
            context = _context_for(ledger, artifact_hash, manifest, standards, report,
                                   {"disputed_finding_untrusted_data": finding},
                                   purpose=purpose)
            result = _spawn_slice(spawner, "dispute",
                                  build_goal(level, "dispute", artifact_type), context)
            _apply_result(ledger, artifact_hash, result, report,
                          iteration=iteration, baseline=baseline, visual_bundle=visual_bundle)

    open_findings = ledger.list_findings(artifact_hash, OPEN_STATUSES)
    report["open_findings"] = open_findings
    if not report["checked"]:
        report["not_checked"].append("no slice reported anything checked")
    report["verdict"] = verdict_for(
        level, open_findings,
        coverage_complete=not report["unaudited_slices"] and bool(report["checked"]),
        known_type=is_known_type(artifact_type))
    if user_override is not None:
        # Recorded, never rewrites the verdict. Ledger refuses non-user actors.
        report["override"] = ledger.record_override(
            artifact_hash, level, actor=str(user_override.get("actor") or ""),
            reason=str(user_override.get("reason") or ""))
    ledger.record_audit(artifact_hash, level, report["verdict"], baseline)
    return report
