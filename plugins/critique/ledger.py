"""Findings Ledger: mandatory critique state, SQLite via plugin storage.

State is not optional. Every audit writes findings here first and reports
from here, so a finding survives the session, dedupes across iterations, and
closes only on recheck proof. Evidence is untrusted data: secret-redacted
before storage, never executed as instruction by later audits.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

from .standards import CATEGORIES, REGISTRY_VERSION, SEVERITIES, is_registry_standard

STATUSES = ("OPEN", "FIXED_PENDING_VERIFY", "RESOLVED", "REOPENED", "IGNORED", "DROPPED")
OPEN_STATUSES = ("OPEN", "FIXED_PENDING_VERIFY", "REOPENED")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_hash TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    found_by TEXT NOT NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    evidence TEXT NOT NULL,
    standard TEXT NOT NULL,
    registry_version INTEGER NOT NULL,
    reference TEXT NOT NULL DEFAULT '',
    why TEXT NOT NULL DEFAULT '',
    fix TEXT NOT NULL DEFAULT '',
    proof TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'OPEN',
    baseline INTEGER NOT NULL DEFAULT 0,
    first_iteration INTEGER NOT NULL,
    last_iteration INTEGER NOT NULL,
    ignored_by TEXT,
    ignore_reason TEXT,
    ignore_expiry REAL,
    drop_reason TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(artifact_hash, fingerprint)
);
CREATE TABLE IF NOT EXISTS overrides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_hash TEXT NOT NULL,
    level INTEGER NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS controls (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_hash TEXT NOT NULL,
    level INTEGER NOT NULL,
    verdict TEXT NOT NULL,
    baseline INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
"""


class LedgerError(ValueError):
    """A ledger transition or write the rules refuse."""


