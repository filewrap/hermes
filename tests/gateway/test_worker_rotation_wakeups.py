"""A scheduled wakeup survives worker rotation: the owner-side publish migration carries
``wakeups:<parent>`` to ``wakeups:<child>``, like goal/heartbeat/loop. The worker-side compression
path must not open state.db itself (see test_worker_rotation_execution), so the owner moves the
wakeups atomically with child publication."""

import sqlite3

import pytest

from hermes_cli.goals import GoalState
from hermes_cli.heartbeat import HeartbeatState
from hermes_cli.loops import LoopState
from hermes_cli.wakeups import Wakeup, WakeupList
from hermes_state_worker_compression import _migrate_worker_automation as _migrate_legacy
from persistence.sqlite.workers._compression import _migrate_worker_automation as _migrate_sqlite

PARENT = "parent-session"
CHILD = "child-session"


def _wakeup(wid, due):
    return Wakeup(id=wid, prompt="wake me", due_at=due, created_at=due - 60)


class _Holder:
    """Minimal state_meta holder: set_meta writes through the receipt's connection."""

    def __init__(self, conn):
        self._conn = conn

    def set_meta(self, key, value, cursor=None):
        (cursor or self._conn).execute(
            "INSERT INTO state_meta(key, value) VALUES(?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value))


@pytest.fixture(params=[_migrate_sqlite, _migrate_legacy], ids=["sqlite", "legacy"])
def migrate(request):
    return request.param


@pytest.fixture()
def store():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE state_meta(key TEXT PRIMARY KEY, value TEXT)")
    holder = _Holder(conn)
    yield conn, holder
    conn.close()


def _read_wakeups(conn, key):
    row = conn.execute("SELECT value FROM state_meta WHERE key=?", (key,)).fetchone()
    return WakeupList.from_json(row[0]) if row else None


def test_migrates_pending_wakeups_to_child_and_empties_parent(migrate, store):
    conn, holder = store
    # The other automation families move too; the wakeup move must not disturb them.
    holder.set_meta(f"goal:{PARENT}", GoalState(goal="ship it").to_json())
    holder.set_meta(f"heartbeat:{PARENT}", HeartbeatState(prompt="ping", interval_seconds=60).to_json())
    holder.set_meta(f"loop:{PARENT}", LoopState(prompt="tick").to_json())
    holder.set_meta(f"wakeups:{PARENT}",
                    WakeupList(pending=[_wakeup("w1", 1000.0), _wakeup("w2", 2000.0)]).to_json())
    migrate(holder, conn, PARENT, CHILD)
    moved = _read_wakeups(conn, f"wakeups:{CHILD}")
    assert moved is not None and [w.id for w in moved.pending] == ["w1", "w2"]
    assert _read_wakeups(conn, f"wakeups:{PARENT}").pending == []
    assert conn.execute("SELECT value FROM state_meta WHERE key=?", (f"goal:{CHILD}",)).fetchone() is not None
    assert conn.execute("SELECT value FROM state_meta WHERE key=?", (f"heartbeat:{CHILD}",)).fetchone() is not None
    assert conn.execute("SELECT value FROM state_meta WHERE key=?", (f"loop:{CHILD}",)).fetchone() is not None


def test_merges_into_child_existing_wakeups_without_duplicates(migrate, store):
    conn, holder = store
    holder.set_meta(f"wakeups:{PARENT}",
                    WakeupList(pending=[_wakeup("w1", 1000.0), _wakeup("w2", 2000.0)]).to_json())
    holder.set_meta(f"wakeups:{CHILD}", WakeupList(pending=[_wakeup("w2", 2000.0), _wakeup("w3", 3000.0)]).to_json())
    migrate(holder, conn, PARENT, CHILD)
    moved = _read_wakeups(conn, f"wakeups:{CHILD}")
    assert moved is not None and [w.id for w in moved.pending] == ["w1", "w2", "w3"]
    assert _read_wakeups(conn, f"wakeups:{PARENT}").pending == []


def test_leaves_sessions_without_wakeups_alone(migrate, store):
    conn, holder = store
    migrate(holder, conn, PARENT, CHILD)
    assert _read_wakeups(conn, f"wakeups:{CHILD}") is None
    holder.set_meta(f"wakeups:{PARENT}", WakeupList(pending=[]).to_json())
    migrate(holder, conn, PARENT, CHILD)
    assert _read_wakeups(conn, f"wakeups:{CHILD}") is None
