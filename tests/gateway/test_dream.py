"""V3 item 7: Dream Mode config, material, gate, run, lessons, cron sync."""
import json
import sqlite3
import time

import pytest

from gateway.dream import (
    delete_lessons,
    dream_settings, lessons_path, read_lessons, read_state, render_material,
    collect_completed_tasks, collect_sessions, run_dream, set_dream_enabled,
    set_dream_time, sync_dream_job,
)


@pytest.fixture()
def home(tmp_path):
    (tmp_path / "config.yaml").write_text("dream: {}\n")
    now = int(time.time())
    conn = sqlite3.connect(tmp_path / "kanban.db")
    conn.executescript(
        "CREATE TABLE tasks (id TEXT, title TEXT, status TEXT, result TEXT,"
        " goal_mode INTEGER, completed_at INTEGER);"
        "CREATE TABLE task_runs (id INTEGER, task_id TEXT, summary TEXT,"
        " ended_at INTEGER);")
    conn.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?)", [
        ("t1", "Ship digest", "done", "digest shipped", 0, now - 60),
        ("t2", "Goal task", "done", "verified result", 1, now - 50),
        ("t3", "Still running", "running", None, 0, None),
        ("t4", "Old done", "done", "long ago", 0, now - 10 * 24 * 3600)])
    conn.execute("INSERT INTO task_runs VALUES (1,'t1','run summary text',?)",
                 (now - 55,))
    conn.commit(); conn.close()

    conn = sqlite3.connect(tmp_path / "state.db")
    conn.executescript(
        "CREATE TABLE sessions (id TEXT, source TEXT, title TEXT, model TEXT,"
        " started_at REAL, last_activity_at REAL, message_count INTEGER,"
        " tool_call_count INTEGER);"
        "CREATE TABLE messages (id INTEGER, session_id TEXT, role TEXT,"
        " content TEXT, timestamp REAL);")
    conn.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?)", [
        ("s1", "telegram", "Fix the build", "model-a", now - 300, now - 30, 9, 4),
        ("s2", "telegram", "Plain chat", "model-a", now - 200, now - 20, 3, 0),
        ("s3", "cron", "Digest job", "model-a", now - 100, now - 10, 2, 5)])
    conn.executemany("INSERT INTO messages VALUES (?,?,?,?,?)", [
        (1, "s1", "user", "fix the build please", now - 300),
        (2, "s1", "assistant", "build fixed and pushed", now - 30)])
    conn.commit(); conn.close()
    return tmp_path


def test_config_default_off_and_round_trip(home):
    assert dream_settings(home) == (False, "03:00")
    assert set_dream_enabled(home, True) == (True, "03:00")
    assert set_dream_time(home, "2:15") == "02:15"
    # Editing time keeps the enabled state; disabling keeps the time.
    assert dream_settings(home) == (True, "02:15")
    assert set_dream_enabled(home, False) == (False, "02:15")
    with pytest.raises(ValueError):
        set_dream_time(home, "night")


def test_collect_labels_worker_claimed_vs_judge_verified(home):
    now = time.time()
    tasks = collect_completed_tasks(home, now - 3600, now)
    assert [t["id"] for t in tasks] == ["t1", "t2"]
    sessions = collect_sessions(home, now - 3600, now)
    # Plain chat (no tool work) and cron sessions are not finished work.
    assert [s["id"] for s in sessions] == ["s1"]
    material = render_material(tasks, sessions, now - 3600, now)
    assert "worker-claimed done" in material
    assert "goal-mode, judge-verified" in material
    assert "run summary text" in material
    assert "fix the build please" in material
    assert "Still running" not in material and "Old done" not in material


