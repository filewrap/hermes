"""Offline lifecycle tests; no model credentials/network/Telegram account."""
import asyncio
import json
import threading
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from gateway.swarm_observer import SwarmObserver
from gateway.worker_run_status import WorkerRunStatus


def _ctx(chat="100", topic="10", actor="5", message="90"):
    return NS(source=NS(platform="telegram", chat_type="dm", thread_id=topic, chat_id=chat,
                        user_id=actor, profile="home"), inbound_message_id=message,
              event_message_id="88", session_key="session")


def _origin(obs, ctx=None):
    return WorkerRunStatus.from_turn(NS(_swarm_observer=obs), ctx or _ctx())


def test_wave_of_fifty_nested_identity_working_queued_and_429_recovery():
    from agent.subagents.progress import _build_child_progress_callback
    from agent.turn_api_error import _worker_http_status
    from gateway.run_turn_runner import TurnRunner

    async def check():
        loop = asyncio.get_running_loop()
        obs = SwarmObserver()
        obs.refresh_dirty = AsyncMock()
        turn = TurnRunner.__new__(TurnRunner)
        turn._ctx = ctx = _ctx()
        ctx._loop_for_step = loop
        turn._runner = NS(_swarm_observer=obs)
        run = turn._worker_status = WorkerRunStatus.from_turn(turn._runner, ctx)
        root = NS(tool_progress_callback=turn.progress_callback, session_id="root")
        children = [_build_child_progress_callback(i, f"Check section {i}", root, 50,
            subagent_id=f"s{i}", depth=0, session_ref={"provider": "lake", "model": "A"})
            for i in range(50)]
        for cb in children:
            cb("subagent.spawn_requested")
        children[0]("subagent.start")
        nested = _build_child_progress_callback(0, "Nested task", NS(tool_progress_callback=children[0]), 1,
                               subagent_id="nested", depth=1, session_ref={"provider": "other", "model": "B"})
        nested("subagent.spawn_requested")
        nested("subagent.start")
        nested("tool.started", "read_file", "SECRET-ARG", {"body": "SECRET-ARG"})
        nested("_thinking", "SECRET-THOUGHT")
        await asyncio.sleep(0)
        board = obs.board_for(run.key)
        assert len(obs.cards) == 1 and len(board.agents) == 51 and board.is_swarm
        assert sum(r.state == "running" for r in board.agents) == 2
        assert sum(r.state == "pending" for r in board.agents) == 49
        row = board.agents[-1]
        assert (row.depth, row.provider, row.model, row.activity) == (1, "other", "B", "read_file")
        assert "SECRET" not in repr(board)
        agent = NS(_telegram_worker_callback=turn.progress_callback, _subagent_id="nested", provider="other", model="B")
        _worker_http_status(agent, "subagent.api_error", 429)
        _worker_http_status(agent, "subagent.retry", 429, 1)
        await asyncio.sleep(0)
        assert row.detail and "429" in row.detail and row.state == "pending" and row.retries == 1
        nested("subagent.start", provider="replacement", model="C")
        await asyncio.sleep(0)
        assert (row.state, row.detail, row.activity, row.provider) == ("running", None, None, "replacement")
        nested("subagent.complete", status="completed", summary="SECRET-ANSWER")
        for cb in children:
            cb("subagent.complete", status="completed", summary="SECRET-ANSWER")
        await asyncio.sleep(0)
        run.finish({"completed": True, "final_response": "Final remains separate"})
        assert board.terminal and board.state == "done"
        assert "SECRET" not in repr(board) and "Final remains separate" not in repr(board)
        assert all(r.state == "done" for r in board.agents)
    asyncio.run(check())