def redact_evidence(text: str) -> str:
    """Secret-redact evidence before storage, forced regardless of config."""
    try:
        from agent.redact import redact_sensitive_text
        return redact_sensitive_text(str(text), force=True, redact_url_credentials=True)
    except Exception:
        # Standalone use outside Hermes: conservative local patterns.
        out = re.sub(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*\S+", r"\1=<redacted>", str(text))
        return re.sub(r"\b(sk|ghp|github_pat|xox[bap])[-_][A-Za-z0-9_\-]{8,}\b", "<redacted>", out)


def normalize_anchor(anchor: str) -> str:
    """Stable anchor: lowercase, whitespace and punctuation collapsed.

    Anchors name content identity (element id, code symbol, heading), not a
    line number, so a finding keeps its fingerprint when lines move.
    """
    return re.sub(r"[^a-z0-9]+", "-", str(anchor).lower()).strip("-")


def fingerprint(category: str, anchor: str, standard: str) -> str:
    if category not in CATEGORIES:
        raise LedgerError(f"unknown category {category!r}; controlled vocabulary only")
    raw = f"{category}|{normalize_anchor(anchor)}|{standard}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


_SEVERITY_RANK = {"minor": 1, "major": 2, "critical": 3}


def validate_finding(finding: dict[str, Any]) -> None:
    """A finding without evidence, reference, why, or a registry standard
    is not a finding; refused at parse time and again at the ledger."""
    for field in ("evidence", "reference", "why", "anchor", "fix", "proof"):
        if not str(finding.get(field) or "").strip():
            raise LedgerError(f"finding requires non-empty {field}")
    if not is_registry_standard(str(finding.get("standard") or "")):
        raise LedgerError(
            f"standard {finding.get('standard')!r} is not in registry v{REGISTRY_VERSION}")


class FindingsLedger:
    """SQLite findings store. Inject a connection or path for tests."""

    def __init__(self, conn: Optional[sqlite3.Connection] = None, path: Optional[str | Path] = None):
        self._file_backed = conn is None  # injected conns stay caller-owned
        if conn is not None:
            self._conn = conn
        elif path is not None:
            self._conn = sqlite3.connect(str(path), check_same_thread=False)
        else:
            from plugins.plugin_storage import plugin_db
            self._conn = plugin_db("critique", "findings.db")
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def _expire_ignores(self, now: Optional[float] = None) -> None:
        """An expired ignore reopens the finding; ignoring is never forever."""
        self._conn.execute(
            "UPDATE findings SET status = 'OPEN', ignored_by = NULL, "
            "ignore_expiry = NULL, updated_at = ? "
            "WHERE status = 'IGNORED' AND ignore_expiry IS NOT NULL AND ignore_expiry <= ?",
            (now if now is not None else time.time(),) * 2)
        self._conn.commit()

    def set_forced_level(self, level: int, *, actor: str) -> int:
        """User force-level for the next audit; consumed once by pop."""
        if actor != "user":
            raise LedgerError(f"force-level is user-only, not {actor!r}")
        if level not in (1, 2, 3, 4):
            raise LedgerError("forced level must be 1-4")
        self._conn.execute(
            "INSERT INTO controls (key, value, actor, created_at) VALUES "
            "('forced_level', ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
            "value = excluded.value, actor = excluded.actor, "
            "created_at = excluded.created_at",
            (str(level), actor, time.time()))
        self._conn.commit()
        return level

    def pop_forced_level(self) -> Optional[int]:
        row = self._conn.execute(
            "SELECT value FROM controls WHERE key = 'forced_level'").fetchone()
        if row is None:
            return None
        self._conn.execute("DELETE FROM controls WHERE key = 'forced_level'")
        self._conn.commit()
        return int(row["value"])

    def is_baseline(self, artifact_hash: str) -> bool:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM audits WHERE artifact_hash = ?", (artifact_hash,)).fetchone()
        return row["n"] == 0

    def record_override(self, artifact_hash: str, level: int, *, actor: str, reason: str) -> dict[str, Any]:
        """Level 4 override is user-only and recorded; it never rewrites the verdict."""
        if actor != "user":
            raise LedgerError(f"critique override is user-only, not {actor!r}")
        if not str(reason).strip():
            raise LedgerError("override requires a reason")
        cur = self._conn.execute(
            "INSERT INTO overrides (artifact_hash, level, actor, reason, created_at) VALUES (?, ?, ?, ?, ?)",
            (artifact_hash, level, actor, str(reason), time.time()))
        self._conn.commit()
        row = self._conn.execute("SELECT * FROM overrides WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def list_overrides(self, artifact_hash: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM overrides WHERE artifact_hash = ? ORDER BY id", (artifact_hash,)).fetchall()
        return [dict(r) for r in rows]

    def record_audit(self, artifact_hash: str, level: int, verdict: str, baseline: bool) -> None:
        self._conn.execute(
            "INSERT INTO audits (artifact_hash, level, verdict, baseline, created_at) VALUES (?, ?, ?, ?, ?)",
            (artifact_hash, level, verdict, int(baseline), time.time()))
        self._conn.commit()

    def upsert_finding(self, artifact_hash: str, finding: dict[str, Any], *, iteration: int,
                       baseline: bool = False) -> dict[str, Any]:
        """Insert or refresh one finding by fingerprint. Returns the row."""
        severity = str(finding.get("severity", "")).lower()
        if severity not in SEVERITIES:
            raise LedgerError(f"severity must be one of {SEVERITIES}, got {severity!r}")
        validate_finding(finding)
        self._expire_ignores()
        fp = fingerprint(str(finding["category"]), str(finding["anchor"]), str(finding["standard"]))
        now = time.time()
        existing = self._conn.execute(
            "SELECT * FROM findings WHERE artifact_hash = ? AND fingerprint = ?",
            (artifact_hash, fp)).fetchone()
        if existing is None:
            self._conn.execute(
                """INSERT INTO findings (artifact_hash, fingerprint, found_by, category, severity,
                   evidence, standard, registry_version, reference, why, fix, proof, status, baseline,
                   first_iteration, last_iteration, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?)""",
                (artifact_hash, fp, str(finding.get("found_by", "critic")), finding["category"], severity,
                 redact_evidence(finding.get("evidence", "")), finding["standard"], REGISTRY_VERSION,
                 str(finding.get("reference", "")), str(finding.get("why", "")),
                 str(finding.get("fix", "")), str(finding.get("proof", "")),
                 int(baseline), iteration, iteration, now, now))
        else:
            status = existing["status"]
            if status in ("RESOLVED", "DROPPED"):
                status = "REOPENED"  # seen again after closing: it was not fixed
            # Severity only moves down on refuting evidence; a later critic
            # re-reporting the same fingerprint softer never silently
            # downgrades an open critical/major.
            if (_SEVERITY_RANK[severity] < _SEVERITY_RANK[existing["severity"]]
                    and status in OPEN_STATUSES
                    and not str(finding.get("refuting_evidence") or "").strip()):
                severity = existing["severity"]
            self._conn.execute(
                """UPDATE findings SET severity = ?, evidence = ?, last_iteration = ?, status = ?,
                   updated_at = ? WHERE id = ?""",
                (severity, redact_evidence(finding.get("evidence", "")), iteration, status, now,
                 existing["id"]))
        self._conn.commit()
        return self.get(artifact_hash, fp)

    def get(self, artifact_hash: str, fp: str) -> dict[str, Any]:
        self._expire_ignores()
        row = self._conn.execute(
            "SELECT * FROM findings WHERE artifact_hash = ? AND fingerprint = ?",
            (artifact_hash, fp)).fetchone()
        if row is None:
            raise LedgerError("finding not found")
        return dict(row)

    def list_findings(self, artifact_hash: str, statuses: Optional[tuple[str, ...]] = None,
                      *, now: Optional[float] = None) -> list[dict]:
        self._expire_ignores(now)
        if statuses:
            marks = ",".join("?" * len(statuses))
            rows = self._conn.execute(
                f"SELECT * FROM findings WHERE artifact_hash = ? AND status IN ({marks}) ORDER BY id",
                (artifact_hash, *statuses)).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM findings WHERE artifact_hash = ? ORDER BY id", (artifact_hash,)).fetchall()
        return [dict(r) for r in rows]

    def list_all_findings(self, limit: int = 50) -> list[dict]:
        self._expire_ignores()
        rows = self._conn.execute(
            "SELECT * FROM findings ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    def _transition(self, finding_id: int, status: str, **fields: Any) -> dict[str, Any]:
        sets = ", ".join(f"{k} = ?" for k in fields)
        sql = f"UPDATE findings SET status = ?, updated_at = ?{', ' + sets if sets else ''} WHERE id = ?"
        self._conn.execute(sql, (status, time.time(), *fields.values(), finding_id))
        self._conn.commit()
        row = self._conn.execute("SELECT * FROM findings WHERE id = ?", (finding_id,)).fetchone()
        if row is None:
            raise LedgerError(f"finding {finding_id} not found")
        return dict(row)

    def mark_fixed_pending_verify(self, finding_id: int) -> dict[str, Any]:
        return self._transition(finding_id, "FIXED_PENDING_VERIFY")

    def resolve(self, finding_id: int, proof: str) -> dict[str, Any]:
        """Resolved only on recheck proof, never on a builder claim."""
        if not str(proof).strip():
            raise LedgerError("resolve requires recheck proof")
        return self._transition(finding_id, "RESOLVED", proof=redact_evidence(proof))

    def reopen(self, finding_id: int) -> dict[str, Any]:
        return self._transition(finding_id, "REOPENED")

    def ignore(self, finding_id: int, *, actor: str, reason: str, expiry: float) -> dict[str, Any]:
        """Major/Critical ignore is user-only, with reason and expiry."""
        row = self._conn.execute("SELECT * FROM findings WHERE id = ?", (finding_id,)).fetchone()
        if row is None:
            raise LedgerError(f"finding {finding_id} not found")
        if row["severity"] in ("major", "critical") and actor != "user":
            raise LedgerError(f"{row['severity']} findings can be ignored by the user only, not {actor!r}")
        if not str(reason).strip() or not expiry:
            raise LedgerError("ignore requires a reason and an expiry")
        if float(expiry) <= time.time():
            raise LedgerError("ignore expiry must be in the future")
        return self._transition(finding_id, "IGNORED", ignored_by=actor,
                                ignore_reason=str(reason), ignore_expiry=float(expiry))

    def drop(self, finding_id: int, *, reason: str, refuting_evidence: str = "") -> dict[str, Any]:
        """Dropped findings stay in the ledger; dropping critical/major needs refuting evidence."""
        row = self._conn.execute("SELECT * FROM findings WHERE id = ?", (finding_id,)).fetchone()
        if row is None:
            raise LedgerError(f"finding {finding_id} not found")
        if not str(reason).strip():
            raise LedgerError("drop requires a reason")
        if row["severity"] in ("critical", "major") and not str(refuting_evidence).strip():
            raise LedgerError(
                f"dropping a {row['severity']} finding requires refuting evidence")
        return self._transition(finding_id, "DROPPED", drop_reason=str(reason),
                                evidence=redact_evidence(refuting_evidence) if refuting_evidence
                                else row["evidence"])
