"""Digest (V3 item 6): everything the owner should know, short form.

Sources, all read locally and deterministically (the automatic digest is
an agent turn on the last-used model that only rephrases this collected
text; ``/digest`` renders it directly, instantly, with no model call):

- warnings/errors from the logs, mined offline by
  :mod:`agent.log_summarizer` (V3 item 12, Drain-style, no LLM);
- kanban tasks completed / blocked / failed, plus new comments;
- cron execution failures and open failure incidents;
- provider credential cooldowns (provider, status, reset time only —
  never a credential value);
- sessions and token usage from ``state.db``;
- sync/deploy events recorded through :func:`record_digest_event`.

Sync/deploy writer: anything outside Hermes (a sync script, a deploy
step) records an event by appending one JSON line to
``<profile home>/digest_events.jsonl``::

    {"ts": 1766640000, "kind": "sync", "summary": "Upstream sync d6d2733c84 landed", "detail": "242 commits"}

or by calling :func:`record_digest_event` / running
``python -m gateway.digest record --kind deploy --summary "..."``
with the profile home as ``HERMES_HOME``. ``ts`` is epoch seconds
(ISO-8601 also parses); ``kind`` and ``summary`` are required in
practice, ``detail`` optional.

State: ``<home>/digest_state.json`` holds the last-digest cursor.
Config: ``digest.time`` (``"HH:MM"``) in config.yaml — a configured
time means enabled; clearing it disables. Scheduling rides the cron
machinery: one recurring job (``Hermes digest``) whose pre-run script
prints the collected sources and whose prompt asks for the short form;
delivery origin is the owner's Telegram DM captured at configure time.
The job's model/provider pin is the last-used route, refreshed by the
collector script for the next run.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

DIGEST_JOB_NAME = "Hermes digest"
DIGEST_SCRIPT_NAME = "hermes_digest_collect.py"
EVENTS_FILENAME = "digest_events.jsonl"
STATE_FILENAME = "digest_state.json"
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_DIGEST_PROMPT = (
    "Write the owner's digest in short form from the collected activity "
    "below (script output). One short section per heading that has "
    "content, plain factual lines, counts kept exact, nothing invented, "
    "no tool calls. If a section is empty, omit it. Keep the whole "
    "digest under 40 lines."
)


# ── Config + cursor ──────────────────────────────────────────────────

def parse_digest_time(value: Any) -> Optional[str]:
    """Normalize ``"9:05"`` to ``"09:05"``; None when not a valid time."""
    match = _TIME_RE.match(str(value or "").strip())
    if not match:
        return None
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def digest_time(home: Path | str) -> Optional[str]:
    """Configured ``digest.time`` for *home*; None = disabled/unreadable."""
    try:
        from hermes_cli.config import read_user_config_raw

        config = read_user_config_raw(Path(home) / "config.yaml")
        block = config.get("digest") if isinstance(config, dict) else None
        if isinstance(block, dict):
            return parse_digest_time(block.get("time"))
    except Exception:
        logger.debug("Could not read digest time", exc_info=True)
    return None


def set_digest_time(home: Path | str, value: Optional[str]) -> Optional[str]:
    """Persist or clear ``digest.time``; returns the normalized time."""
    from hermes_cli.config import (
        atomic_config_replace, atomic_config_write, require_readable_config_before_write)

    normalized = parse_digest_time(value) if value else None
    if value and normalized is None:
        raise ValueError("Digest time must be HH:MM (24-hour).")
    path = Path(home) / "config.yaml"
    cfg = require_readable_config_before_write(path)
    block = cfg.get("digest")
    if not isinstance(block, dict):
        block = {}
        cfg["digest"] = block
    if normalized:
        block["time"] = normalized
        atomic_config_write(path, cfg)
    else:
        # Clearing is a deliberate deletion by omission.
        block.pop("time", None)
        atomic_config_replace(path, cfg)
    return normalized


def read_cursor(home: Path | str) -> Optional[float]:
    try:
        data = json.loads((Path(home) / STATE_FILENAME).read_text(encoding="utf-8"))
        value = float(data.get("last_digest_at"))
        return value if value > 0 else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def write_cursor(home: Path | str, when: float, *, kind: str) -> None:
    try:
        from utils import atomic_json_write

        atomic_json_write(Path(home) / STATE_FILENAME,
                          {"last_digest_at": when, "last_kind": kind})
    except Exception:
        logger.debug("Could not write digest cursor", exc_info=True)


# ── Sync/deploy events ───────────────────────────────────────────────

def record_digest_event(home: Path | str, kind: str, summary: str,
                        *, detail: str = "", ts: Optional[float] = None) -> dict:
    """Append one sync/deploy event the digest will read. See module docs."""
    event = {
        "ts": float(ts if ts is not None else time.time()),
        "kind": str(kind or "event").strip() or "event",
        "summary": str(summary or "").strip(),
        "detail": str(detail or "").strip(),
    }
    path = Path(home) / EVENTS_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    return event


def _event_ts(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (ValueError, TypeError):
        return None


def read_digest_events(home: Path | str, since: float, until: float) -> list[dict]:
    events: list[dict] = []
    try:
        lines = (Path(home) / EVENTS_FILENAME).read_text(
            encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return events
    for line in lines:
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        if not isinstance(raw, dict):
            continue
        ts = _event_ts(raw.get("ts"))
        if ts is None or not since < ts <= until or not str(raw.get("summary") or "").strip():
            continue
        events.append({"ts": ts, "kind": str(raw.get("kind") or "event"),
                       "summary": str(raw["summary"]).strip(),
                       "detail": str(raw.get("detail") or "").strip()})
    return sorted(events, key=lambda e: e["ts"])


# ── Source readers (each fail-soft: a missing store is an empty section) ──

def _connect_ro(path: Path) -> Optional[sqlite3.Connection]:
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as exc:
        logger.warning("digest: cannot open %s read-only: %s", path, exc)
        return None


def _rows(conn: Optional[sqlite3.Connection], sql: str, params: tuple) -> list[dict]:
    if conn is None:
        return []
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    except sqlite3.Error as exc:
        # Never swallow silently: a schema drift here once hid every open
        # incident behind an empty section.
        logger.warning("digest: query failed (%s): %s", exc, sql)
        return []


def _kanban_dbs(home: Path) -> list[Path]:
    paths = [home / "kanban.db"]
    boards = home / "kanban" / "boards"
    if boards.is_dir():
        paths.extend(sorted(boards.glob("*/kanban.db")))
    return [p for p in paths if p.is_file()]


def collect_kanban(home: Path, since: float, until: float) -> dict:
    completed, blocked, failed, comments = [], [], [], []
    for db in _kanban_dbs(home):
        conn = _connect_ro(db)
        if conn is None:
            continue
        try:
            completed += _rows(conn,
                "SELECT id, title, completed_at AS at FROM tasks "
                "WHERE status='done' AND completed_at>? AND completed_at<=? "
                "ORDER BY completed_at", (since, until))
            blocked += _rows(conn,
                "SELECT t.id, t.title, t.block_kind, MAX(e.created_at) AS at "
                "FROM tasks t LEFT JOIN task_events e ON e.task_id=t.id "
                "WHERE t.status='blocked' GROUP BY t.id, t.title, t.block_kind "
                "HAVING at IS NULL OR (at>? AND at<=?)", (since, until))
            failed += _rows(conn,
                "SELECT t.id, t.title, r.outcome, r.error, r.ended_at AS at "
                "FROM task_runs r JOIN tasks t ON t.id=r.task_id "
                "WHERE r.outcome IN ('failed','crashed','timed_out','spawn_failed','gave_up') "
                "AND r.ended_at>? AND r.ended_at<=? ORDER BY r.ended_at", (since, until))
            comments += _rows(conn,
                "SELECT c.task_id, c.author, c.body, c.created_at AS at, t.title "
                "FROM task_comments c LEFT JOIN tasks t ON t.id=c.task_id "
                "WHERE c.created_at>? AND c.created_at<=? ORDER BY c.created_at",
                (since, until))
        finally:
            conn.close()
    return {"completed": completed, "blocked": blocked,
            "failed": failed, "comments": comments}


def collect_cron(home: Path, since: float, until: float) -> dict:
    conn = _connect_ro(home / "cron" / "executions.db")
    failures, incidents = [], []
    if conn is not None:
        try:
            since_iso = datetime.fromtimestamp(since).astimezone().isoformat()
            until_iso = datetime.fromtimestamp(until).astimezone().isoformat()
            failures = _rows(conn,
                "SELECT job_id, status, error, claimed_at, finished_at FROM executions "
                "WHERE status NOT IN ('completed','running','claimed') "
                "AND claimed_at>? AND claimed_at<=? ORDER BY claimed_at",
                (since_iso, until_iso))
            incidents = _rows(conn,
                # cron_incidents has no occurrence count column (see
                # cron/incidents.py schema); selecting one fails the whole
                # query and the open-incidents section renders empty.
                "SELECT job_id, state, failure_type, error, first_seen_at, last_seen_at "
                "FROM cron_incidents "
                "WHERE state IN ('detected','alerted') ORDER BY last_seen_at DESC LIMIT 20", ())
        finally:
            conn.close()
    names: dict[str, str] = {}
    try:
        jobs = json.loads((home / "cron" / "jobs.json").read_text(encoding="utf-8"))
        for job in jobs if isinstance(jobs, list) else jobs.get("jobs", []):
            if isinstance(job, dict) and job.get("id"):
                names[str(job["id"])] = str(job.get("name") or job["id"])
    except (OSError, ValueError, AttributeError):
        pass
    for row in failures + incidents:
        row["job_name"] = names.get(str(row.get("job_id")), str(row.get("job_id") or ""))
    return {"failures": failures, "incidents": incidents}


def collect_cooldowns(home: Path, now: float) -> list[dict]:
    """Active credential cooldowns: provider/status/reset only, no values."""
    try:
        store = json.loads((home / "auth.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    pool = store.get("credential_pool") if isinstance(store, dict) else None
    out: list[dict] = []
    if isinstance(pool, dict):
        items = pool.items()
    elif isinstance(pool, list):
        items = [(str(e.get("provider") or ""), [e]) for e in pool if isinstance(e, dict)]
    else:
        return out
    for provider, entries in items:
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            reset = entry.get("last_error_reset_at") or entry.get("cooldown_until")
            status = str(entry.get("status") or "")
            model_cooldowns = entry.get("model_cooldowns") or {}
            active_models = {
                str(model): float(until) for model, until in model_cooldowns.items()
                if isinstance(until, (int, float)) and until > now
            } if isinstance(model_cooldowns, dict) else {}
            if (isinstance(reset, (int, float)) and reset > now) or active_models:
                out.append({
                    "provider": str(provider),
                    "status": status,
                    "kind": str(entry.get("cooldown_kind") or entry.get("last_error_reason") or ""),
                    "reset_at": float(reset) if isinstance(reset, (int, float)) else None,
                    "models": active_models,
                })
    return out


def collect_sessions(home: Path, since: float, until: float) -> dict:
    conn = _connect_ro(home / "state.db")
    result = {"sessions": 0, "messages": 0, "input_tokens": 0,
              "output_tokens": 0, "by_model": []}
    if conn is None:
        return result
    try:
        rows = _rows(conn,
            "SELECT COUNT(*) AS sessions, COALESCE(SUM(message_count),0) AS messages, "
            "COALESCE(SUM(input_tokens),0) AS input_tokens, "
            "COALESCE(SUM(output_tokens),0) AS output_tokens FROM sessions "
            "WHERE COALESCE(last_activity_at, started_at)>? "
            "AND COALESCE(last_activity_at, started_at)<=?", (since, until))
        if rows:
            result.update({k: int(rows[0].get(k) or 0) for k in
                           ("sessions", "messages", "input_tokens", "output_tokens")})
        result["by_model"] = _rows(conn,
            "SELECT COALESCE(model,'unknown') AS model, COUNT(*) AS sessions, "
            "COALESCE(SUM(input_tokens+output_tokens),0) AS tokens FROM sessions "
            "WHERE COALESCE(last_activity_at, started_at)>? "
            "AND COALESCE(last_activity_at, started_at)<=? "
            "GROUP BY model ORDER BY tokens DESC LIMIT 5", (since, until))
    finally:
        conn.close()
    return result


def collect_digest(home: Path | str, *, since: Optional[float] = None,
                   until: Optional[float] = None) -> dict:
    """Collect every digest source for (since, until]; default last 24h."""
    home = Path(home)
    until = float(until if until is not None else time.time())
    if since is None:
        since = read_cursor(home) or (until - 24 * 3600)
    since = float(since)
    from agent.log_summarizer import summarize_log_files

    logs = summarize_log_files(
        home, since=datetime.fromtimestamp(since), top_n=10)
    return {
        "since": since, "until": until,
        "logs": logs,
        "kanban": collect_kanban(home, since, until),
        "cron": collect_cron(home, since, until),
        "cooldowns": collect_cooldowns(home, until),
        "sessions": collect_sessions(home, since, until),
        "events": read_digest_events(home, since, until),
    }


# ── Rendering (short form; plain text + rich HTML share the lines) ───

def _clip(text: Any, limit: int = 160) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _when(ts: Optional[float]) -> str:
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else ""


def digest_sections(data: dict) -> list[tuple[str, list[str]]]:
    """``[(heading, [line, ...]), ...]`` — empty sections omitted."""
    sections: list[tuple[str, list[str]]] = []
    logs = data["logs"]
    if logs.groups:
        sections.append(("Warnings and errors", [
            f"{g.count}× {g.level} {_clip(g.template, 180)}"
            + (f" (last {_when(g.last_seen.timestamp())})" if g.last_seen else "")
            for g in logs.groups
        ]))
    kanban = data["kanban"]
    lines = []
    lines += [f"Completed: {_clip(t['title'])}" for t in kanban["completed"][:10]]
    lines += [f"Blocked: {_clip(t['title'])}"
              + (f" ({t['block_kind']})" if t.get("block_kind") else "")
              for t in kanban["blocked"][:10]]
    lines += [f"Failed ({t['outcome']}): {_clip(t['title'])}"
              + (f" — {_clip(t.get('error'), 100)}" if t.get("error") else "")
              for t in kanban["failed"][:10]]
    lines += [f"Comment on {_clip(c.get('title') or c['task_id'], 60)} "
              f"by {c['author']}: {_clip(c['body'], 140)}"
              for c in kanban["comments"][:10]]
    if lines:
        sections.append(("Kanban", lines))
    cron = data["cron"]
    lines = [f"Failed: {f['job_name']} ({f['status']})"
             + (f" — {_clip(f.get('error'), 120)}" if f.get("error") else "")
             for f in cron["failures"][:10]]
    lines += [f"Open incident: {i['job_name']} {i.get('failure_type') or ''} "
              f"— {_clip(i.get('error'), 120)}"
              for i in cron["incidents"][:10]]
    if lines:
        sections.append(("Scheduled jobs", lines))
    if data["cooldowns"]:
        lines = []
        for entry in data["cooldowns"]:
            line = f"{entry['provider']}"
            if entry["status"]:
                line += f" {entry['status']}"
            if entry["kind"]:
                line += f" ({entry['kind']})"
            if entry["reset_at"]:
                line += f", resets {_when(entry['reset_at'])}"
            if entry["models"]:
                line += "; models: " + ", ".join(sorted(entry["models"]))
            lines.append(line)
        sections.append(("Provider cooldowns", lines))
    sessions = data["sessions"]
    if sessions["sessions"]:
        lines = [
            f"{sessions['sessions']} session(s), {sessions['messages']} message(s), "
            f"{sessions['input_tokens'] + sessions['output_tokens']:,} tokens "
            f"({sessions['input_tokens']:,} in / {sessions['output_tokens']:,} out)"
        ]
        lines += [f"{m['model']}: {m['sessions']} session(s), {int(m['tokens']):,} tokens"
                  for m in sessions["by_model"]]
        sections.append(("Sessions and usage", lines))
    if data["events"]:
        sections.append(("Sync and deploy", [
            f"{_when(e['ts'])} {e['kind']}: {_clip(e['summary'])}"
            + (f" — {_clip(e['detail'], 120)}" if e["detail"] else "")
            for e in data["events"][-15:]
        ]))
    return sections


def render_digest_text(data: dict) -> str:
    since, until = _when(data["since"]), _when(data["until"])
    lines = [f"Digest ({since} to {until})"]
    sections = digest_sections(data)
    if not sections:
        lines.append("Nothing to report in this period.")
    for heading, body in sections:
        lines.append(f"\n{heading}:")
        lines += [f"- {line}" for line in body]
    return "\n".join(lines)


def render_digest_html(data: dict) -> str:
    """Rich Telegram card body: header, badged sections, simple lines."""
    from plugins.platforms.telegram.mtproto_rich import rich_button

    since, until = _when(data["since"]), _when(data["until"])
    parts = [f"<h1>Digest {rich_button('Digest', kind='disabled', style='primary')}</h1>",
             f"<p>{escape(since)} to {escape(until)}</p>"]
    sections = digest_sections(data)
    if not sections:
        parts.append("<p>Nothing to report in this period.</p>")
    for heading, body in sections:
        parts.append(f"<h2>{escape(heading)}</h2>")
        parts.append("<ul>" + "".join(f"<li>{escape(line)}</li>" for line in body) + "</ul>")
    parts.append("<p><i>Use /digest any time for an instant digest; "
                 "/digest logs shows the full log summary.</i></p>")
    return "".join(parts)


def collect_and_advance_text(home: Path | str, *, kind: str = "auto") -> str:
    """Collect, advance the cursor, return the short-form source text.

    The automatic digest's collector script prints this; the agent turn
    then writes the short form from it. The cursor advances at collect
    time so a failed turn never re-reports the same window twice.
    """
    until = time.time()
    data = collect_digest(home, until=until)
    write_cursor(home, until, kind=kind)
    refresh_digest_job_pin(home)
    return render_digest_text(data)


# ── Cron scheduling ──────────────────────────────────────────────────

def _collector_script() -> str:
    import gateway

    repo_root = str(Path(gateway.__file__).resolve().parent.parent)
    return (
        '"""Generated by Hermes digest settings; regenerated on change."""\n'
        "import os, sys\n"
        f"sys.path.insert(0, {repo_root!r})\n"
        "from hermes_constants import get_hermes_home\n"
        "from gateway.digest import collect_and_advance_text\n"
        "print(collect_and_advance_text(get_hermes_home(), kind='auto'))\n"
    )


def write_collector_script(home: Path | str) -> Path:
    scripts = Path(home) / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    path = scripts / DIGEST_SCRIPT_NAME
    path.write_text(_collector_script(), encoding="utf-8")
    return path


def _digest_jobs() -> list[dict]:
    from cron.jobs import load_jobs

    return [j for j in load_jobs() if j.get("name") == DIGEST_JOB_NAME]


def refresh_digest_job_pin(home: Path | str) -> None:
    """Point the digest job at the last-used route for its next run."""
    try:
        from agent.last_used_route import read_last_used_route
        from cron.jobs import update_job

        route = read_last_used_route(home)
        if not route:
            return
        for job in _digest_jobs():
            if (job.get("provider"), job.get("model")) != route:
                update_job(job["id"], {"provider": route[0], "model": route[1]})
    except Exception:
        logger.debug("Could not refresh digest job model pin", exc_info=True)


def sync_digest_job(home: Path | str, *, origin: Optional[dict] = None) -> Optional[dict]:
    """Make the cron job match config: time configured = enabled.

    Creates/updates the one ``Hermes digest`` job (daily at the
    configured time, last-used model pin, DM origin when given) or
    removes it when no time is configured. Returns the job or None.
    Runs under the profile home so cron storage is that profile's.
    """
    from gateway.run import _profile_runtime_scope

    home = Path(home)
    configured = digest_time(home)
    with _profile_runtime_scope(home):
        existing = _digest_jobs()
        if not configured:
            from cron.jobs import remove_job

            for job in existing:
                remove_job(job["id"])
            return None
        write_collector_script(home)
        hour, minute = configured.split(":")
        schedule = f"{int(minute)} {int(hour)} * * *"
        from agent.last_used_route import read_last_used_route

        route = read_last_used_route(home)
        provider, model = route if route else (None, None)
        if existing:
            from cron.jobs import update_job

            updates: dict[str, Any] = {
                "schedule": schedule, "prompt": _DIGEST_PROMPT,
                "script": DIGEST_SCRIPT_NAME, "enabled": True, "state": "scheduled",
            }
            if provider and model:
                updates.update({"provider": provider, "model": model})
            if origin:
                updates.update({"origin": origin, "deliver": "origin"})
            job = update_job(existing[0]["id"], updates)
            for extra in existing[1:]:
                from cron.jobs import remove_job

                remove_job(extra["id"])
            return job
        from cron.jobs import create_job

        return create_job(
            _DIGEST_PROMPT, schedule, name=DIGEST_JOB_NAME,
            deliver="origin" if origin else None, origin=origin,
            model=model, provider=provider, script=DIGEST_SCRIPT_NAME,
            enabled_toolsets=[],
        )


def main(argv: Optional[list[str]] = None) -> int:
    """``python -m gateway.digest record|collect`` for sync/deploy writers."""
    import argparse

    parser = argparse.ArgumentParser(prog="gateway.digest")
    sub = parser.add_subparsers(dest="command", required=True)
    record = sub.add_parser("record", help="Record a sync/deploy event")
    record.add_argument("--kind", default="sync")
    record.add_argument("--summary", required=True)
    record.add_argument("--detail", default="")
    sub.add_parser("collect", help="Print the collected digest and advance the cursor")
    args = parser.parse_args(argv)
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    if args.command == "record":
        record_digest_event(home, args.kind, args.summary, detail=args.detail)
        print("Recorded.")
    else:
        print(collect_and_advance_text(home, kind="manual"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
