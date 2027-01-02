"""Tests for hermes_cli/wakeups.py — agent-scheduled one-shot session wakeups (schedule_wakeup tool)."""

from __future__ import annotations

import time

import pytest


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    from pathlib import Path

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_cli.goals import manager as goals

    goals._DB_CACHE.clear()
    yield home
    goals._DB_CACHE.clear()


def test_resolve_due_at_clamps_delay_and_rejects_past_when():
    from hermes_cli.wakeups import MAX_DELAY_SECONDS, MIN_DELAY_SECONDS, resolve_due_at

    now = 1_000_000.0
    due, err, note = resolve_due_at(delay="3", now=now)
    assert err is None and due == now + MIN_DELAY_SECONDS and "minimum" in note
    due, err, note = resolve_due_at(delay="30d", now=now)
    assert err is None and due == now + MAX_DELAY_SECONDS and "7-day" in note
    assert resolve_due_at(delay="1h30m", now=now)[0] == now + 5400
    assert resolve_due_at(when="2020-01-01T00:00:00Z", now=time.time())[1] == "`when` is not in the future"
    assert resolve_due_at(now=now)[1]  # neither given
    assert resolve_due_at(delay="5m", when="2030-01-01T00:00:00Z", now=now)[1]  # both given


def test_due_prompt_claims_once_and_abandon_rearms(hermes_home):
    """A due wakeup is removed from the persisted set BEFORE its turn runs (no double fire across
    pollers); a dispatch that never started a turn puts it back so it fires on the next idle poll."""
    from hermes_cli.wakeups import MAX_PER_SESSION, WakeupManager

    mgr = WakeupManager("wk-sid")
    now = time.time()
    wakeup, err, _ = mgr.schedule("re-check CI", delay="10s", reason="ci", now=now - 60)
    assert err is None and wakeup is not None
    later, _, _ = mgr.schedule("far future", delay="1d", now=now)
    assert WakeupManager("wk-sid").load().pending[0].id == wakeup.id  # sorted by due time

    prompt = mgr.due_prompt(now)
    assert prompt and "re-check CI" in prompt and wakeup.id in prompt and "ci" in prompt
    assert WakeupManager("wk-sid").due_prompt(now) is None  # claimed — a second poller sees nothing due
    assert [w.id for w in mgr.load().pending] == [later.id]

    assert mgr.abandon_fire() is True
    assert [w.id for w in mgr.load().pending] == [wakeup.id, later.id]
    assert mgr.abandon_fire() is False  # a claim re-arms exactly once

    assert mgr.cancel(wakeup.id) is True and mgr.cancel(wakeup.id) is False
    for _ in range(MAX_PER_SESSION - 1):
        assert mgr.schedule("x", delay="1h")[1] is None
    assert "maximum" in mgr.schedule("one too many", delay="1h")[1]


def test_wakeup_persists_across_managers_and_lists_sessions(hermes_home):
    """Save/load/list round-trip through the real Persistence store handle: a wakeup
    scheduled by one manager is visible to a fresh manager, list_sessions_with_wakeups
    finds the session, and store_has_pending_wakeup agrees. Regression for the
    get_meta breakage — the old SessionDB calls raised AttributeError on the handle."""
    from hermes_cli.goals import manager as goals
    from hermes_cli.wakeups import (
        WakeupManager,
        list_sessions_with_wakeups,
        store_has_pending_wakeup,
    )

    db = goals._get_session_db()
    assert db is not None
    assert store_has_pending_wakeup(db) is False

    now = time.time()
    mgr = WakeupManager("list-sid")
    wakeup, err, _ = mgr.schedule("ping me", delay="10s", now=now - 60)
    assert err is None and wakeup is not None
    other = WakeupManager("other-sid")
    later, err, _ = other.schedule("later", delay="1d", now=now)
    assert err is None and later is not None

    # Fresh managers see the persisted rows.
    assert [w.id for w in WakeupManager("list-sid").load().pending] == [wakeup.id]
    assert [w.id for w in WakeupManager("other-sid").load().pending] == [later.id]
    assert set(list_sessions_with_wakeups()) == {"list-sid", "other-sid"}
    assert store_has_pending_wakeup(db) is True

    # Clearing one session drops it from the listing; clearing both empties it.
    assert WakeupManager("list-sid").clear() == 1
    assert list_sessions_with_wakeups() == ["other-sid"]
    assert WakeupManager("other-sid").clear() == 1
    assert list_sessions_with_wakeups() == []
    assert store_has_pending_wakeup(db) is False


def test_claim_due_returns_wakeup_and_rearms(hermes_home):
    """claim_due() is the gateway's handle on a due wakeup: it claims (removes) the earliest
    due wakeup and returns the Wakeup itself, so the admission identity can carry the wakeup
    id; abandon_fire() re-arms it. The authority lane never asked WakeupManager for anything,
    so due wakeups loaded fine and fired never — this is the API that lane needs."""
    from hermes_cli.wakeups import WakeupManager

    mgr = WakeupManager("claim-sid")
    now = time.time()
    wakeup, err, _ = mgr.schedule("re-check CI", delay="10s", reason="ci", now=now - 60)
    assert err is None and wakeup is not None
    later, _, _ = mgr.schedule("far future", delay="1d", now=now)

    claimed = mgr.claim_due(now)
    assert claimed is not None and claimed.id == wakeup.id and claimed.prompt == "re-check CI"
    assert WakeupManager("claim-sid").claim_due(now) is None  # claimed — a second poller sees nothing due
    assert [w.id for w in mgr.load().pending] == [later.id]

    assert mgr.abandon_fire() is True
    assert [w.id for w in mgr.load().pending] == [wakeup.id, later.id]
    assert mgr.claim_due(now).id == wakeup.id


