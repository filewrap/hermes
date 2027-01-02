"""Dream Mode (V3 item 7): nightly cross-task learning review.

Once a night, at the owner's configured time, Hermes re-reads the day's
finished work — kanban tasks completed in the window plus sessions that
did tool work — and synthesizes across tasks: repeated patterns,
corrections, what worked, what to avoid. This is deliberately NOT the
per-turn background review repeated: that already saved single-turn
memory/skill updates as each turn ended. Dream only looks for what is
visible across the whole day.

Execution rides the existing machinery, nothing new is trusted:

- Scheduling is one cron job (``Hermes dream``), ``no_agent`` script mode:
  the generated script calls :func:`run_dream` and its stdout (a short
  report) is delivered verbatim to the owner's DM captured at configure
  time. Empty stdout (a night with no finished work) delivers nothing.
- The review itself is a background-review fork
  (:func:`agent.background_review.run_background_review_once`) off a
  freshly built parent agent whose advertised toolsets are exactly
  ``memory`` + ``skills``. Dispatch stays behind the background-review
  whitelist, writes carry the ``background_review`` origin (curator/skill
  guards and the unattended memory-delete gate apply), approvals
  auto-deny. No code edits, no terminal, no unattended fixing — the fork
  physically cannot reach those tools.
- Kanban ``done`` is worker-claimed; only ``goal_mode`` cards were
  judge-verified. The collected material labels each card accordingly
  and the prompt forbids treating a worker claim as verified fact.

Caps (chosen for a nightly unattended run; all enforced in code):
at most 24 fork iterations, 15 minutes wall clock,
25 completed tasks + 20 sessions of material,
60,000 characters of collected material, 12,000 characters of lessons
appended per night, and a review window of at most 72 hours. Dream
adds no input-token cap of its own; the background-review fork's
input-token budget still applies downstream (the owner's configured
``auxiliary.background_review.max_input_tokens`` when set, otherwise
the context-derived default in ``agent.background_review``).

Output: lessons append to ``<profile home>/dream/lessons.md`` — a plain
file the owner can read or delete (the Telegram Dream screen shows and
deletes it too). State/cursor: ``<home>/dream_state.json``.
Config: ``dream.enabled`` (default off) + ``dream.time`` (``"HH:MM"``,
default ``03:00``) in config.yaml.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from gateway.digest import parse_digest_time as parse_dream_time

logger = logging.getLogger(__name__)

DREAM_JOB_NAME = "Hermes dream"
DREAM_SCRIPT_NAME = "hermes_dream_run.py"
STATE_FILENAME = "dream_state.json"
LESSONS_DIRNAME = "dream"
LESSONS_FILENAME = "lessons.md"
DEFAULT_TIME = "03:00"

# Documented caps for one nightly run (see module docstring).
MAX_ITERATIONS = 24
MAX_WALL_SECONDS = 900.0
MAX_TASKS = 25
MAX_SESSIONS = 20
MATERIAL_MAX_CHARS = 60_000
LESSONS_MAX_CHARS = 12_000
WINDOW_MAX_SECONDS = 72 * 3600

_DREAM_PROMPT = (
    "You are running Dream Mode: the nightly cross-task review of the "
    "owner's finished work. The material below (the user message before "
    "this one) lists kanban tasks completed in the window and sessions "
    "that did tool work.\n\n"
    "The per-turn background review already handled single-turn memory "
    "and skill saves as each turn ended — do NOT redo that work. Your "
    "only job is synthesis ACROSS tasks and sessions: patterns that "
    "repeat, corrections the owner made more than once, approaches that "
    "worked or failed in several places, and workflow lessons worth "
    "keeping.\n\n"
    "Rules:\n"
    "- A kanban card marked worker-claimed was marked done by its worker; "
    "that is a claim, not verification. Only goal-mode cards were "
    "judge-verified. Never record a worker claim as established fact.\n"
    "- No code edits, no fixing, no reproducing problems. You cannot "
    "reach those tools; do not attempt them.\n"
    "- Save a memory or skill update only for a cross-task lesson that "
    "is grounded in at least two items in the material, or one item "
    "plus a clear owner correction. One-off details stay out.\n"
    "- If nothing cross-task is worth keeping, save nothing and say so "
    "in one line.\n\n"
    "Your final response is the lessons entry for tonight, in exactly "
    "this shape (omit a section only if it is truly empty):\n"
    "Patterns: ...\n"
    "What worked: ...\n"
    "What to avoid: ...\n"
    "Open questions: ...\n"
    "Keep it factual and under 60 lines. Name the tasks/sessions each "
    "lesson came from."
)


# ── Config ───────────────────────────────────────────────────────────

def dream_settings(home: Path | str) -> tuple[bool, str]:
    """``(enabled, "HH:MM")`` for *home*; default off at 03:00."""
    try:
        from hermes_cli.config import read_user_config_raw

        config = read_user_config_raw(Path(home) / "config.yaml")
        block = config.get("dream") if isinstance(config, dict) else None
        if isinstance(block, dict):
            enabled = block.get("enabled") is True or str(
                block.get("enabled") or "").strip().lower() in {"true", "yes", "on", "1"}
            return enabled, parse_dream_time(block.get("time")) or DEFAULT_TIME
    except Exception:
        logger.debug("Could not read dream settings", exc_info=True)
    return False, DEFAULT_TIME


def _write_dream_config(home: Path | str, **updates: Any) -> None:
    from hermes_cli.config import (
        atomic_config_write, require_readable_config_before_write)

    path = Path(home) / "config.yaml"
    cfg = require_readable_config_before_write(path)
    block = cfg.get("dream")
    if not isinstance(block, dict):
        block = {}
        cfg["dream"] = block
    block.update(updates)
    atomic_config_write(path, cfg)


def set_dream_enabled(home: Path | str, enabled: bool) -> tuple[bool, str]:
    """Persist ``dream.enabled`` (time is kept); returns the settings."""
    _write_dream_config(home, enabled=bool(enabled))
    return dream_settings(home)


def set_dream_time(home: Path | str, value: str) -> str:
    """Persist ``dream.time`` (enabled state is kept); returns "HH:MM"."""
    normalized = parse_dream_time(value)
    if normalized is None:
        raise ValueError("Dream time must be HH:MM (24-hour).")
    _write_dream_config(home, time=normalized)
    return normalized


# ── State + lessons ──────────────────────────────────────────────────

def read_state(home: Path | str) -> dict:
    try:
        data = json.loads((Path(home) / STATE_FILENAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(home: Path | str, state: dict) -> None:
    try:
        from utils import atomic_json_write

        atomic_json_write(Path(home) / STATE_FILENAME, state)
    except Exception:
        logger.debug("Could not write dream state", exc_info=True)


def lessons_path(home: Path | str) -> Path:
    return Path(home) / LESSONS_DIRNAME / LESSONS_FILENAME


def read_lessons(home: Path | str, *, tail_chars: int = 6000) -> str:
    """The lessons file's tail ("" when there is none)."""
    try:
        text = lessons_path(home).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-tail_chars:] if len(text) > tail_chars else text