def test_disabled_and_no_work_skip_without_model_call(home):
    calls = []
    runner = lambda h, m: calls.append(m) or {"final_text": "x", "actions": []}
    assert run_dream(home, review_runner=runner)["outcome"] == "disabled"
    set_dream_enabled(home, True)
    # Cursor far in the future empties the window: no finished work.
    (home / "dream_state.json").write_text(
        json.dumps({"last_dream_at": time.time() + 3600}))
    outcome = run_dream(home, review_runner=runner)
    assert outcome["outcome"] == "no_finished_work"
    assert outcome["report"] == ""
    assert calls == []


def test_run_writes_lessons_state_and_short_report(home):
    set_dream_enabled(home, True)
    seen = {}

    def runner(h, material):
        seen["material"] = material
        return {"final_text": "Patterns: verify before claiming.",
                "actions": ["Memory updated"], "usage": {"input_tokens": 10},
                "timed_out": False, "error": None}

    outcome = run_dream(home, review_runner=runner)
    assert outcome["outcome"] == "completed"
    assert outcome["tasks"] == 2 and outcome["sessions"] == 1
    assert "Ship digest" in seen["material"]
    assert "Dream Mode reviewed 2 completed task(s) and 1 session(s)" \
        in outcome["report"]
    assert "Memory updated" in outcome["report"]
    assert "Patterns: verify before claiming." in read_lessons(home)
    state = read_state(home)
    assert state["last_outcome"] == "completed"
    assert state["last_dream_at"] > 0
    # Second run the same night: cursor advanced, nothing new to review.
    assert run_dream(home, review_runner=runner)["outcome"] == "no_finished_work"
    # Lessons are owner-deletable.
    assert delete_lessons(home) is True
    assert not lessons_path(home).exists()
    assert delete_lessons(home) is False


def test_error_keeps_cursor_for_retry(home):
    set_dream_enabled(home, True)
    runner = lambda h, m: {"final_text": "", "actions": [], "usage": {},
                           "timed_out": False, "error": "RuntimeError: boom"}
    outcome = run_dream(home, review_runner=runner)
    assert outcome["outcome"] == "error"
    assert "could not finish" in outcome["report"]
    assert "last_dream_at" not in read_state(home)
    assert read_lessons(home) == ""


def test_material_is_bounded(home):
    tasks = [{"id": f"t{i}", "title": "x" * 500, "result": "y" * 5000,
              "goal_mode": 0, "run_summary": None} for i in range(200)]
    material = render_material(tasks, [], time.time() - 3600, time.time())
    assert len(material) <= 60_100
    assert "truncated at the Dream cap" in material


def test_sync_dream_job_create_update_remove(home):
    origin = {"platform": "telegram", "chat_id": "42", "user_id": "42",
              "chat_name": None, "thread_id": None, "scope_id": None}
    # Disabled by default: no job.
    assert sync_dream_job(home, origin=origin) is None
    set_dream_enabled(home, True)
    set_dream_time(home, "03:30")
    job = sync_dream_job(home, origin=origin)
    assert job is not None and job["name"] == "Hermes dream"
    assert job["no_agent"] is True
    assert job["script"] == "hermes_dream_run.py"
    assert job["deliver"] == "origin" and job["origin"]["chat_id"] == "42"
    assert (home / "scripts" / "hermes_dream_run.py").is_file()
    # Idempotent update, not a second job.
    job2 = sync_dream_job(home, origin=origin)
    assert job2["id"] == job["id"]
    set_dream_enabled(home, False)
    assert sync_dream_job(home) is None
    jobs = json.loads((home / "cron" / "jobs.json").read_text())
    names = [j.get("name") for j in (jobs if isinstance(jobs, list) else jobs["jobs"])]
    assert "Hermes dream" not in names


def test_dream_adds_no_input_token_cap(monkeypatch):
    import gateway.dream as dream
    assert not hasattr(dream, "MAX_INPUT_TOKENS")
    monkeypatch.setattr(
        "agent.background_review.load_background_review_settings",
        lambda: (True, {"provider": "x"}))
    assert dream._dream_task_cfg() == {"provider": "x"}
