"""Updates inbox lifecycle contracts (owner design 2026-11-23)."""
from __future__ import annotations

import json
from types import SimpleNamespace

from gateway import updates

DAY = 86400
T0 = 1_800_000_000.0


def _record(home, body="hello body", **kw):
    return updates.record_update(home, source="email", body=body,
                                 sender="a@example.com", now=T0, **kw)


def test_pointer_only_until_opened_then_done(tmp_path):
    item = _record(tmp_path, body="secret full content here")
    line = updates.pointer_line(tmp_path, now=T0)
    assert "1 pending update" in line
    assert "secret" not in line
    listed = updates.list_updates(tmp_path, now=T0)
    assert listed[0]["id"] == item["id"]
    assert "body" not in listed[0]
    opened = updates.open_update(tmp_path, item["id"], now=T0 + 60)
    assert opened["body"] == "secret full content here"
    assert opened["state"] == "done"
    assert updates.pointer_line(tmp_path, now=T0 + 60) is None


def test_pending_never_disappears_and_drafts_after_three_days(tmp_path):
    item = _record(tmp_path)
    assert updates.status(tmp_path, now=T0 + 2 * DAY)["counts"]["pending"] == 1
    counts = updates.status(tmp_path, now=T0 + 3 * DAY)["counts"]
    assert counts["pending"] == 0
    assert counts["draft"] == 1
    assert counts["done"] == 0
    opened = updates.open_update(tmp_path, item["id"], now=T0 + 4 * DAY)
    assert opened["state"] == "done"


def test_reject_spam_on_sight_without_opening(tmp_path):
    item = _record(tmp_path)
    rejected = updates.reject_update(tmp_path, item["id"], now=T0)
    assert rejected["state"] == "rejected"
    assert updates.open_update(tmp_path, item["id"], now=T0)["error"]


def test_defer_returns_to_pending_and_hides_until_due(tmp_path):
    item = _record(tmp_path)
    updates.open_update(tmp_path, item["id"], now=T0)
    deferred = updates.defer_update(tmp_path, item["id"], defer_until=T0 + 7200, now=T0)
    assert deferred["state"] == "pending"
    assert updates.pointer_line(tmp_path, now=T0 + 60) is None
    assert "1 pending update" in updates.pointer_line(tmp_path, now=T0 + 7201)


def test_claim_backpressure_and_daily_cap(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "updates:\n  daily_act_cap: 1\n", encoding="utf-8")
    first = _record(tmp_path, body="one")
    _record(tmp_path, body="two", message_id="m2")
    claimed = updates.claim_next(tmp_path, now=T0)
    assert claimed["id"] == first["id"]
    assert claimed["current"] is True
    blocked = updates.claim_next(tmp_path, now=T0)
    assert "backpressure" in blocked["error"]
    updates.complete_update(tmp_path, first["id"], now=T0)
    capped = updates.claim_next(tmp_path, now=T0)
    assert "cap" in capped["error"]
    tomorrow = updates.claim_next(tmp_path, now=T0 + DAY)
    assert tomorrow["body"] == "two"


def test_record_dedupes_on_source_and_message_id(tmp_path):
    _record(tmp_path, message_id="m1")
    again = _record(tmp_path, message_id="m1")
    assert again["duplicate"] is True
    assert updates.status(tmp_path, now=T0)["counts"]["pending"] == 1


def test_ingest_diverts_configured_platform_only(tmp_path):
    def event(platform):
        return SimpleNamespace(
            text="inbound content", message_id="x1", media_urls=[],
            source=SimpleNamespace(platform=SimpleNamespace(value=platform),
                                   user_name="peer", user_id="peer", chat_id="c1"))

    assert updates.maybe_ingest_event(tmp_path, event("email")) is True
    assert updates.maybe_ingest_event(tmp_path, event("telegram")) is False
    assert updates.maybe_ingest_event(tmp_path, event("relay")) is False
    listed = updates.list_updates(tmp_path)
    assert [i["source"] for i in listed] == ["email"]
    assert "body" not in listed[0]


def test_tool_list_open_reject_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from tools.updates_tool import updates_tool

    added = json.loads(updates_tool(action="add", source="relay",
                                    summary="peer sent a thing", body="full text"))
    update_id = added["recorded"]["id"]
    listed = json.loads(updates_tool(action="list"))
    assert listed["count"] == 1
    assert "full text" not in json.dumps(listed)
    opened = json.loads(updates_tool(action="open", update_id=update_id))
    assert opened["body"] == "full text"
    assert opened["state"] == "done"