def delete_lessons(home: Path | str) -> bool:
    """Delete the lessons file; True when one existed."""
    try:
        lessons_path(home).unlink()
        return True
    except OSError:
        return False


def append_lessons(home: Path | str, text: str, *, when: float) -> Path:
    """Append one dated lessons entry, capped per night."""
    path = lessons_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = text.strip()[:LESSONS_MAX_CHARS]
    stamp = datetime.fromtimestamp(when).strftime("%Y-%m-%d %H:%M")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n## {stamp}\n\n{entry}\n")
    return path


# ── Material collection (deterministic, fail-soft per store) ─────────

def _connect_ro(path: Path) -> Optional[sqlite3.Connection]:
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _rows(conn: Optional[sqlite3.Connection], sql: str, params: tuple) -> list[dict]:
    if conn is None:
        return []
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    except sqlite3.Error:
        return []


def _clip(text: Any, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def collect_completed_tasks(home: Path, since: float, until: float) -> list[dict]:
    """Kanban cards completed in (since, until], newest last, capped."""
    paths = [home / "kanban.db"]
    boards = home / "kanban" / "boards"
    if boards.is_dir():
        paths.extend(sorted(boards.glob("*/kanban.db")))
    tasks: list[dict] = []
    for db in paths:
        conn = _connect_ro(db)
        if conn is None:
            continue
        try:
            rows = _rows(conn,
                "SELECT t.id, t.title, t.result, t.goal_mode, t.completed_at, "
                "(SELECT r.summary FROM task_runs r WHERE r.task_id=t.id "
                " AND r.summary IS NOT NULL ORDER BY r.ended_at DESC LIMIT 1) "
                "AS run_summary FROM tasks t "
                "WHERE t.status='done' AND t.completed_at>? AND t.completed_at<=? "
                "ORDER BY t.completed_at", (since, until))
            tasks.extend(rows)
        finally:
            conn.close()
    return tasks[-MAX_TASKS:]


def collect_sessions(home: Path, since: float, until: float) -> list[dict]:
    """Sessions active in the window that did tool work, capped.

    Cron sessions are excluded (digest/dream runs are not the day's work);
    plain chat with no tool calls is not finished work and is left out.
    """
    conn = _connect_ro(home / "state.db")
    if conn is None:
        return []
    try:
        sessions = _rows(conn,
            "SELECT id, source, title, model, message_count, tool_call_count, "
            "COALESCE(last_activity_at, started_at) AS at FROM sessions "
            "WHERE COALESCE(last_activity_at, started_at)>? "
            "AND COALESCE(last_activity_at, started_at)<=? "
            "AND COALESCE(tool_call_count,0)>0 AND source!='cron' "
            "ORDER BY at DESC LIMIT ?", (since, until, MAX_SESSIONS))
        for session in sessions:
            first_user = _rows(conn,
                "SELECT content FROM messages WHERE session_id=? AND role='user' "
                "AND content IS NOT NULL ORDER BY timestamp ASC LIMIT 1",
                (session["id"],))
            last_assistant = _rows(conn,
                "SELECT content FROM messages WHERE session_id=? "
                "AND role='assistant' AND content IS NOT NULL "
                "ORDER BY timestamp DESC LIMIT 1", (session["id"],))
            session["first_user"] = first_user[0]["content"] if first_user else ""
            session["last_assistant"] = (
                last_assistant[0]["content"] if last_assistant else "")
        return list(reversed(sessions))
    finally:
        conn.close()


def render_material(tasks: list[dict], sessions: list[dict],
                    since: float, until: float) -> str:
    """The collected day as one bounded text block for the review fork."""
    fmt = lambda ts: datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    lines = [f"Finished work from {fmt(since)} to {fmt(until)}."]
    if tasks:
        lines.append(f"\nCompleted kanban tasks ({len(tasks)}):")
        for task in tasks:
            verified = bool(task.get("goal_mode"))
            lines.append(
                f"- [{task['id']}] {_clip(task.get('title'), 160)} "
                f"({'goal-mode, judge-verified' if verified else 'worker-claimed done'})")
            detail = task.get("run_summary") or task.get("result")
            if detail:
                lines.append(f"  Result: {_clip(detail, 800)}")
    if sessions:
        lines.append(f"\nSessions with tool work ({len(sessions)}):")
        for session in sessions:
            lines.append(
                f"- [{session['id']}] {_clip(session.get('title') or session.get('source'), 120)} "
                f"({session.get('source')}, {session.get('message_count') or 0} messages, "
                f"{session.get('tool_call_count') or 0} tool calls)")
            if session.get("first_user"):
                lines.append(f"  Asked: {_clip(session['first_user'], 400)}")
            if session.get("last_assistant"):
                lines.append(f"  Last reply: {_clip(session['last_assistant'], 400)}")
    text = "\n".join(lines)
    if len(text) > MATERIAL_MAX_CHARS:
        text = text[:MATERIAL_MAX_CHARS] + "\n[Material truncated at the Dream cap.]"
    return text


# ── The nightly run ──────────────────────────────────────────────────

def _build_parent_agent(home: Path):
    """A fresh parent agent for the review fork (never runs a turn itself).

    Route: the last-used model when recorded, else the configured main
    model — resolved the way the curator resolves its fork, because a
    bare ``AIAgent()`` auto-resolution fails for OAuth-only providers and
    pooled credentials. Advertised toolsets are exactly memory + skills,
    so the fork's surface is the fence and nothing wider. The caller
    binds the profile scope (the cron script process runs as the profile).
    """
    from run_agent import AIAgent

    provider, model = "", ""
    try:
        from agent.last_used_route import read_last_used_route

        route = read_last_used_route(home)
        if route:
            provider, model = route
    except Exception:
        logger.debug("Dream: last-used route unreadable", exc_info=True)
    rp: dict[str, Any] = {}
    try:
        from hermes_cli.config import load_config_readonly
        from hermes_cli.runtime_provider import resolve_runtime_provider

        if not model:
            main = load_config_readonly().get("model") or {}
            if isinstance(main, dict):
                provider = str(main.get("provider") or "auto")
                model = str(main.get("default") or main.get("model") or "")
        rp = resolve_runtime_provider(requested=provider or "auto",
                                      target_model=model or None)
        provider = rp.get("provider") or provider
        if isinstance(rp.get("model"), str) and rp["model"].strip():
            model = rp["model"].strip()
    except Exception:
        logger.warning("Dream: runtime resolution failed; using %s/%s",
                       provider, model, exc_info=True)
    agent_kwargs: dict[str, Any] = {}
    if isinstance(rp.get("command"), str) and rp["command"]:
        agent_kwargs.update(acp_command=rp["command"],
                            acp_args=list(rp.get("args") or []))
    return AIAgent(
        model=model, provider=provider or None,
        api_key=rp.get("api_key"), base_url=rp.get("base_url"),
        api_mode=rp.get("api_mode"), credential_pool=rp.get("credential_pool"),
        request_overrides=rp.get("request_overrides") or {},
        **agent_kwargs,
        enabled_toolsets=["memory", "skills"],
        max_iterations=1, quiet_mode=True, platform="dream",
        skip_context_files=True, load_soul_identity=True,
        # skip_memory skips the external memory provider; the requested
        # memory toolset still loads the built-in MEMORY.md/USER.md store
        # the fork writes through.
        skip_memory=True, skip_background_review=True,
    )


def _dream_task_cfg() -> dict:
    """The owner's background-review config, unchanged.

    Routing (``auxiliary.background_review.{provider,model}``) and
    ``extra_tools`` are the owner's existing choices and carry over.
    Dream adds no input-token cap of its own; a configured
    ``max_input_tokens`` carries over unchanged, and when none is
    configured the background-review context-derived budget applies
    downstream — removing Dream's old cap did not make the fork
    uncapped.
    """
    try:
        from agent.background_review import load_background_review_settings

        _enabled, task_cfg = load_background_review_settings()
    except Exception:
        task_cfg = {}
    return dict(task_cfg or {})


def _default_review_runner(home: Path, material: str) -> dict:
    from agent.background_review import (
        _MEMORY_ROUTING_BLOCK, run_background_review_once)

    parent = _build_parent_agent(home)
    try:
        return run_background_review_once(
            parent,
            [{"role": "user", "content": material},
             {"role": "assistant",
              "content": "Collected. I will synthesize across these items only."}],
            _DREAM_PROMPT + "\n\n" + _MEMORY_ROUTING_BLOCK,
            max_iterations=MAX_ITERATIONS,
            timeout_seconds=MAX_WALL_SECONDS,
            task_cfg=_dream_task_cfg(),
            review_memory=True,
        )
    finally:
        try:
            parent.close()
        except Exception:
            logger.debug("Dream: parent agent close failed", exc_info=True)


def run_dream(home: Path | str, *, now: Optional[float] = None,
              force: bool = False,
              review_runner: Optional[Callable[[Path, str], dict]] = None) -> dict:
    """Run one Dream review; returns the outcome dict (``report`` for DM).

    Skips without a model call when disabled (unless ``force``) or when
    the window holds no finished work. The cursor advances on success
    and on a no-work skip; on error it stays, so the next night retries
    the same window (bounded by the 72-hour window cap).
    """
    home = Path(home)
    until = float(now if now is not None else time.time())
    enabled, _configured = dream_settings(home)
    state = read_state(home)
    if not enabled and not force:
        return {"outcome": "disabled", "report": "", "tasks": 0, "sessions": 0}
    cursor = state.get("last_dream_at")
    since = float(cursor) if isinstance(cursor, (int, float)) and cursor > 0 \
        else until - 24 * 3600
    since = max(since, until - WINDOW_MAX_SECONDS)
    tasks = collect_completed_tasks(home, since, until)
    sessions = collect_sessions(home, since, until)
    if not tasks and not sessions:
        _write_state(home, {**state, "last_dream_at": until,
                            "last_outcome": "no_finished_work",
                            "last_run_at": until, "last_tasks": 0,
                            "last_sessions": 0})
        return {"outcome": "no_finished_work", "report": "",
                "tasks": 0, "sessions": 0}
    material = render_material(tasks, sessions, since, until)
    runner = review_runner or _default_review_runner
    try:
        result = runner(home, material)
    except Exception as e:
        logger.warning("Dream review failed: %s", e, exc_info=True)
        result = {"final_text": "", "actions": [], "usage": {},
                  "timed_out": False, "error": f"{type(e).__name__}: {e}"}
    final_text = str(result.get("final_text") or "").strip()
    actions = [str(a) for a in (result.get("actions") or [])]
    error = result.get("error")
    timed_out = bool(result.get("timed_out"))
    if final_text:
        append_lessons(home, final_text, when=until)
    if error and not final_text and not actions:
        outcome = "error"
    elif timed_out:
        outcome = "timed_out"
    else:
        outcome = "completed"
    new_state = {**state, "last_run_at": until, "last_outcome": outcome,
                 "last_tasks": len(tasks), "last_sessions": len(sessions),
                 "last_actions": actions}
    if outcome != "error":
        new_state["last_dream_at"] = until
    _write_state(home, new_state)
    if outcome == "error":
        report = (f"Dream Mode could not finish tonight ({error}). "
                  "No lessons were written; it will retry the same window "
                  "tomorrow night.")
    else:
        updates = "; ".join(actions) if actions else "none"
        report = (
            f"Dream Mode reviewed {len(tasks)} completed task(s) and "
            f"{len(sessions)} session(s) from the last day"
            + (" (stopped at the time cap; partial lessons kept)"
               if timed_out else "")
            + f".\nLessons updated: {LESSONS_DIRNAME}/{LESSONS_FILENAME}"
            + f"\nMemory/skill updates: {updates}")
    return {"outcome": outcome, "report": report, "tasks": len(tasks),
            "sessions": len(sessions), "actions": actions,
            "usage": result.get("usage") or {}}


# ── Cron scheduling ──────────────────────────────────────────────────

def _runner_script() -> str:
    import gateway

    repo_root = str(Path(gateway.__file__).resolve().parent.parent)
    return (
        '"""Generated by Hermes Dream settings; regenerated on change."""\n'
        "import os, sys\n"
        f"sys.path.insert(0, {repo_root!r})\n"
        "from hermes_constants import get_hermes_home\n"
        "from gateway.dream import run_dream\n"
        "report = run_dream(get_hermes_home())['report']\n"
        "if report:\n"
        "    print(report)\n"
    )


def write_runner_script(home: Path | str) -> Path:
    scripts = Path(home) / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    path = scripts / DREAM_SCRIPT_NAME
    path.write_text(_runner_script(), encoding="utf-8")
    return path


def _dream_jobs() -> list[dict]:
    from cron.jobs import load_jobs

    return [j for j in load_jobs() if j.get("name") == DREAM_JOB_NAME]


def sync_dream_job(home: Path | str, *, origin: Optional[dict] = None) -> Optional[dict]:
    """Make the cron job match config: enabled = one nightly job.

    The job is ``no_agent`` script mode; the script's stdout is the short
    DM report (empty on a no-work night, which delivers nothing). Runs
    under the profile home so cron storage is that profile's.
    """
    from gateway.run import _profile_runtime_scope

    home = Path(home)
    enabled, configured = dream_settings(home)
    with _profile_runtime_scope(home):
        existing = _dream_jobs()
        if not enabled:
            from cron.jobs import remove_job

            for job in existing:
                remove_job(job["id"])
            return None
        write_runner_script(home)
        hour, minute = configured.split(":")
        schedule = f"{int(minute)} {int(hour)} * * *"
        if existing:
            from cron.jobs import remove_job, update_job

            updates: dict[str, Any] = {
                "schedule": schedule, "script": DREAM_SCRIPT_NAME,
                "no_agent": True, "enabled": True, "state": "scheduled",
            }
            if origin:
                updates.update({"origin": origin, "deliver": "origin"})
            job = update_job(existing[0]["id"], updates)
            for extra in existing[1:]:
                remove_job(extra["id"])
            return job
        from cron.jobs import create_job

        return create_job(
            None, schedule, name=DREAM_JOB_NAME,
            deliver="origin" if origin else None, origin=origin,
            script=DREAM_SCRIPT_NAME, no_agent=True, enabled_toolsets=[],
        )


def main(argv: Optional[list[str]] = None) -> int:
    """``python -m gateway.dream run [--force]|status`` for manual use."""
    import argparse

    parser = argparse.ArgumentParser(prog="gateway.dream")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="Run one Dream review now")
    run.add_argument("--force", action="store_true",
                     help="Run even when Dream Mode is disabled")
    sub.add_parser("status", help="Show Dream settings and last run")
    args = parser.parse_args(argv)
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    if args.command == "status":
        enabled, configured = dream_settings(home)
        state = read_state(home)
        print(f"Dream Mode: {'enabled' if enabled else 'disabled'} "
              f"nightly at {configured}")
        if state.get("last_run_at"):
            stamp = datetime.fromtimestamp(
                float(state["last_run_at"])).strftime("%Y-%m-%d %H:%M")
            print(f"Last run: {stamp} ({state.get('last_outcome')}, "
                  f"{state.get('last_tasks', 0)} task(s), "
                  f"{state.get('last_sessions', 0)} session(s))")
        print(f"Lessons: {lessons_path(home)}")
        return 0
    outcome = run_dream(home, force=args.force)
    print(outcome["report"] or f"Dream Mode: {outcome['outcome']}.")
    return 0 if outcome["outcome"] != "error" else 1


if __name__ == "__main__":
    raise SystemExit(main())
