"""UInalogy run store: state is mandatory, saved as it is produced.

Every run persists under plugin-data (``plugin_db("uinalogy")``) so an
interrupted run resumes from disk, not from memory, and a revisit can
diff against the saved run instead of guessing fresh. Tables:

- runs: one row per target run (mode, gated output, status, verdict)
- evidence: the ledger -- every measured value with element, viewport,
  method, confidence
- claims: findings claims with measured/inferred/unknown labels
- outputs: gated output content, only ever written for an asked output

Evidence is untrusted data: it is stored as text, never executed as
instruction by later runs.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Mapping, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target TEXT NOT NULL,
    host TEXT NOT NULL,
    mode TEXT NOT NULL,
    output INTEGER,
    scope TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    coverage TEXT NOT NULL DEFAULT '',
    rea_web_loaded INTEGER NOT NULL DEFAULT 0,
    rea_web_reason TEXT NOT NULL DEFAULT '',
    report_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    pass_id TEXT NOT NULL DEFAULT '',
    element TEXT NOT NULL DEFAULT '',
    viewport TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL DEFAULT '',
    value TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'unknown'
);
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    claim TEXT NOT NULL,
    confidence TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS outputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    output INTEGER NOT NULL,
    content TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(run_id, output)
);
CREATE INDEX IF NOT EXISTS idx_runs_host ON runs(host, created_at);
CREATE INDEX IF NOT EXISTS idx_evidence_run ON evidence(run_id);
CREATE INDEX IF NOT EXISTS idx_claims_run ON claims(run_id);
"""


class RunStore:
    """SQLite run state. Pass a path in tests; plugin-data in Hermes."""

    def __init__(self, db_path: Optional[str | Path] = None):
        if db_path is None:
            from plugins.plugin_storage import plugin_db
            self._conn = plugin_db("uinalogy", "runs.db")
        else:
            self._conn = sqlite3.connect(str(db_path),
                                         check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # -- runs -----------------------------------------------------------
    def start_run(self, *, target: str, host: str, mode: str,
                  output: Optional[int] = None, scope: str = "") -> int:
        cur = self._conn.execute(
            "INSERT INTO runs (target, host, mode, output, scope, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (target, host, mode, output, scope, time.time()))
        self._conn.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, *, status: str, coverage: str,
                   report: Mapping[str, Any],
                   rea_web_loaded: bool = False,
                   rea_web_reason: str = "") -> None:
        self._conn.execute(
            "UPDATE runs SET status = ?, coverage = ?, report_json = ?, "
            "rea_web_loaded = ?, rea_web_reason = ?, finished_at = ? "
            "WHERE id = ?",
            (status, coverage, json.dumps(report, default=str),
             int(rea_web_loaded), rea_web_reason, time.time(), run_id))
        self._conn.commit()

    def get_run(self, run_id: int) -> Optional[dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def previous_run(self, host: str, *, before_id: int
                     ) -> Optional[dict[str, Any]]:
        """Latest finished run for this host before ``before_id`` --
        the revisit-diff baseline."""
        row = self._conn.execute(
            "SELECT * FROM runs WHERE host = ? AND id < ? AND "
            "finished_at IS NOT NULL ORDER BY id DESC LIMIT 1",
            (host, before_id)).fetchone()
        if not row:
            return None
        data = dict(row)
        data["report"] = json.loads(data.pop("report_json") or "{}")
        return data

    def list_runs(self, host: str = "") -> list[dict[str, Any]]:
        if host:
            rows = self._conn.execute(
                "SELECT id, target, host, mode, output, status, "
                "coverage, created_at, finished_at FROM runs "
                "WHERE host = ? ORDER BY id DESC", (host,)).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT id, target, host, mode, output, status, "
                "coverage, created_at, finished_at FROM runs "
                "ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]

    # -- evidence ledger --------------------------------------------------
    def add_evidence(self, run_id: int, entries: list[Mapping[str, Any]]
                     ) -> int:
        rows = [(run_id, str(e.get("pass_id") or ""),
                 str(e.get("element") or ""),
                 str(e.get("viewport") or ""),
                 str(e.get("method") or ""),
                 str(e.get("value") or ""),
                 str(e.get("confidence") or "unknown"))
                for e in entries]
        self._conn.executemany(
            "INSERT INTO evidence (run_id, pass_id, element, viewport, "
            "method, value, confidence) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows)
        self._conn.commit()
        return len(rows)

    def evidence_for(self, run_id: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM evidence WHERE run_id = ? ORDER BY id",
            (run_id,)).fetchall()
        return [dict(r) for r in rows]

    # -- claims -----------------------------------------------------------
    def add_claims(self, run_id: int, claims: list[Mapping[str, Any]]
                   ) -> int:
        rows = [(run_id, str(c["claim"]), str(c["confidence"]),
                 str(c.get("evidence") or ""),
                 str(c.get("location") or "")) for c in claims]
        self._conn.executemany(
            "INSERT INTO claims (run_id, claim, confidence, evidence, "
            "location) VALUES (?, ?, ?, ?, ?)", rows)
        self._conn.commit()
        return len(rows)

    def claims_for(self, run_id: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM claims WHERE run_id = ? ORDER BY id",
            (run_id,)).fetchall()
        return [dict(r) for r in rows]

    # -- gated outputs ------------------------------------------------------
    def save_output(self, run_id: int, output: int, content: str) -> None:
        """Only ever called for an owner-asked output (gate in engine)."""
        self._conn.execute(
            "INSERT INTO outputs (run_id, output, content, created_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(run_id, output) DO UPDATE "
            "SET content = excluded.content, "
            "created_at = excluded.created_at",
            (run_id, output, content, time.time()))
        self._conn.commit()

    def outputs_for(self, run_id: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT output, content, created_at FROM outputs "
            "WHERE run_id = ? ORDER BY output", (run_id,)).fetchall()
        return [dict(r) for r in rows]
