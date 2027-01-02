"""Updates inbox (owner design 2026-11-23): external events land here, not in a turn.

Hermes does not know what happened outside the current conversation — an
email arrived, a relay/other agent sent something, a script finished. Those
events land in ONE inbox connected to the codebase
(``<profile home>/updates.json``) instead of firing a turn with their full
content bulk-fed into context. The agent only ever sees a pointer line —
"you have N pending updates" — riding the turn as a sidecar note, and opens
an update when it chooses.

Lifecycle, exactly as designed:

- ``pending`` until touched; an update never disappears on its own.
- Opening an update moves it to ``done`` automatically (the content is
  delivered once, at open time, never before).
- A small task can be deferred ("after work I'll handle it"): the item goes
  back to ``pending`` with a due time and a scheduled reminder
  (``schedule_wakeup`` kind='reminder', wired in the tool layer).
- Unopened for 3 days, a ``pending`` update leaves Pending for ``draft``
  (almost-complete) — never Complete. Drafts stay openable.
- The agent judges spam on sight from the pointer metadata (source, sender,
  summary) and can ``reject`` without opening the body, or ``complete``.
- Away, the agent acts itself through ``claim_next``: one current update at
  a time (backpressure — until the current one is cleared, no next pending
  update is delivered), under a per-day cap (``updates.daily_act_cap``).

Ingestion: gateway inbound from ``updates.ingest_platforms`` (default
email / a2a; relay is opt-in — it is a messaging transport, diverting it
would silence relayed chats) is recorded here and does NOT start a turn. Anything
else records through :func:`record_update` or
``python -m gateway.updates record --source relay --summary "..." --body "..."``
with the profile home as ``HERMES_HOME``.

Config (config.yaml ``updates:``): ``enabled`` (default true),
``ingest_platforms`` (default ``[email, a2a, relay]``; empty list disables
diversion, the inbox/tool/pointer stay), ``daily_act_cap`` (default 10;
0 = no away acting), ``draft_after_days`` (default 3).
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

STORE_FILENAME = "updates.json"
STATES = ("pending", "draft", "done", "rejected")
DEFAULT_INGEST_PLATFORMS = ("email", "a2a")
DEFAULT_DAILY_ACT_CAP = 10
DEFAULT_DRAFT_AFTER_DAYS = 3
_SUMMARY_CHARS = 160

_lock = threading.RLock()


# ── Config ────────────────────────────────────────────────────────────────

def updates_config(home: Path | str) -> dict:
    """``updates:`` config for *home* with design defaults; fail-soft."""
    cfg: dict[str, Any] = {}
    try:
        from hermes_cli.config_effective import load_user_config_effective

        raw = load_user_config_effective(Path(home) / "config.yaml")
        block = raw.get("updates") if isinstance(raw, dict) else None
        if isinstance(block, dict):
            cfg = block
    except Exception:
        logger.debug("Could not read updates config", exc_info=True)
    platforms = cfg.get("ingest_platforms", list(DEFAULT_INGEST_PLATFORMS))
    if not isinstance(platforms, (list, tuple)):
        platforms = list(DEFAULT_INGEST_PLATFORMS)
    try:
        cap = int(cfg.get("daily_act_cap", DEFAULT_DAILY_ACT_CAP))
    except (TypeError, ValueError):
        cap = DEFAULT_DAILY_ACT_CAP
    try:
        draft_days = float(cfg.get("draft_after_days", DEFAULT_DRAFT_AFTER_DAYS))
    except (TypeError, ValueError):
        draft_days = float(DEFAULT_DRAFT_AFTER_DAYS)
    return {
        "enabled": cfg.get("enabled", True) is not False,
        "ingest_platforms": [str(p).strip().lower() for p in platforms if str(p).strip()],
        "daily_act_cap": max(cap, 0),
        "draft_after_days": max(draft_days, 0.0),
    }


# ── Store ─────────────────────────────────────────────────────────────────

def _store_path(home: Path | str) -> Path:
    return Path(home) / STORE_FILENAME


def _load(home: Path | str) -> dict:
    try:
        data = json.loads(_store_path(home).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    items = data.get("items")
    acted = data.get("acted")
    return {
        "items": [i for i in items if isinstance(i, dict)] if isinstance(items, list) else [],
        "acted": acted if isinstance(acted, dict) else {},
        "current_id": data.get("current_id") or None,
    }


def _save(home: Path | str, store: dict) -> None:
    from utils import atomic_json_write

    path = _store_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json_write(path, store)


def _sweep(store: dict, *, now: float, draft_after_days: float) -> bool:
    """3-day rule: unopened pending -> draft. Returns True when changed."""
    if draft_after_days <= 0:
        return False
    changed = False
    horizon = draft_after_days * 86400
    for item in store["items"]:
        if item.get("state") == "pending" and not item.get("opened_at"):
            created = float(item.get("created_at") or now)
            if now - created >= horizon:
                item["state"] = "draft"
                item["draft_at"] = now
                changed = True
    return changed


def _find(store: dict, update_id: str) -> Optional[dict]:
    for item in store["items"]:
        if item.get("id") == update_id:
            return item
    return None


def _pointer(item: dict) -> dict:
    """Metadata the agent may see without opening: never the body."""
    return {
        "id": item.get("id"),
        "source": item.get("source"),
        "sender": item.get("sender") or None,
        "summary": item.get("summary") or "",
        "state": item.get("state"),
        "created_at": item.get("created_at"),
        "defer_until": item.get("defer_until"),
        "media": list(item.get("media") or []),
    }


def _due(item: dict, now: float) -> bool:
    defer_until = item.get("defer_until")
    return not defer_until or float(defer_until) <= now


# ── Recording ─────────────────────────────────────────────────────────────

def record_update(home: Path | str, *, source: str, summary: str = "", body: str = "",
                  sender: str = "", chat_id: str = "", message_id: str = "",
                  media: Optional[list] = None, now: Optional[float] = None) -> dict:
    """Land one external event in the inbox. Dedupes on source+message_id."""
    now = float(now if now is not None else time.time())
    source = (source or "external").strip().lower() or "external"
    body = str(body or "")
    summary = " ".join(str(summary or "").split())[:_SUMMARY_CHARS]
    if not summary:
        summary = " ".join(body.split())[:_SUMMARY_CHARS]
    dedupe = ""
    if message_id:
        dedupe = hashlib.sha256(f"{source}\0{message_id}".encode()).hexdigest()
    with _lock:
        store = _load(home)
        if dedupe:
            for item in store["items"]:
                if item.get("dedupe") == dedupe:
                    return {**_pointer(item), "duplicate": True}
        item = {
            "id": uuid.uuid4().hex[:12],
            "source": source,
            "sender": str(sender or ""),
            "chat_id": str(chat_id or ""),
            "message_id": str(message_id or ""),
            "summary": summary,
            "body": body,
            "media": [str(m) for m in (media or [])],
            "state": "pending",
            "created_at": now,
            "opened_at": None,
            "resolved_at": None,
            "defer_until": None,
            "verdict": "",
            "dedupe": dedupe,
        }
        store["items"].append(item)
        _save(home, store)
        return _pointer(item)


def maybe_ingest_event(home: Path | str, event: Any) -> bool:
    """Record *event* as an update when its platform is an ingest source.

    True = diverted (no turn starts); False = normal dispatch. The record
    is durable before True returns, so a diverted email/A2A/relay event is
    never lost. Fail-open: a store error lets the turn proceed rather than
    swallowing the event.
    """
    try:
        source = getattr(event, "source", None)
        platform = getattr(getattr(source, "platform", None), "value", "") or ""
        cfg = updates_config(home)
        if not cfg["enabled"] or platform.lower() not in cfg["ingest_platforms"]:
            return False
        record_update(
            home, source=platform.lower(), body=str(getattr(event, "text", "") or ""),
            sender=str(getattr(source, "user_name", "") or getattr(source, "user_id", "") or ""),
            chat_id=str(getattr(source, "chat_id", "") or ""),
            message_id=str(getattr(event, "message_id", "") or ""),
            media=list(getattr(event, "media_urls", None) or []),
        )
        logger.info("Updates: ingested %s event into inbox (no turn)", platform)
        return True
    except Exception:
        logger.warning("Updates ingestion failed; dispatching normally", exc_info=True)
        return False


# ── Reading / lifecycle ───────────────────────────────────────────────────

def _counts(store: dict, now: float) -> dict:
    counts = {state: 0 for state in STATES}
    deferred = 0
    for item in store["items"]:
        state = item.get("state")
        if state in counts:
            counts[state] += 1
        if state == "pending" and not _due(item, now):
            deferred += 1
    counts["pending_due"] = counts["pending"] - deferred
    counts["deferred"] = deferred
    return counts


def status(home: Path | str, *, now: Optional[float] = None) -> dict:
    now = float(now if now is not None else time.time())
    cfg = updates_config(home)
    with _lock:
        store = _load(home)
        if _sweep(store, now=now, draft_after_days=cfg["draft_after_days"]):
            _save(home, store)
        today = datetime.fromtimestamp(now).date().isoformat()
        return {
            "counts": _counts(store, now),
            "current_id": store["current_id"],
            "acted_today": int(store["acted"].get(today) or 0),
            "daily_act_cap": cfg["daily_act_cap"],
            "ingest_platforms": cfg["ingest_platforms"],
            "enabled": cfg["enabled"],
        }


def pointer_line(home: Path | str, *, now: Optional[float] = None) -> Optional[str]:
    """The one line that rides a turn. Pointer only — no summaries, no body."""
    try:
        st = status(home, now=now)
    except Exception:
        logger.debug("Updates pointer failed", exc_info=True)
        return None
    if not st["enabled"]:
        return None
    pending = st["counts"]["pending_due"]
    draft = st["counts"]["draft"]
    if not pending and not draft:
        return None
    parts = []
    if pending:
        parts.append(f"{pending} pending update{'s' if pending != 1 else ''}")
    if draft:
        parts.append(f"{draft} draft update{'s' if draft != 1 else ''}")
    return (
        f"[Updates: you have {' and '.join(parts)}. They are pointers only — "
        "nothing was bulk-fed into this conversation. Open one with the "
        "updates tool (action='list' to see sources/senders, action='open' "
        "with an id to read it; opening moves it to Done), reject spam on "
        "sight, or defer a small task with a reminder. Mention this to the "
        "user in one line and offer to open them.]"
    )


def list_updates(home: Path | str, *, state: str = "", now: Optional[float] = None) -> list[dict]:
    now = float(now if now is not None else time.time())
    cfg = updates_config(home)
    with _lock:
        store = _load(home)
        if _sweep(store, now=now, draft_after_days=cfg["draft_after_days"]):
            _save(home, store)
        items = sorted(store["items"], key=lambda i: float(i.get("created_at") or 0))
        if state:
            items = [i for i in items if i.get("state") == state]
        else:
            items = [i for i in items if i.get("state") in ("pending", "draft")]
        return [_pointer(i) for i in items]


def _open_item(store: dict, item: dict, now: float) -> dict:
    """Opening -> Done automatically; content delivered once, here."""
    item["state"] = "done"
    item["opened_at"] = item.get("opened_at") or now
    item["resolved_at"] = now
    item["defer_until"] = None
    return {**_pointer(item), "body": item.get("body") or "",
            "chat_id": item.get("chat_id") or "", "message_id": item.get("message_id") or ""}


def open_update(home: Path | str, update_id: str, *, now: Optional[float] = None) -> dict:
    now = float(now if now is not None else time.time())
    with _lock:
        store = _load(home)
        item = _find(store, update_id)
        if item is None:
            return {"error": f"no update {update_id!r}"}
        current = store["current_id"]
        if current and current != update_id:
            return {"error": "backpressure: current update is not cleared yet; "
                             "complete, reject or defer it before the next is delivered",
                    "current_id": current}
        if item.get("state") == "rejected":
            return {"error": "update was rejected", **_pointer(item)}
        opened = _open_item(store, item, now)
        _save(home, store)
        return opened


def claim_next(home: Path | str, *, now: Optional[float] = None) -> dict:
    """Away acting: deliver the oldest due pending/draft update as current.

    Backpressure: while a current update is uncleared, nothing else is
    delivered. Per-day cap: at most ``updates.daily_act_cap`` claims a day.
    Claiming opens the update (Done) and makes it current until cleared by
    complete/reject/defer.
    """
    now = float(now if now is not None else time.time())
    cfg = updates_config(home)
    with _lock:
        store = _load(home)
        if _sweep(store, now=now, draft_after_days=cfg["draft_after_days"]):
            _save(home, store)
        if store["current_id"]:
            return {"error": "backpressure: current update is not cleared yet",
                    "current_id": store["current_id"]}
        today = datetime.fromtimestamp(now).date().isoformat()
        acted = int(store["acted"].get(today) or 0)
        if acted >= cfg["daily_act_cap"]:
            return {"error": "daily act cap reached", "acted_today": acted,
                    "daily_act_cap": cfg["daily_act_cap"]}
        candidates = [i for i in store["items"]
                      if i.get("state") in ("pending", "draft") and _due(i, now)]
        if not candidates:
            return {"empty": True, "acted_today": acted, "daily_act_cap": cfg["daily_act_cap"]}
        item = min(candidates, key=lambda i: float(i.get("created_at") or 0))
        opened = _open_item(store, item, now)
        store["current_id"] = item["id"]
        store["acted"][today] = acted + 1
        _save(home, store)
        return {**opened, "current": True, "acted_today": acted + 1,
                "daily_act_cap": cfg["daily_act_cap"]}


def _clear_current(store: dict, update_id: str) -> None:
    if store["current_id"] == update_id:
        store["current_id"] = None


def complete_update(home: Path | str, update_id: str, *, verdict: str = "",
                    now: Optional[float] = None) -> dict:
    now = float(now if now is not None else time.time())
    with _lock:
        store = _load(home)
        item = _find(store, update_id)
        if item is None:
            return {"error": f"no update {update_id!r}"}
        item["state"] = "done"
        item["resolved_at"] = now
        item["defer_until"] = None
        if verdict:
            item["verdict"] = str(verdict)
        _clear_current(store, update_id)
        _save(home, store)
        return _pointer(item)


def reject_update(home: Path | str, update_id: str, *, verdict: str = "spam",
                  now: Optional[float] = None) -> dict:
    now = float(now if now is not None else time.time())
    with _lock:
        store = _load(home)
        item = _find(store, update_id)
        if item is None:
            return {"error": f"no update {update_id!r}"}
        item["state"] = "rejected"
        item["resolved_at"] = now
        item["defer_until"] = None
        item["verdict"] = str(verdict or "spam")
        _clear_current(store, update_id)
        _save(home, store)
        return _pointer(item)


def defer_update(home: Path | str, update_id: str, *, defer_until: float,
                 now: Optional[float] = None) -> dict:
    """Back to pending with a due time; the reminder is the tool layer's job."""
    now = float(now if now is not None else time.time())
    with _lock:
        store = _load(home)
        item = _find(store, update_id)
        if item is None:
            return {"error": f"no update {update_id!r}"}
        if item.get("state") == "rejected":
            return {"error": "update was rejected", **_pointer(item)}
        item["state"] = "pending"
        item["defer_until"] = float(defer_until)
        item["resolved_at"] = None
        _clear_current(store, update_id)
        _save(home, store)
        return {**_pointer(item), "deferred_at": now}


# ── CLI: external recorders (relay scripts, other agents) ────────────────

def _main(argv: Optional[list] = None) -> int:
    import argparse
    import os

    parser = argparse.ArgumentParser(prog="python -m gateway.updates")
    sub = parser.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record", help="land one external event in the Updates inbox")
    rec.add_argument("--source", default="external")
    rec.add_argument("--summary", default="")
    rec.add_argument("--body", default="")
    rec.add_argument("--sender", default="")
    rec.add_argument("--message-id", default="")
    sub.add_parser("status", help="print inbox counts")
    args = parser.parse_args(argv)
    from hermes_constants import get_hermes_home

    home = Path(os.environ.get("HERMES_HOME") or get_hermes_home())
    if args.cmd == "record":
        print(json.dumps(record_update(
            home, source=args.source, summary=args.summary, body=args.body,
            sender=args.sender, message_id=args.message_id), ensure_ascii=False))
    else:
        print(json.dumps(status(home), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
