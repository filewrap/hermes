"""No provider, credentials, Telegram account or network is required."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gateway.delegation_request import KEY, mark_inbound, run_scoped_conversation
from agent.subagents.run_grants import scope_of

HEADER = (
    "Delegate this run: use audit,check; depth 2; up to 50 workers; configured rates"
)
TASK = "Read the two fixtures and return a single discrepancy report."
RAW = HEADER + "\n" + TASK


def fixtures(text=RAW, checker=True, *, modify=None):
    sid = "5"
    source = SimpleNamespace(
        chat_id=sid,
        user_id=sid,
        platform="telegram",
        chat_type="dm",
        thread_id="10",
        profile="demo",
        is_bot=False,
    )
    adapter = SimpleNamespace(_is_owner_user=lambda actor, source: checker)
    msg = SimpleNamespace(message=text, id=73, sender_id=5)
    if modify:
        modify(source, msg)
    metadata = {}
    mark_inbound(
        metadata,
        adapter=adapter,
        source=source,
        message=msg,
        messages=[msg],
        edit_revision=None,
    )
    options = [
        {
            "name": a,
            "description": "test alias",
            "model": "tiny",
            "provider": p,
            "base_url": f"https://{p}.invalid/v1",
        }
        for a, p in [("audit", "first"), ("check", "second")]
    ]
    ctx = SimpleNamespace(
        event_metadata=metadata,
        user_config={"delegation": {"backends": {"model_map": {"options": options}}}},
        source=source,
        inbound_message_id="73",
        title_user_message=text,
        persist_user_display_kind=None,
        scheduled_heartbeat=False,
    )
    turn = SimpleNamespace(
        _ctx=ctx, _runner=SimpleNamespace(_delivery_adapter_for=lambda s: adapter)
    )
    return turn, options


class Agent:
    def __init__(self):
        self.calls = []

    def run_conversation(self, text, **kwargs):
        self.calls.append((text, scope_of(self), kwargs))
        return {"completed": True}


def test_one_telegram_request_scopes_exact_aliases_without_mutating_defaults(
    monkeypatch,
):
    monkeypatch.delenv("HERMES_STRICT_FREE_ONLY", raising=False)
    turn, _ = fixtures()
    before = json.dumps(turn._ctx.user_config, sort_keys=True)
    agent = Agent()
    result = run_scoped_conversation(turn, agent, RAW, {})
    assert result["completed"] and not scope_of(agent)
    prompt, scope, kwargs = agent.calls[0]
    assert scope.aliases == frozenset({"audit", "check"})
    assert scope.grant.max_depth == 2 and scope.grant.max_tasks == 50
    assert "run_route" in prompt and kwargs["persist_user_message"] == RAW
    assert json.dumps(turn._ctx.user_config, sort_keys=True) == before
    assert scope.grant._active is False
    assert (
        run_scoped_conversation(turn, agent, RAW, {})["failed"]
        and len(agent.calls) == 1
    )


@pytest.mark.parametrize(
    "case",
    [
        "forward",
        "other",
        "group",
        "stale",
        "restored",
        "replay",
        "bot",
        "unknown",
        "wrong-id",
        "no-owner",
        "empty",
        "incomplete",
        "restricted",
        "free-unpriced",
    ],
)
def test_decline_without_running_default_model(case, monkeypatch):
    monkeypatch.delenv("HERMES_STRICT_FREE_ONLY", raising=False)
    actions = {
        "forward": lambda s, m: setattr(m, "fwd_from", 42),
        "other": lambda s, m: setattr(m, "sender_id", 6),
        "group": lambda s, m: setattr(s, "chat_type", "group"),
        "bot": lambda s, m: setattr(s, "is_bot", True),
    }
    text = RAW
    if case == "free-unpriced":
        text = text.replace("configured rates", "free only")
    if case == "empty":
        text = HEADER
    if case == "incomplete":
        text = text.replace("; depth 2", "")
    turn, rows = fixtures(text, checker=case != "no-owner", modify=actions.get(case))
    if case == "wrong-id":
        turn._ctx.inbound_message_id = "74"
    if case == "stale":
        turn._ctx.source.thread_id = "11"
    if case == "restored":
        turn._ctx.event_metadata = json.loads(json.dumps(turn._ctx.event_metadata))
    if case == "replay":
        turn._ctx.persist_user_display_kind = "internal_notification"
    if case == "unknown":
        rows.pop()
    if case == "restricted":
        rows[0]["toolsets"] = ["read-file"]
    agent = Agent()
    assert (
        run_scoped_conversation(turn, agent, text, {})["failed"] and agent.calls == []
    )


def test_free_only_succeeds_only_on_existing_guarded_route(monkeypatch):
    monkeypatch.setenv("HERMES_STRICT_FREE_ONLY", "1")
    text = RAW.replace("audit,check", "audit").replace("configured rates", "free only")
    turn, rows = fixtures(text)
    rows[0].update(provider="openrouter", model="openrouter/free")
    rows[0].pop("base_url")
    agent = Agent()
    assert run_scoped_conversation(turn, agent, text, {})["completed"]
    assert (
        agent.calls[0][1].grant.routes["audit"].base_url
        == "https://openrouter.ai/api/v1"
    )


def test_ordinary_calls_unmodified():
    turn, _ = fixtures("Can you read this file?")
    agent = Agent()
    assert KEY not in turn._ctx.event_metadata
    assert run_scoped_conversation(turn, agent, ["native message"], {"task_id": 7})[
        "completed"
    ]
    assert agent.calls == [(["native message"], None, {"task_id": 7})]
