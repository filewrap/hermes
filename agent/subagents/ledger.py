"""Delegation ledger (V3 item 11): SAVE and SHOW lane outcomes, advise at spawn.

The ledger records what actually happened on each (provider, model) lane a
delegated child or nanobot ran on: completed, or failed with the classified
``failure_reason`` / ``failure_resets_at`` the child loop already stamps.
It never scores quality and never ranks models; a lane is only alive, dead,
or on probation, from evidence:

- Last outcome decides alive/dead. A completed run (or a failure the
  provider answered, e.g. context overflow) means the lane answered: alive.
  A provider-class failure (rate limit, billing, auth, overload, ...) is a
  death: dead until its reset time (rate-limit/billing ``failure_resets_at``
  when the provider declared one, else a per-reason window).
- History decides trust. Deaths decay with a one-hour half-life; a lane
  whose last outcome is alive but whose decayed death weight is still high
  (it died 150 times, then answered once) is on probation: one probe task
  first, not a full fan-out. A death whose reset/window has passed is also
  probation until a probe completes.
- The gate runs only at spawn (``delegate_task`` admission). It never kills
  or stops a running child and never restricts the owner's direct calls.
  An explicit model/provider named in the delegate call is the owner's
  force: it always spawns, after one evidence warning in the tool result.
- Alternatives come only from the owner's configured order (the route's /
  delegation fallback chain, then ``delegation.worker_models``). A paid or
  unmarked alternative is never silently chosen. When auto-fallback is off
  (``fallback.auto_fallback`` false, or an explicit empty delegation
  fallback chain) the gate invents no alternative: it stops the task,
  says wait/ask, and SUGGESTS a free, not-rate-limited lane from the
  last-used models. A suggestion is used only on the owner's yes, relayed
  by the parent agent from the tool result.

Storage is one profile-scoped JSON file beside ``last_used_route.json``
(same pattern, atomic write, corrupt/missing reads as empty). The durable
async-delegation ledger (``async_delegations`` in state.db) keeps delivery
state; this file keeps only lane outcome evidence, bounded to the newest
records. Nanobots, otherwise ephemeral, leave one minimal trace line here,
kept at most 48 hours: expired nanobot lines are pruned on read and on
write, and no nanobot transcript is ever saved.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

LEDGER_FILENAME = "delegation_ledger.json"
_MAX_RECORDS = 400
NANOBOT_TRACE_RETENTION_S = 48 * 3600.0
_DEATH_HALF_LIFE_S = 3600.0
_PROBATION_WEIGHT = 2.0

# Provider-class failures: the lane itself did not serve. Anything else
# (context overflow, content policy, format error, ...) means the provider
# answered and the request/task failed, which is alive evidence.
DEATH_REASONS = frozenset({
    "rate_limit", "upstream_rate_limit", "billing", "auth", "auth_permanent",
    "overloaded", "server_error", "timeout", "model_not_found",
    "model_entitlement", "upstream_blocked", "region_blocked",
    "provider_policy_blocked",
})

# How long a death keeps the lane dead when the provider declared no reset.
# Rate limits match the resumable AUTO_AT default (15 min); hard account
# failures (auth/billing/entitlement) decay slower. After the window the
# lane is on probation (one probe), never silently trusted again.
_DEAD_WINDOW_S = {
    "rate_limit": 900.0, "upstream_rate_limit": 900.0,
    "overloaded": 900.0, "server_error": 900.0, "timeout": 900.0,
    "billing": 3600.0, "auth": 3600.0, "auth_permanent": 3600.0,
    "model_not_found": 3600.0, "model_entitlement": 3600.0,
    "upstream_blocked": 3600.0, "region_blocked": 3600.0,
    "provider_policy_blocked": 3600.0,
}

_LOCK = threading.Lock()


def ledger_path(home: Path | str | None = None) -> Path:
    from hermes_constants import get_hermes_home

    return (Path(home) if home is not None else get_hermes_home()) / LEDGER_FILENAME


def _lane(provider: Any, model: Any) -> tuple[str, str]:
    return (str(provider or "").strip().lower(), str(model or "").strip())


def is_free_model(model: Any) -> bool:
    """Free-marked model id (``:free`` / ``-free`` / ``_free`` / ``free/``).

    Unmarked means paid-or-unknown: never silently chosen as an alternative
    and never suggested as the free option."""
    m = str(model or "").strip().lower()
    return m.endswith((":free", "-free", "_free")) or ":free/" in m or m.startswith("free/")


def _prune_expired_nanobot(records: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    """Drop nanobot trace lines older than 48 hours; subagent lane evidence stays."""
    cutoff = now - NANOBOT_TRACE_RETENTION_S
    return [r for r in records
            if r.get("kind") != "nanobot" or float(r.get("at") or 0) > cutoff]


def read_records(home: Path | str | None = None) -> list[dict[str, Any]]:
    """Saved outcome records, oldest first; missing/corrupt reads as empty.

    Expired nanobot traces (older than 48 hours) never read back; the next
    write removes them from the file itself."""
    try:
        data = json.loads(ledger_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("records") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    records = [r for r in rows if isinstance(r, dict) and r.get("provider") and r.get("model")]
    return _prune_expired_nanobot(records, time.time())


def record_outcome(provider: Any, model: Any, status: Any, *, failure_reason: Any = None,
                   failure_resets_at: Any = None, kind: str = "subagent",
                   home: Path | str | None = None, now: float | None = None) -> bool:
    """SAVE one lane outcome. Best-effort: a ledger write never fails a run.

    Only completed/failed outcomes are evidence; interrupted/cancelled runs
    say nothing about the lane and are not recorded."""
    provider_s, model_s = _lane(provider, model)
    status_s = str(status or "").strip().lower()
    if not provider_s or not model_s or status_s not in ("completed", "failed"):
        return False
    record: dict[str, Any] = {
        "provider": provider_s, "model": model_s, "status": status_s,
        "kind": kind if kind in ("subagent", "nanobot") else "subagent",
        "at": float(now if now is not None else time.time()),
    }
    if status_s == "failed" and isinstance(failure_reason, str) and failure_reason.strip():
        record["failure_reason"] = failure_reason.strip()
    if isinstance(failure_resets_at, (int, float)) and not isinstance(failure_resets_at, bool):
        record["failure_resets_at"] = float(failure_resets_at)
    try:
        with _LOCK:
            records = _prune_expired_nanobot(read_records(home), record["at"])
            records.append(record)
            from utils import atomic_json_write

            atomic_json_write(ledger_path(home), {"records": records[-_MAX_RECORDS:]})
    except Exception:
        logger.debug("delegation ledger write failed", exc_info=True)
        return False
    return True


@dataclass(frozen=True)
class LaneVerdict:
    """Admission evidence for one lane. ``state``: trusted | probation | dead."""

    provider: str
    model: str
    state: str
    last_status: str = ""
    last_reason: str = ""
    last_at: float = 0.0
    resets_at: float | None = None
    deaths_last_hour: int = 0
    death_weight: float = 0.0

    @property
    def lane(self) -> str:
        return f"{self.provider}/{self.model}"

    def evidence(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        parts = [f"lane {self.lane} is {self.state}"]
        if self.last_status:
            ago = max(0.0, now - self.last_at)
            when = f"{ago / 60:.0f} min ago" if ago >= 90 else f"{ago:.0f}s ago"
            detail = self.last_status + (f" ({self.last_reason})" if self.last_reason else "")
            parts.append(f"last outcome {detail}, {when}")
        if self.deaths_last_hour:
            parts.append(f"{self.deaths_last_hour} provider death(s) in the last hour")
        if self.state == "dead" and self.resets_at:
            wait = max(0.0, self.resets_at - now)
            parts.append(f"reset in {wait / 60:.0f} min" if wait >= 90 else f"reset in {wait:.0f}s")
        return "; ".join(parts)


def _is_death(record: dict[str, Any]) -> bool:
    return record.get("status") == "failed" and str(record.get("failure_reason") or "") in DEATH_REASONS


def verdict_for(records: Iterable[dict[str, Any]], provider: Any, model: Any,
                *, now: float | None = None) -> LaneVerdict:
    """Alive/dead from the last outcome, trust from decayed death history."""
    now = time.time() if now is None else now
    provider_s, model_s = _lane(provider, model)
    lane_records = [r for r in records if _lane(r.get("provider"), r.get("model")) == (provider_s, model_s)]
    if not lane_records:
        return LaneVerdict(provider_s, model_s, "trusted")
    deaths = [r for r in lane_records if _is_death(r)]
    weight = sum(0.5 ** (max(0.0, now - float(r.get("at") or 0)) / _DEATH_HALF_LIFE_S) for r in deaths)
    last = lane_records[-1]
    base = dict(
        provider=provider_s, model=model_s,
        last_status=str(last.get("status") or ""),
        last_reason=str(last.get("failure_reason") or ""),
        last_at=float(last.get("at") or 0),
        deaths_last_hour=sum(1 for r in deaths if now - float(r.get("at") or 0) <= 3600),
        death_weight=round(weight, 3),
    )
    if _is_death(last):
        reason = str(last.get("failure_reason") or "")
        declared = last.get("failure_resets_at")
        if reason in ("rate_limit", "upstream_rate_limit", "billing") and isinstance(declared, (int, float)):
            resets_at = float(declared)
        else:
            resets_at = float(last.get("at") or 0) + _DEAD_WINDOW_S.get(reason, 900.0)
        if now < resets_at:
            return LaneVerdict(state="dead", resets_at=resets_at, **base)
        # Reset/window passed: rate-limit evidence decays on the reset clock.
        # The lane earns trust back through one probe, not a fan-out.
        return LaneVerdict(state="probation", resets_at=resets_at, **base)
    if weight >= _PROBATION_WEIGHT:
        return LaneVerdict(state="probation", **base)
    return LaneVerdict(state="trusted", **base)


def suggest_free_lane(records: list[dict[str, Any]], *, exclude: tuple[str, str],
                      home: Path | str | None = None, now: float | None = None) -> Optional[tuple[str, str]]:
    """SUGGESTION only: newest last-used free lane that is not dead.

    Candidates are the lanes in the ledger (newest outcome first) plus the
    durable last-used route. Free-marked only, never the dead lane itself,
    never a lane whose own verdict is dead (incl. rate-limited)."""
    now = time.time() if now is None else now
    candidates: list[tuple[str, str]] = []
    for record in reversed(records):
        lane = _lane(record.get("provider"), record.get("model"))
        if lane not in candidates:
            candidates.append(lane)
    try:
        from agent.last_used_route import read_last_used_route

        last_used = read_last_used_route(home)
    except Exception:
        last_used = None
    if last_used and last_used not in candidates:
        candidates.append(last_used)
    for provider_s, model_s in candidates:
        if (provider_s, model_s) == exclude or not is_free_model(model_s):
            continue
        if verdict_for(records, provider_s, model_s, now=now).state != "dead":
            return provider_s, model_s
    return None


def show_summary(home: Path | str | None = None, *, now: float | None = None) -> list[dict[str, Any]]:
    """SHOW: one plain row per lane seen, newest activity first. No scores."""
    now = time.time() if now is None else now
    records = read_records(home)
    lanes: list[tuple[str, str]] = []
    for record in reversed(records):
        lane = _lane(record.get("provider"), record.get("model"))
        if lane not in lanes:
            lanes.append(lane)
    rows = []
    for provider_s, model_s in lanes:
        verdict = verdict_for(records, provider_s, model_s, now=now)
        row: dict[str, Any] = {
            "provider": provider_s, "model": model_s, "state": verdict.state,
            "last_outcome": verdict.last_status, "last_at": verdict.last_at,
            "deaths_last_hour": verdict.deaths_last_hour,
        }
        if verdict.last_reason:
            row["last_failure_reason"] = verdict.last_reason
        if verdict.state == "dead" and verdict.resets_at:
            row["resets_at"] = verdict.resets_at
        rows.append(row)
    return rows
