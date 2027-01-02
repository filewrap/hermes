"""Persistent owner-notice record for stranger /start (owner design 2026-12-27).

One Ban/Allow notice per stranger: the owner message id + stranger id are
saved under the authorization home so repeated /start never re-notifies.
On allow the record is popped and that message auto-deletes after a short
delay (it first edits to the granted card).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

NOTICE_FILE = "telegram_stranger_notices.json"
AUTO_DELETE_DELAY_S = 15.0
PRIVATE_DENIAL = "This bot is private and you are not allowed to use it."


def _path(home: Any) -> Path:
    return Path(home) / NOTICE_FILE


def load_notices(home: Any) -> dict[str, dict]:
    try:
        data = json.loads(_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(home: Any, notices: dict[str, dict]) -> None:
    path = _path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(notices, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def get_notice(home: Any, stranger_id: str) -> dict | None:
    record = load_notices(home).get(str(stranger_id))
    return record if isinstance(record, dict) else None


def record_notice(home: Any, stranger_id: str, *, owner_id: str,
                  chat_id: str, message_id: Any) -> None:
    notices = load_notices(home)
    notices[str(stranger_id)] = {
        "owner_id": str(owner_id), "chat_id": str(chat_id),
        "message_id": str(message_id or ""),
    }
    _save(home, notices)


def pop_notice(home: Any, stranger_id: str) -> dict | None:
    notices = load_notices(home)
    record = notices.pop(str(stranger_id), None)
    if record is not None:
        _save(home, notices)
    return record if isinstance(record, dict) else None
