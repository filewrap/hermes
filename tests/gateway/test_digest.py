"""V3 item 6: digest sources, cursor, events, config, cron sync."""
import json
import sqlite3
import time

import pytest

from gateway.digest import (
    collect_and_advance_text, collect_digest, digest_time, parse_digest_time,
    read_cursor, record_digest_event, render_digest_html, render_digest_text,
    set_digest_time, sync_digest_job,
)


def _db(path, statements):
    conn = sqlite3.connect(path)
    for sql, rows in statements:
        conn.execute(sql)
        conn.executemany(sql.replace("CREATE TABLE", "INSERT INTO").split("(")[0]
                         + " VALUES (" + ",".join("?" * len(rows[0])) + ")", rows) if rows else None
    conn.commit()
    conn.close()


@pytest.fixture()
def home(tmp_path):
    (tmp_path / "config.yaml").write_text("digest: {}\n")
    logs = tmp_path / "logs"
    logs.mkdir()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    (logs / "errors.log").write_text(
        f"{stamp} ERROR gateway.run: Turn failed 1\n"
        f"{stamp} ERROR gateway.run: Turn failed 2\n")
    now = int(time.time())
    conn = sqlite3.connect(tmp_path / "kanban.db")
    conn.executescript(
        "CREATE TABLE tasks (id TEXT, title TEXT, status TEXT, completed_at INTEGER, block_kind TEXT);"
        "CREATE TABLE task_events (id INTEGER, task_id TEXT, created_at INTEGER);"
        "CREATE TABLE task_runs (id INTEGER, task_id TEXT, outcome TEXT, error TEXT, ended_at INTEGER);"
        "CREATE TABLE task_comments (id INTEGER, task_id TEXT, author TEXT, body TEXT, created_at INTEGER);")
    conn.executemany("INSERT INTO tasks VALUES (?,?,?,?,?)", [
        ("t1", "Ship digest", "done", now - 60, None),
        ("t2", "Waiting task", "blocked", None, "needs_input"),
        ("t3", "Broken task", "todo", None, None)])
    conn.execute("INSERT INTO task_events VALUES (1,'t2',?)", (now - 50,))
    conn.execute("INSERT INTO task_runs VALUES (1,'t3','failed','boom',?)", (now - 40,))
    conn.execute("INSERT INTO task_comments VALUES (1,'t1','owner','looks good',?)", (now - 30,))
    conn.commit(); conn.close()

    (tmp_path / "cron").mkdir()
    conn = sqlite3.connect(tmp_path / "cron" / "executions.db")
    conn.executescript(
        "CREATE TABLE executions (id TEXT, job_id TEXT, status TEXT, error TEXT, claimed_at TEXT, finished_at TEXT);"
        "CREATE TABLE cron_incidents (id TEXT PRIMARY KEY, job_id TEXT NOT NULL,"
        " error_sig TEXT NOT NULL, state TEXT NOT NULL,"
        " failure_type TEXT NOT NULL DEFAULT 'unknown', first_seen_at TEXT NOT NULL,"
        " last_seen_at TEXT NOT NULL, acked_at TEXT, alerted_at TEXT, closed_at TEXT,"
        " error TEXT NOT NULL, output_file TEXT);")
    from datetime import datetime
    iso = datetime.fromtimestamp(now - 20).astimezone().isoformat()
    conn.execute("INSERT INTO executions VALUES ('e1','j1','failed','nope',?,?)", (iso, iso))
    conn.execute("INSERT INTO cron_incidents VALUES ('i1','j1','sig','detected','auth',?,?,"
                 "NULL,NULL,NULL,'401',NULL)", (iso, iso))
    conn.commit(); conn.close()
    (tmp_path / "cron" / "jobs.json").write_text(json.dumps(
        [{"id": "j1", "name": "Nightly sync"}]))

    conn = sqlite3.connect(tmp_path / "state.db")
    conn.execute("CREATE TABLE sessions (id TEXT, source TEXT, model TEXT, started_at REAL,"
                 " last_activity_at REAL, message_count INTEGER, input_tokens INTEGER, output_tokens INTEGER)")
    conn.execute("INSERT INTO sessions VALUES ('s1','telegram','model-a',?,?,5,100,50)",
                 (now - 100, now - 10))
    conn.commit(); conn.close()

    (tmp_path / "auth.json").write_text(json.dumps({"credential_pool": {
        "prov-a": [{"status": "exhausted", "cooldown_kind": "rate_limit",
                    "last_error_reset_at": now + 3600, "access_token": "SECRET"}]}}))
    record_digest_event(tmp_path, "sync", "Upstream sync landed", detail="242 commits")
    return tmp_path


def test_parse_and_config_round_trip(home):
    assert parse_digest_time("9:05") == "09:05"
    assert parse_digest_time("24:00") is None
    assert digest_time(home) is None
    assert set_digest_time(home, "09:00") == "09:00"
    assert digest_time(home) == "09:00"
    set_digest_time(home, None)
    assert digest_time(home) is None
    with pytest.raises(ValueError):
        set_digest_time(home, "nine")


def test_collect_all_sources(home):
    data = collect_digest(home, since=time.time() - 3600)
    text = render_digest_text(data)
    for expected in ("2× ERROR Turn failed", "Completed: Ship digest",
                     "Blocked: Waiting task", "Failed (failed): Broken task",
                     "looks good", "Nightly sync", "Open incident",
                     "prov-a", "model-a", "Upstream sync landed"):
        assert expected in text, expected
    assert "SECRET" not in text
    html = render_digest_html(data)
    assert "Digest" in html and "/digest" in html and "SECRET" not in html


def test_cursor_advances_and_window_empties(home):
    text = collect_and_advance_text(home, kind="manual")
    assert "Ship digest" in text
    assert read_cursor(home) is not None
    again = collect_and_advance_text(home, kind="manual")
    assert "Ship digest" not in again


def test_sync_digest_job_create_and_remove(home):
    set_digest_time(home, "09:30")
    origin = {"platform": "telegram", "chat_id": "42", "user_id": "42",
              "chat_name": None, "thread_id": None, "scope_id": None}
    job = sync_digest_job(home, origin=origin)
    assert job is not None and job["name"] == "Hermes digest"
    assert job["deliver"] == "origin" and job["origin"]["chat_id"] == "42"
    assert (home / "scripts" / "hermes_digest_collect.py").is_file()
    # Idempotent update, not a second job.
    job2 = sync_digest_job(home, origin=origin)
    assert job2["id"] == job["id"]
    set_digest_time(home, None)
    assert sync_digest_job(home) is None
    jobs = json.loads((home / "cron" / "jobs.json").read_text())
    names = [j.get("name") for j in (jobs if isinstance(jobs, list) else jobs["jobs"])]
    assert "Hermes digest" not in names
