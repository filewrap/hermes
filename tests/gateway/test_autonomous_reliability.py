"""Autonomous lifecycle regression tests: real disk store; no network, provider or bot."""
import asyncio
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.autonomous_watchdog import AutonomousWatchdog
from gateway import autonomous_state as store, autonomous_turn as turn
from gateway import run_startup_autonomous as boot
from plugins.platforms.telegram import autonomous_callback as cards

SESSION = "agent:main:telegram:dm:1"


def live(home):
    run = store.create_run(home, SESSION, "test")
    store.start_run(home, run["run_id"])
    return run["run_id"]


@pytest.mark.parametrize("terminal", ["failed", "stopped", "done"])
def test_old_turn_cannot_arm_privileged_session(tmp_path, monkeypatch, terminal):
    monkeypatch.setattr("hermes_constants.get_routing_process_hermes_home", lambda: tmp_path)
    rid = live(tmp_path)
    runner = SimpleNamespace(_ctx=SimpleNamespace(session_key=SESSION))
    turn.begin(runner)
    getattr(store, "mark_" + terminal)(tmp_path, rid)
    agent = SimpleNamespace(run_budget_seconds=71)
    assert turn.arm_conversation(runner, agent, SESSION) is None
    assert not runner._autonomous_mode_on and not runner._autonomous_bypass_armed
    assert agent.run_budget_seconds == 71


def test_waiting_after_restart_requires_explicit_reopen(tmp_path):
    rid = live(tmp_path)
    store.mark_needs_input(tmp_path, rid)
    store.fail_interrupted_run_on_boot(tmp_path)
    assert not store.is_active(tmp_path)
    assert boot.autonomous_auto_resume_blocker(tmp_path, SESSION)["run_id"] == rid
    with pytest.raises(ValueError):
        store.resume_run(tmp_path, rid)
    assert store.reopen_run(tmp_path, rid)["state"] == "running"


def test_failed_choice_delivery_never_starts_fresh(tmp_path, monkeypatch):
    from gateway.slash_commands_autonomous import GatewayAutonomousCommandsMixin
    import gateway.slash_commands_autonomous as cmd
    monkeypatch.setattr("hermes_constants.get_routing_process_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(cmd, "t", lambda key: key)
    rid = live(tmp_path)
    store.disable(tmp_path)
    runner = GatewayAutonomousCommandsMixin()
    runner._delivery_adapter_for = lambda src: SimpleNamespace(_is_owner_user=lambda *_: True)
    runner._send_autonomous_resume_card = AsyncMock(side_effect=OSError("unavailable"))
    event = SimpleNamespace(source=SimpleNamespace(platform="telegram", chat_type="dm",
                                                   chat_id="1", user_id="1"),
                            get_command_args=lambda: "enable")
    assert asyncio.run(runner._handle_autonomous_command(event)) == "gateway.autonomous.resume_delivery_failed"
    assert len(store.all_runs(tmp_path)) == 1
    assert store.find_resumable_run(tmp_path)["run_id"] == rid and not store.is_active(tmp_path)


@pytest.mark.parametrize("receipt", [None, False, {}, {"message_id": "999", "pinned": True},
                                     {"message_id": "10", "pinned": False}])
def test_pin_requires_matching_telegram_receipt(tmp_path, receipt):
    rid = live(tmp_path)
    adapter = SimpleNamespace(pin_chat_message=AsyncMock(return_value=receipt))
    assert not asyncio.run(cards.pin_run_card(adapter, tmp_path, rid, "1", "10"))
    assert store.load_state(tmp_path)["pinned_message_id"] is None


def test_late_pin_cannot_revive_stopped_run(tmp_path):
    rid = live(tmp_path)
    calls = []
    async def deliver(**kw):
        calls.append(kw)
        if not kw.get("unpin"):
            store.disable(tmp_path)
        return {"message_id": str(kw["message_id"]), "pinned": not kw.get("unpin", False)}
    assert not asyncio.run(cards.pin_run_card(SimpleNamespace(pin_chat_message=deliver),
                                              tmp_path, rid, "1", "10"))
    assert len(calls) == 2 and calls[-1]["unpin"]
    assert not store.is_active(tmp_path)


def test_replacement_not_closed_by_old_cleanup(tmp_path):
    old = live(tmp_path)
    store.mark_done(tmp_path, old)
    new = live(tmp_path)
    assert store.discard_terminal_lease(tmp_path, old) is None
    with pytest.raises(ValueError):
        store.close_killed_run(tmp_path, old)
    assert store.load_state(tmp_path)["current_run_id"] == new


def test_measured_worker_usage_and_coordinator_steps_not_lost(tmp_path):
    rid = live(tmp_path)
    def report(i):
        if i % 2:
            store.add_tokens(tmp_path, rid, 10, 2)
        else:
            store.completed_tool(tmp_path, rid, "read", "fixture", 3, 1)
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(report, range(40)))
    result = store.load_run(tmp_path, rid)
    assert (result["steps"], result["input_tokens"], result["output_tokens"]) == (20, 260, 60)
    store.close_killed_run(tmp_path, rid)
    assert not store.completed_tool(tmp_path, rid, "late", "fixture", 0, 0)
    assert store.load_run(tmp_path, rid)["last_tool"] == "read"


