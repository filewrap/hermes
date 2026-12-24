"""Durable fold store for the billion-context context engine.

Originals are never deleted by folding: every block keeps the exact
messages it replaced (JSON), so decompress can restore them byte-for-byte
at the message-dict level and search can see folded-away content.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional


class FoldStore:
    """SQLite-backed block store, one row per fold block."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS blocks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL DEFAULT '',
                    tier INTEGER NOT NULL DEFAULT 1,
                    summary TEXT NOT NULL,
                    originals_json TEXT NOT NULL,
                    child_ids_json TEXT NOT NULL DEFAULT '[]',
                    tokens_before INTEGER NOT NULL DEFAULT 0,
                    tokens_after INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_blocks_session ON blocks(session_id, active, tier)"
            )

    def add_block(
        self,
        *,
        session_id: str,
        tier: int,
        summary: str,
        originals: list[dict[str, Any]],
        child_ids: Optional[list[int]] = None,
        tokens_before: int = 0,
        tokens_after: int = 0,
    ) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO blocks (session_id, tier, summary, originals_json,"
                " child_ids_json, tokens_before, tokens_after, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id or "",
                    int(tier),
                    summary,
                    json.dumps(originals, ensure_ascii=False, default=str),
                    json.dumps(child_ids or []),
                    int(tokens_before),
                    int(tokens_after),
                    time.time(),
                ),
            )
            block_id = int(cur.lastrowid)
            for child in child_ids or []:
                self._conn.execute("UPDATE blocks SET active = 0 WHERE id = ?", (int(child),))
        return block_id

    def get_block(self, block_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM blocks WHERE id = ?", (int(block_id),)).fetchone()
        return self._row_to_dict(row) if row else None

    def list_blocks(self, session_id: str = "", *, active_only: bool = True) -> list[dict[str, Any]]:
        query = "SELECT * FROM blocks WHERE session_id = ?"
        if active_only:
            query += " AND active = 1"
        query += " ORDER BY id"
        with self._lock:
            rows = self._conn.execute(query, (session_id or "",)).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def search(self, query: str, session_id: str = "", limit: int = 20) -> list[dict[str, Any]]:
        terms = [t for t in query.lower().split() if t]
        if not terms:
            return []
        hits = []
        for block in self.list_blocks(session_id, active_only=False):
            haystack = (block["summary"] + "\n" + json.dumps(block["originals"], ensure_ascii=False)).lower()
            score = sum(haystack.count(term) for term in terms)
            if score:
                hits.append({**block, "score": score})
        hits.sort(key=lambda b: (-b["score"], b["id"]))
        return hits[:limit]

    def expand_block(self, block_id: int, *, full: bool = False) -> list[dict[str, Any]]:
        """Original messages for a block; ``full`` recurses through child folds."""
        block = self.get_block(block_id)
        if block is None:
            return []
        if not full or not block["child_ids"]:
            return list(block["originals"])
        expanded: list[dict[str, Any]] = []
        child_iter = iter(block["child_ids"])
        for message in block["originals"]:
            child_id = _carrier_block_id(message)
            if child_id is not None and child_id in block["child_ids"]:
                expanded.extend(self.expand_block(child_id, full=True))
            else:
                expanded.append(message)
        # Child blocks whose carriers were not in originals (defensive).
        seen = {_carrier_block_id(m) for m in block["originals"]}
        for child_id in child_iter:
            if child_id not in seen:
                expanded.extend(self.expand_block(child_id, full=True))
        return expanded

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "session_id": row["session_id"],
            "tier": int(row["tier"]),
            "summary": row["summary"],
            "originals": json.loads(row["originals_json"]),
            "child_ids": json.loads(row["child_ids_json"]),
            "tokens_before": int(row["tokens_before"]),
            "tokens_after": int(row["tokens_after"]),
            "active": bool(row["active"]),
            "created_at": float(row["created_at"]),
        }


def _carrier_block_id(message: Any) -> Optional[int]:
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if not isinstance(content, str):
        return None
    marker = "[billion-context fold b"
    idx = content.find(marker)
    if idx < 0:
        return None
    rest = content[idx + len(marker):]
    digits = ""
    for ch in rest:
        if ch.isdigit():
            digits += ch
        else:
            break
    return int(digits) if digits else None