def test_reminder_carries_text_and_link_and_fires_as_user_message(hermes_home):
    """kind='reminder' rides the same engine: the reminder text/link is stored verbatim,
    survives a reload, lists with its kind, and the fire turn tells the agent to message
    the user in this conversation with it — not the self-wakeup 'no one present' wording."""
    from hermes_cli.wakeups import WakeupManager

    mgr = WakeupManager("rem-sid")
    now = time.time()
    text = "Call the bank about the card — https://example.com/cards"
    reminder, err, _ = mgr.schedule(text, delay="10s", kind="reminder", now=now - 60)
    assert err is None and reminder is not None and reminder.is_reminder
    assert reminder.summary(now=now)["kind"] == "reminder"
    assert reminder.summary(now=now)["prompt"] == text

    # Persisted kind survives a fresh manager; list/cancel work on reminders.
    pending = WakeupManager("rem-sid").load().pending
    assert [w.kind for w in pending] == ["reminder"]
    assert "reminder:" in mgr.status_line()

    prompt = mgr.due_prompt(now)
    assert prompt and text in prompt and "[Reminder " in prompt
    assert "Message the user in this conversation now" in prompt
    assert "no one is necessarily present" not in prompt

    again, err, _ = mgr.schedule("later reminder", delay="1h", kind="reminder", now=now)
    assert err is None and again is not None
    assert mgr.cancel(again.id) is True and mgr.cancel(again.id) is False
    assert mgr.load().pending == []

    # Unknown kinds are refused, not silently stored as wakeups.
    bad, err, _ = mgr.schedule("x", delay="1h", kind="alarm", now=now)
    assert bad is None and "unknown kind" in err


def test_legacy_wakeup_row_without_kind_loads_as_wakeup(hermes_home):
    """Rows stored before reminders existed have no kind field: they load as plain
    wakeups and keep the self-wakeup fire wording."""
    import json

    from hermes_cli.wakeups import WakeupList

    now = time.time()
    raw = json.dumps({"pending": [{
        "id": "wk_legacy1", "prompt": "re-check CI", "due_at": now - 5,
        "created_at": now - 65, "reason": "ci",
    }]})
    pending = WakeupList.from_json(raw).pending
    assert len(pending) == 1 and pending[0].kind == "wakeup" and not pending[0].is_reminder
    rendered = pending[0].render_prompt(now)
    assert "[Scheduled wakeup wk_legacy1" in rendered
    assert "no one is necessarily present" in rendered


def test_schedule_wakeup_tool_reminder_list_and_cancel(hermes_home, monkeypatch):
    """Through the tool surface: schedule a reminder with a link, see it in list with
    kind='reminder', cancel it; a plain schedule still defaults to kind='wakeup'."""
    import json

    from tools.schedule_wakeup_tool import schedule_wakeup_tool

    monkeypatch.setenv("HERMES_SESSION_ID", "tool-rem-sid")
    monkeypatch.delenv("HERMES_CRON_SESSION", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)

    text = "Submit the form — https://example.com/form"
    out = json.loads(schedule_wakeup_tool(prompt=text, delay="30m", kind="reminder"))
    assert out["scheduled"] is True and out["kind"] == "reminder" and out["prompt"] == text

    listed = json.loads(schedule_wakeup_tool(action="list"))
    assert listed["count"] == 1
    assert listed["pending"][0]["id"] == out["id"]
    assert listed["pending"][0]["kind"] == "reminder"
    assert listed["pending"][0]["prompt"] == text

    cancelled = json.loads(schedule_wakeup_tool(action="cancel", wakeup_id=out["id"]))
    assert cancelled["cancelled"] is True
    assert json.loads(schedule_wakeup_tool(action="list"))["count"] == 0

    plain = json.loads(schedule_wakeup_tool(prompt="re-check CI", delay="30m"))
    assert plain["scheduled"] is True and plain["kind"] == "wakeup"


def test_reminder_guidance_gated_on_tool_and_loading_unchanged():
    """The instructions line names the reminder tool only when schedule_wakeup is in the
    session's tools; the tool itself stays a direct core tool (never deferred by default)."""
    from types import SimpleNamespace

    from agent.system_prompt import _tool_guidance_block
    from tools.deferral import default_direct_core_tools
    from tools.toolsets import _HERMES_CORE_TOOLS

    with_tool = _tool_guidance_block(SimpleNamespace(valid_tool_names={"schedule_wakeup"}))
    assert with_tool and "reminder tool" in with_tool and "kind='reminder'" in with_tool
    without_tool = _tool_guidance_block(SimpleNamespace(valid_tool_names={"terminal"}))
    assert not without_tool or "reminder tool" not in without_tool

    assert "schedule_wakeup" in _HERMES_CORE_TOOLS
    assert "schedule_wakeup" in default_direct_core_tools()