def test_cycle_fires_once_until_genuine_change():
    w = AutonomousWatchdog()
    def cycle():
        return [v.kind for i in range(24) if (v := w.observe(str(i % 2), {"x": i % 2}, str(i % 2)))]
    assert cycle() == ["cycle"]
    assert w.observe("new", {}, "new result") is None
    assert cycle() == ["cycle"]


def test_quiet_observer_does_not_fake_progress_or_diagnose_a_hang(tmp_path):
    rid = live(tmp_path)
    initial = store.load_run(tmp_path, rid)["last_step_at"]
    async def run():
        task = asyncio.create_task(turn._observe_quiet(tmp_path, rid, interval=.002))
        try:
            for _ in range(200):
                await asyncio.sleep(.002)
                if store.load_run(tmp_path, rid).get("quiet_since"):
                    break
            record = store.load_run(tmp_path, rid)
            assert record["quiet_since"] == record["last_step_at"] == initial
            assert record["state"] == "running" and not record["stall_count"]
            assert not store.note_quiet_interval(tmp_path, rid, initial)
            store.close_killed_run(tmp_path, rid)
            await asyncio.wait_for(task, 1)
        finally:
            task.cancel()
    asyncio.run(run())


def test_partial_cleanup_not_reported_as_worker_exit(tmp_path, monkeypatch):
    rid = live(tmp_path)
    src = SimpleNamespace(platform="telegram", chat_type="dm", chat_id="1", user_id="1")
    mon = threading.Event()
    done = threading.Event()
    done.set()
    monkeypatch.setattr("hermes_constants.get_routing_process_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(cards, "_session_key_for_source", lambda *_: SESSION)
    monkeypatch.setattr(cards, "clear_master_setting", lambda *_: True)
    monkeypatch.setitem(sys.modules, "gateway.run", SimpleNamespace(_INTERRUPT_REASON_STOP="stop"))
    monkeypatch.setitem(sys.modules, "tools.async_delegation",
                        SimpleNamespace(interrupt_for_session=lambda **_: 2))
    adapter = SimpleNamespace(_is_owner_user=lambda *_: True)
    runner = SimpleNamespace(_delivery_adapter_for=lambda *_: adapter,
             _peek_session_state=lambda *_: SimpleNamespace(turn=SimpleNamespace(
                 agent=SimpleNamespace(_active_children=[SimpleNamespace(finished=mon),
                                                         SimpleNamespace(finished=done)]))),
             _interrupt_and_clear_session=AsyncMock(side_effect=RuntimeError("offline")))
    summary = asyncio.run(cards.kill_autonomous_run(runner, src))
    assert summary["killed"] and not store.is_active(tmp_path)
    assert store.load_run(tmp_path, rid)["killed"]
    assert not summary["coordinator_requested"] and "coordinator_interrupt" in summary["cleanup_errors"]
    assert (summary["async_interrupt_requested"], summary["sync_finished_confirmed"],
            summary["sync_children"]) == (2, 1, 2)


def test_repeated_boot_recovers_orphan_after_lease_revocation(tmp_path):
    rid = live(tmp_path)
    store.set_active(tmp_path, False)
    assert store.fail_interrupted_run_on_boot(tmp_path)["run_id"] == rid
    assert store.find_resumable_run(tmp_path)["state"] == "failed"
    assert store.fail_interrupted_run_on_boot(tmp_path) is None


def test_final_response_usage_counted_once_without_reopening_run(tmp_path):
    rid = live(tmp_path)
    store.close_killed_run(tmp_path, rid)
    runner = SimpleNamespace(_autonomous_home=tmp_path, _autonomous_run_id=rid,
                             _autonomous_last_in=70, _autonomous_last_out=20)
    agent = SimpleNamespace(session_prompt_tokens=73, session_completion_tokens=30)
    turn._flush_final_usage(runner, agent)
    turn._flush_final_usage(runner, agent)
    record = store.load_run(tmp_path, rid)
    assert (record["input_tokens"], record["output_tokens"], record["steps"]) == (3, 10, 0)
    assert record["killed"] and not store.is_active(tmp_path)


def test_disarm_cleans_reusable_agent_and_keeps_previous_callback(tmp_path, monkeypatch):
    from agent.autonomous_context import is_autonomous_turn
    rid = live(tmp_path)
    monkeypatch.setattr("hermes_constants.get_routing_process_hermes_home", lambda: tmp_path)
    monkeypatch.setitem(sys.modules, "tools.approval", SimpleNamespace(
        enable_session_autonomous=lambda _: None, disable_session_autonomous=lambda _: None))
    original = lambda *args: None
    agent = SimpleNamespace(tool_complete_callback=original, run_budget_seconds=17)
    runner = SimpleNamespace(_ctx=SimpleNamespace(session_key=SESSION, agent_holder=[agent]))
    turn.begin(runner)
    turn.install_tool_checkpoint(runner, agent)
    prev_budget = turn.arm_conversation(runner, agent, SESSION)
    assert agent.tool_complete_callback is not original and is_autonomous_turn()
    turn.disarm_conversation(runner, agent, SESSION, prev_budget)
    assert not is_autonomous_turn() and not runner._autonomous_active
    assert agent.tool_complete_callback is original and agent.run_budget_seconds == 17
    assert not hasattr(agent, "_autonomous_run_id") and not hasattr(agent, "_autonomous_run_budget_check")
    assert store.load_run(tmp_path, rid)["steps"] == 0


def test_boot_pin_receipt_mismatch_is_left_for_retry(tmp_path, monkeypatch):
    rid = live(tmp_path)
    store.attach_current_pin(tmp_path, rid, "1", "5")
    monkeypatch.setattr("hermes_constants.get_routing_process_hermes_home", lambda: tmp_path)
    adapter = SimpleNamespace(pin_chat_message=AsyncMock(return_value={"pinned": False, "message_id": "8"}))
    asyncio.run(boot.fail_interrupted_autonomous_run_on_boot(SimpleNamespace(adapters={"telegram":adapter})))
    assert not store.is_active(tmp_path) and store.load_state(tmp_path)["pinned_message_id"] == "5"
    adapter.pin_chat_message.return_value = {"pinned": False, "message_id": "5"}
    asyncio.run(boot.fail_interrupted_autonomous_run_on_boot(SimpleNamespace(adapters={"telegram":adapter})))
    assert store.load_state(tmp_path)["pinned_message_id"] is None


@pytest.mark.parametrize("chat,user,platform,is_owner", [
    ("group", "1", "telegram", True), ("dm", "1", "other", True),
    ("dm", "2", "telegram", False),
])
def test_start_command_silent_outside_owner_dm(tmp_path, monkeypatch, chat, user, platform, is_owner):
    from gateway.slash_commands_autonomous import GatewayAutonomousCommandsMixin
    monkeypatch.setattr("hermes_constants.get_routing_process_hermes_home", lambda: tmp_path)
    runner = GatewayAutonomousCommandsMixin()
    runner._delivery_adapter_for = lambda *_: SimpleNamespace(_is_owner_user=lambda *_: is_owner)
    event = SimpleNamespace(source=SimpleNamespace(chat_type=chat, chat_id=user, user_id=user,
                                                   platform=platform), get_command_args=lambda: "enable")
    assert asyncio.run(runner._handle_autonomous_command(event)) is None
    assert not store.is_active(tmp_path) and not store.all_runs(tmp_path)


def test_malformed_truthy_live_flag_does_not_arm(tmp_path):
    rid = live(tmp_path)
    import json
    state = store.load_state(tmp_path)
    state["active"] = "false"
    (tmp_path / "autonomous" / "state.json").write_text(json.dumps(state))
    assert not store.is_active(tmp_path)
    assert store.fail_interrupted_run_on_boot(tmp_path)["run_id"] == rid


def test_parallel_gateway_processes_preserve_every_usage_delta(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path
    rid = live(tmp_path)
    workers = []
    code = """
from gateway import autonomous_state as s
import sys
h,r,index=sys.argv[1:]
for _ in range(12):
    if int(index)%2:
        s.add_tokens(h,r,7,2)
    else:
        assert s.completed_tool(h,r,'fixture','mock',3,1)
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(Path.cwd()), *sys.path])
    try:
        for i in range(4):
            workers.append(subprocess.Popen([sys.executable, "-c", code, str(tmp_path), rid,
                                             str(i)], env=env))
        for worker in workers:
            assert worker.wait(timeout=15) == 0
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
                worker.wait()
    record = store.load_run(tmp_path, rid)
    assert (record["steps"], record["input_tokens"], record["output_tokens"]) == (24, 240, 72)


@pytest.mark.skipif(not hasattr(__import__("os"), "fork"), reason="POSIX fork only")
def test_forked_writer_does_not_inherit_parent_lock_ownership(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path
    rid = live(tmp_path)
    code = """
import os, select, sys
from gateway import autonomous_state as s
h,r=sys.argv[1:]
rd,wr=os.pipe()
started_r,started_w=os.pipe()
with s._journal_lock(h):
    pid=os.fork()
    if pid==0:
        os.close(rd); os.close(started_r)
        os.write(started_w,b'1')
        s.add_tokens(h,r,1,2)
        os.write(wr,b'1')
        os._exit(0)
    os.close(wr); os.close(started_w)
    assert os.read(started_r,1)==b'1'
    assert not select.select([rd],[],[],.1)[0]
assert select.select([rd],[],[],3)[0] and os.read(rd,1)==b'1'
assert os.waitpid(pid,0)[1]==0
"""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(Path.cwd()), *sys.path]))
    subprocess.run([sys.executable, "-c", code, str(tmp_path), rid], env=env,
                   check=True, timeout=8)
    assert store.run_token_total(store.load_run(tmp_path, rid)) == 3


def test_active_turn_never_elevates_or_changes_owner_approval_settings(tmp_path, monkeypatch):
    from agent.autonomous_context import is_autonomous_turn
    live(tmp_path)
    approvals = []
    monkeypatch.setattr("hermes_constants.get_routing_process_hermes_home", lambda: tmp_path)
    monkeypatch.setitem(sys.modules, "tools.approval", SimpleNamespace(
        enable_session_autonomous=lambda key: approvals.append(("enable", key)),
        disable_session_autonomous=lambda key: approvals.append(("disable", key))))
    agent = SimpleNamespace(run_budget_seconds=29)
    runner = SimpleNamespace(_ctx=SimpleNamespace(session_key=SESSION, agent_holder=[agent]))
    turn.begin(runner)
    prev = turn.arm_conversation(runner, agent, SESSION)
    try:
        assert is_autonomous_turn() and runner._autonomous_armed
        assert not runner._autonomous_bypass_armed
        assert approvals == []
    finally:
        turn.disarm_conversation(runner, agent, SESSION, prev)
    assert not is_autonomous_turn() and agent.run_budget_seconds == 29
    assert approvals == []


def test_disarm_revokes_only_legacy_approval_for_that_turn(monkeypatch):
    from agent.autonomous_context import set_autonomous_turn, is_autonomous_turn
    disabled = []
    monkeypatch.setitem(sys.modules, "tools.approval",
                        SimpleNamespace(disable_session_autonomous=disabled.append))
    legacy = SimpleNamespace(_autonomous_bypass_armed=True)
    set_autonomous_turn(True)
    turn.disarm_conversation(legacy, SimpleNamespace(), SESSION, None)
    turn.disarm_conversation(legacy, SimpleNamespace(), SESSION, None)
    assert disabled == [SESSION] and not is_autonomous_turn()


def test_boot_pin_timeout_releases_startup_after_revocation(tmp_path, monkeypatch):
    rid = live(tmp_path)
    store.attach_current_pin(tmp_path, rid, "1", "5")
    monkeypatch.setattr("hermes_constants.get_routing_process_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(boot, "_BOOT_PIN_TIMEOUT_SECONDS", .002)

    async def run():
        canceled, release = asyncio.Event(), asyncio.Event()
        async def slow_pin(**_):
            assert not store.is_active(tmp_path)  # revoke before contacting the transport
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                canceled.set()
                await release.wait()  # adapter may still be unwinding
            return {"pinned": False, "message_id": "5"}

        adapter = SimpleNamespace(pin_chat_message=slow_pin)
        try:
            await asyncio.wait_for(boot.fail_interrupted_autonomous_run_on_boot(
                SimpleNamespace(adapters={"telegram": adapter})), timeout=.1)
            await asyncio.wait_for(canceled.wait(), timeout=.1)
            assert not store.is_active(tmp_path)
            assert store.load_state(tmp_path)["pinned_message_id"] == "5"
        finally:
            release.set()
    asyncio.run(run())
