"""Evidence-driven fix -> re-judge loop, without a mandatory retry count.

Only strictly improving, comparable verdicts can trigger another attempt.
Cancellation, missing evidence, a new blocker, and no progress stop work
with unresolved issues preserved.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from . import boundaries, machine
from . import store
from .types import DEFAULT_BUDGETS, Budgets, Finding, RunRecord, Verdict

logger = logging.getLogger(__name__)

__all__ = ["run_fix_loop"]

_FIXABLE = ("blocker", "defect", "change")
_SEVERITY_ORDER = {"blocker": 0, "defect": 1, "change": 2}


def _as_verdicts(value: Any) -> list[Verdict]:
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    out = []
    for item in items:
        if isinstance(item, Verdict):
            out.append(item)
        elif isinstance(item, dict):
            try:
                out.append(Verdict.from_dict(item))
            except (KeyError, TypeError, ValueError):
                continue
    return out


def _issue_key(finding: Finding) -> str:
    return f"{finding.rule_id}@{finding.location}"


def _open_findings(verdicts: list[Verdict]) -> list[Finding]:
    found = []
    for verdict in verdicts:
        found.extend(f for f in verdict.findings if f.status == "open")
    found.sort(key=lambda f: (_SEVERITY_ORDER.get(f.severity, 3),
                              f.rule_id, f.location))
    return found


def _new_blockers(before: list[Finding], after: list[Verdict]) -> list[Finding]:
    before_keys = {_issue_key(f) for f in before}
    fresh = []
    for verdict in after:
        for finding in verdict.findings:
            if (finding.severity == "blocker" and finding.status == "open"
                    and _issue_key(finding) not in before_keys):
                fresh.append(finding)
    return fresh


def _still_open(after: list[Verdict], finding: Finding) -> bool:
    key = _issue_key(finding)
    return any(_issue_key(f) == key and f.status == "open"
               for v in after for f in v.findings)


def _best_version(record: RunRecord, open_count: int, open_blockers: int) -> dict[str, Any]:
    return {"run_id": record.run_id, "stage": record.stage,
            "open_findings": open_count, "open_blockers": open_blockers,
            "completed_stages": list(record.completed_stages)}


def _is_better(candidate: dict[str, Any], best: Optional[dict[str, Any]]) -> bool:
    if best is None:
        return True
    return (candidate["open_blockers"], candidate["open_findings"]) < (
        best["open_blockers"], best["open_findings"])


def _fix_changed(result: Any) -> bool:
    if isinstance(result, bool):
        return result
    if isinstance(result, dict):
        return bool(result.get("changed", result.get("files_changed")))
    return False


def _grade(findings: list[Finding]) -> tuple[int, ...]:
    # A strictly decreasing tuple of nonnegative counts cannot loop forever.
    return tuple(sum(f.severity == severity for f in findings) for severity in _FIXABLE)


def _is_running(record: RunRecord) -> bool:
    current = store.load_run(record.home, record.run_id)
    return record.status == "running" and current is not None and current.status == "running"


def _comparable(before: Verdict | None, after: Verdict, finding: Finding) -> bool:
    if (after.unjudged or finding.rule_id in after.unchecked
            or (not after.passed and not after.findings)):
        return False
    # A judge that previously evaluated other rules cannot make them
    # disappear by leaving them unchecked on a subsequent attempt.
    if before is not None and set(after.unchecked) - set(before.unchecked):
        return False
    checked = after.measured.get("checked_rules")
    if not isinstance(checked, (list, tuple)) or not all(isinstance(rule, str) for rule in checked):
        return False
    if after.judger == finding.judger and finding.rule_id not in checked:
        return False
    previously_checked = before.measured.get("checked_rules") if before is not None else None
    return set(previously_checked or ()) <= set(checked)


def _preview_digest(record: RunRecord) -> str | None:
    from . import rehearsal

    current = store.load_run(record.home, record.run_id)
    if current is None or current.status != "running":
        return None
    try:
        return rehearsal.public_build(current)[2]
    except (rehearsal.Unavailable, OSError, ValueError, TypeError):
        return None


def run_fix_loop(
    record: RunRecord,
    verdicts: list[Verdict | dict[str, Any]],
    fix_fn: Callable[[RunRecord, dict[str, Any]], Any],
    *,
    rejudge_fn: Callable[[RunRecord, dict[str, Any]], Any],
    budgets: Budgets = DEFAULT_BUDGETS,
) -> dict[str, Any]:
    """Attempt a fix, continue only with evidence of actual progress.

    Only trusted executor callers may supply an explicit attempt policy.
    The owner or provider can still stop the enclosing run.
    """
    current = {v.judger: v for v in _as_verdicts(verdicts)}
    issues = [f for f in _open_findings(list(current.values())) if f.severity in _FIXABLE]
    fixed: list[dict[str, Any]] = []
    parked: list[dict[str, Any]] = []
    best: Optional[dict[str, Any]] = None
    halted: Optional[str] = None

    for finding in issues:
        if halted is not None:
            parked.append({**finding.to_dict(), "status": "parked"})
            continue
        key = _issue_key(finding)
        open_before = _open_findings(list(current.values()))
        if not _still_open(list(current.values()), finding):
            fixed.append({**finding.to_dict(), "status": "fixed"})
            continue

        while True:
            if not _is_running(record):
                halted = "cancelled"
                break
            try:
                used = boundaries.check_fix_loop_cap(record, key, budgets=budgets)
            except boundaries.BoundaryViolation:
                halted = "configured_fix_limit"
                break
            # A declared browser build gives a stronger progress proof than the
            # model's "changed" flag. Refuse an attempt against stale or missing bytes.
            preview_required = isinstance(record.stage_data.get("build"), dict) and (
                "preview_assets" in record.stage_data["build"]
            )
            before_build = _preview_digest(record) if preview_required else None
            if preview_required and before_build is None:
                halted = "missing_build_evidence"
                break
            record.fix_attempts[key] = used + 1
            store.save_run(record)
            try:
                changed = _fix_changed(fix_fn(record, finding.to_dict()))
            except Exception:
                logger.exception("web-designer fix failed for %s", key)
                store.append_audit(record, "fix_failed", {"issue": key})
                halted = "fix_failed"
                break
            if not _is_running(record):
                halted = "cancelled"
                break
            after_build = _preview_digest(record) if preview_required else None
            if preview_required and (after_build is None or after_build == before_build):
                halted = "missing_build_evidence" if after_build is None else "unchanged_build_evidence"
                break
            try:
                new_verdicts = _as_verdicts(rejudge_fn(record, finding.to_dict()))
            except Exception:
                logger.exception("web-designer re-judge failed for %s", key)
                store.append_audit(record, "rejudge_failed", {"issue": key})
                halted = "rejudge_failed"
                break
            if not _is_running(record):
                halted = "cancelled"
                break
            if preview_required and _preview_digest(record) != after_build:
                halted = "build_changed_during_rejudge"
                break
            updates = {v.judger: v for v in new_verdicts}
            if (finding.judger not in updates or any(
                    not _comparable(current.get(v.judger), v, finding)
                    for v in updates.values())):
                halted = "insufficient_rejudge_evidence"
                break

            merged = {**current, **updates}
            after = list(merged.values())
            fresh_blockers = _new_blockers(open_before, after)
            if fresh_blockers:
                last_good = record.completed_stages[-1] if record.completed_stages else None
                if last_good is not None and last_good != "fix_loop":
                    machine.rollback(record, last_good)
                store.append_audit(record, "fix_rollback",
                                   {"issue": key, "new_blockers": len(fresh_blockers)})
                halted = "regression"
                break
            open_after = _open_findings(after)
            progressed = changed and _grade(open_after) < _grade(open_before)
            boundaries.check_no_progress(record, progressed)
            if not progressed:
                halted = "no_progress"
                break

            candidate = _best_version(record, len(open_after),
                                      sum(1 for f in open_after if f.severity == "blocker"))
            if _is_better(candidate, best):
                best = candidate
            current = merged
            if not _still_open(after, finding):
                fixed.append({**finding.to_dict(), "status": "fixed"})
                break
            open_before = open_after

        if halted is not None:
            parked.append({**finding.to_dict(), "status": "parked"})
            store.append_audit(record, "fix_loop_halted",
                               {"reason": halted, "issue": key,
                                "attempts": record.fix_attempts.get(key, 0)})

    if best is None:
        open_now = _open_findings(list(current.values()))
        best = _best_version(record, len(open_now),
                             sum(1 for f in open_now if f.severity == "blocker"))
    result: dict[str, Any] = {
        "escalated": parked,
        "best_version": best,
        "fixed": fixed,
        "parked": parked,
    }
    if halted is not None:
        result["halted"] = halted
    return result