def test_run_isolation_late_detached_and_missing_outcome():
    async def check():
        loop = asyncio.get_running_loop()
        obs = SwarmObserver()
        obs.refresh_dirty = AsyncMock()
        a, b = _origin(obs), _origin(obs, _ctx(topic="11", actor="6", message="91"))
        for run, worker, unit in ((a, "sa", "da"), (b, "sb", "db")):
            run.capture(loop, "subagent.spawn_requested", "", dict(subagent_id=worker, goal="Same goal"))
            run.capture(loop, "subagent.registered", "", dict(subagent_id=worker, unit_id=unit))
        a.capture(loop, "subagent.detached", "", dict(subagent_id="sa", unit_id="da"))
        await asyncio.sleep(0)
        a.finish({"completed": True})
        b.finish({"completed": True})
        ba, bb = obs.board_for(a.key), obs.board_for(b.key)
        assert a.key != b.key and not ba.is_swarm and not bb.is_swarm
        assert (ba.route.thread_id, ba.route.user_id, ba.route.spawn_message_id) == ("10", "5", "90")
        assert (bb.route.thread_id, bb.route.user_id, bb.route.spawn_message_id) == ("11", "6", "91")
        assert not ba.terminal and bb.state == "failed" and bb.agents[0].state == "unresponsive"
        obs.poll_once(list_subagents=lambda: [{"subagent_id": "sa"}],
                      list_delegations=lambda: [{"delegation_id": "da", "status": "running"}])
        assert len(obs.cards) == 2
        a.capture(loop, "subagent.complete", "", dict(subagent_id="sa", status="completed"))
        await asyncio.sleep(0)
        assert ba.state == "done" and ba.terminal
        assert not obs.resolve_callback(obs.callback_data(obs.cards["delegate", a.key], "cancel"), user_id="5", chat_id="100")
    asyncio.run(check())


def test_status_only_snapshots_attributed_user_turns():
    obs = SwarmObserver()
    assert _origin(obs, _ctx(actor="")) is None
    for flag in ("detached_route", "delivered_via_upstream_relay", "profile_route_rejected", "b2b_session_key"):
        c = _ctx()
        setattr(c.source, flag, True)
        assert _origin(obs, c) is None
    assert _origin(obs, _ctx(message="")) is None  # display reply anchor is not a user trigger
    c = _ctx()
    c.source.platform = "slack"
    assert _origin(obs, c) is None
    c = _ctx()
    c.scheduled_heartbeat = True
    assert _origin(obs, c) is None


def test_nanobot_real_executor_emits_queued_started_settled_and_keeps_result_private():
    from tools import nanobot_tool as nano
    async def check():
        loop = asyncio.get_running_loop()
        obs = SwarmObserver()
        obs.refresh_dirty = AsyncMock()
        run = _origin(obs)
        entered, release = threading.Event(), threading.Event()
        def report(event, **data):
            run.capture(loop, event, None, data)
        parent = NS(_telegram_worker_callback=report, _current_turn_id="turn", _active_children=[],
                    _active_children_lock=threading.Lock(), _interrupt_requested=False)
        class Child:
            model, provider = "mini", "lake"
            _nanobot_allowed = frozenset()
            def run_conversation(self, task):
                entered.set()
                release.wait(5)
                return {"completed": True, "final_response": "PRIVATE-RESULT"}
            def close(self):
                pass
        with patch.object(nano, "_load_config", return_value={"max_per_turn": 10, "max_parallel": 1}), \
             patch.object(nano, "_workers", return_value=1), patch.object(nano, "_build_nanobot_child", side_effect=lambda *a: Child()):
            call = asyncio.create_task(asyncio.to_thread(nano.nanobot, ["Job A", "Job B"], parent))
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                await asyncio.sleep(0)
                board = obs.board_for(run.key)
                assert [r.state for r in board.agents] == ["running", "pending"]
                assert [r.kind for r in board.agents] == ["nanobot", "nanobot"] and not board.is_swarm
            finally:
                release.set()
            answer = json.loads(await call)
            await asyncio.sleep(0)
            assert [j["status"] for j in answer["jobs"]] == ["completed", "completed"]
            run.finish({"completed": True})
            assert len(obs.cards) == 1 and board.terminal and board.state == "done"
            assert board.agents[1].model == "mini" and board.agents[1].provider == "lake"
            assert "PRIVATE-RESULT" not in repr(board)
    asyncio.run(check())

def test_finish_drains_already_posted_events_and_late_starts_cannot_reopen():
    async def check():
        loop = asyncio.get_running_loop()
        obs = SwarmObserver()
        obs.refresh_dirty = AsyncMock()
        active, empty = _origin(obs), _origin(obs)
        active.capture(loop, "subagent.spawn_requested", None, {"subagent_id": "real"})
        active.capture(loop, "subagent.complete", None, {"subagent_id": "real", "status": "completed"})
        active.finish({"completed": True})  # no yield for scheduled event-drain
        empty.finish({"completed": True})
        empty.capture(loop, "subagent.start", None, {"subagent_id": "late"})
        active.capture(loop, "subagent.start", None, {"subagent_id": "ghost"})
        await asyncio.sleep(0)
        board = obs.board_for(active.key)
        assert board.terminal and len(board.agents) == 1 and board.agents[0].state == "done"
        assert obs.board_for(empty.key) is None
    asyncio.run(check())
