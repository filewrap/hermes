"""Run-owned regression learning from real local browser measurements.

Only the tool's own browser receipt may produce an observation. A model cannot
mark a journey fixed or replay arbitrary instructions. A failing journey is
learned only after the same checks pass on a different build in a separate run
of the isolated browser. This history never enters a global model prompt.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import rehearsal, store

_DIGEST = re.compile(r"[a-f0-9]{64}")
_TEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")


def _key(values) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _owner(record) -> str:
    return _key([str(Path(record.home).resolve()), record.chat_id, record.user_id,
                 record.thread_id, record.run_id, str(Path(record.project_dir).resolve())])


def _stable_steps(raw) -> list[dict[str, str]]:
    steps = rehearsal.validate_journey(raw)
    if any(s["test_id"] and not _TEST_ID.fullmatch(s["test_id"]) for s in steps):
        raise ValueError("Replay uses stable local data-testid values.")
    return steps


def _valid_digest(value) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _measured_sweep(viewports, steps, status) -> bool:
    # A complete sweep must use the fixed viewports and run the same actions
    # in the same order. A failing viewport may stop at its first failure.
    if not isinstance(viewports, list) or len(viewports) != len(rehearsal.WIDTHS):
        return False
    failed = False
    for width, view in zip(rehearsal.WIDTHS, viewports, strict=True):
        if not isinstance(view, dict) or view.get("width") != width:
            return False
        result = view.get("status")
        events, findings, metrics = (view.get(key) for key in ("steps", "findings", "metrics"))
        if (result not in {"passed", "failed"} or not isinstance(events, list)
                or not 0 < len(events) <= len(steps) or not isinstance(findings, list)
                or not isinstance(metrics, dict)
                or type(metrics.get("content_width")) is not int
                or type(metrics.get("viewport")) is not int):
            return False
        for index, event in enumerate(events):
            if (not isinstance(event, dict) or event.get("index") != index
                    or any(event.get(k) != v for k, v in steps[index].items())
                    or event.get("result") not in {"passed", "failed"}):
                return False
            if event["result"] == "failed" and (result != "failed" or index != len(events) - 1):
                return False
        if result == "passed":
            if (len(events) != len(steps) or findings
                    or metrics["content_width"] > metrics["viewport"] + 1):
                return False
        else:
            if not findings:
                return False
            failed = True
    return failed == (status == "failed")


def observation(record, receipt) -> dict | None:
    """Normalize a fresh browser receipt. No record on partial or unavailable evidence."""
    status, build = receipt.get("status"), receipt.get("build_id")
    name, views = receipt.get("journey"), receipt.get("viewports")
    if (receipt.get("run_id") != record.run_id or status not in {"passed", "failed"}
            or not _valid_digest(build) or not isinstance(name, str) or not name.strip()):
        return None
    try:
        steps = _stable_steps(receipt.get("steps"))
    except ValueError:
        return None
    if not _measured_sweep(views, steps, status):
        return None
    return {"project": _owner(record), "build": build, "journey": name.strip(),
            "steps": steps, "outcome": status, "case_id": _key(steps)}


def cases(record) -> dict[str, dict]:
    """Derive a deduplicated library from this run's private audit sidecar."""
    project = _owner(record)
    known = {}
    for entry in store.read_audit(record):
        item = entry.get("regression_observation")
        if (entry.get("event"), entry.get("run_id")) != ("designer_rehearsal", record.run_id):
            continue
        if not isinstance(item, dict) or item.get("project") != project or not _valid_digest(item.get("build")):
            continue
        try:
            steps = _stable_steps(item.get("steps"))
        except ValueError:
            continue
        case_id = _key(steps)
        if case_id != item.get("case_id") or not isinstance(item.get("journey"), str):
            continue
        case = known.get(case_id)
        if item.get("outcome") == "failed":
            case = case or {"case_id": case_id, "journey": item["journey"], "steps": steps}
            known[case_id] = case
            case.update(status="awaiting_changed_build_recheck", last_failed_build=item["build"])
        elif (item.get("outcome") == "passed" and case is not None
              and item["build"] != case["last_failed_build"]):
            case.update(status="verified", last_verified_build=item["build"])
    return known


def summary(known: dict[str, dict]) -> list[dict]:
    return [{k: v for k, v in case.items() if k != "steps"} for case in known.values()]


def replay(known: dict[str, dict], case_id: str) -> tuple[str, list[dict]]:
    if not _valid_digest(case_id) or case_id not in known:
        raise ValueError("No recorded journey with this ID in the current run.")
    case = known[case_id]
    return case["journey"], _stable_steps(case["steps"])
