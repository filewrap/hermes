"""Exercise the actual Telegram command and research-admission code without a network."""
import asyncio
import hashlib
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway import deep_research_sessions as store
from gateway.deep_research_recovery import pause_previous_process_sessions, pause_served_research_homes
from gateway.run_turn_prepare import GatewayTurnPrepareMixin
from plugins.platforms.telegram.deep_research_ui import TelegramDeepResearchUI
from tests.gateway.deep_research_angle_fixture import angle_ledger_notes


@dataclass
class Owner:
    user_id: str = "123"
    chat_id: str = "123"
    chat_type: str = "dm"
    thread_id: str = "77"
    user_name: str = "Fixture"
    platform: object = Platform.TELEGRAM


def setup_case(home, *, todos=None, report=True):
    source = Owner()
    row = store.create_session(home, source.user_id, "A research task", chat_id=source.chat_id,
                               chat_type=source.chat_type, thread_id=source.thread_id)
    sid = row["session_id"]
    store.update_session(home, source.user_id, sid, status="running", progress_message_id="82")
    directory = store.resolve_session_dir(home, source.user_id, sid)
    urls = ["https://one.example/a", "https://two.example/b"]
    body = ("# Findings\r\nObserved A [1] and B [2]. Shortfall declared.\r\n\r\n## References\r\n"
            + "\r\n".join(f"[{i}] {url}" for i, url in enumerate(urls, 1)) + "\r\n").encode()
    if report:
        (directory / "report.md").write_bytes(body)
    (directory / "research_notes.md").write_text(angle_ledger_notes(urls) + "\n".join(urls))
    store.save_checkpoint(home, source.user_id, sid, status="running",
                          todos=todos if todos is not None else [{"id": "r", "content": "read", "status": "completed"}],
                          research_evidence={"searches": 1, "read_urls": urls,
                                             "read_sources": [{"url": url, "title": "fixture"} for url in urls]},
                          tool_history=[{"tool": "web_extract"}])
    adapter = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(success=True, message_id="92")),
                              edit_message=AsyncMock(), send_document=AsyncMock(),
                              handle_message=AsyncMock(), _active_sessions={},
                              _event_session_key=lambda e: "fixture:" + str(e.source.thread_id),
                              _settings_ui=lambda: SimpleNamespace(_home=lambda _: home))
    ui = TelegramDeepResearchUI(adapter)
    return source, sid, body, ui


async def finalize(home, source, sid, ui):
    await ui._complete_session_after_turn(home=home, user_id=source.user_id, session_id=sid, source=source,
                                          run_event=SimpleNamespace(metadata={"deep_research": {"session_id": sid}}),
                                          session_key="fixture:77", reply_to=None)


async def command(ui, source, text):
    assert await ui.handle_command(SimpleNamespace(message_id="83"), source, text, reply_to="83")
    tasks = list(ui._tasks.values())
    if tasks:
        await asyncio.gather(*tasks)


def test_verified_document_retry_uses_exact_reviewed_bytes_and_no_model(tmp_path):
    source, sid, body, ui = setup_case(tmp_path)
    sent = []
    async def send(chat, path, **kwargs):
        assert chat == source.chat_id
        assert kwargs["metadata"]["thread_id"] == source.thread_id
        assert kwargs["metadata"]["telegram_strict_thread"] is True
        sent.append(Path(path).read_bytes())
        await asyncio.sleep(0)  # let an identical owner retry race the in-flight send
        if len(sent) == 1:
            return SimpleNamespace(success=False, error="Telegram MTProto client is disconnected")
        return SimpleNamespace(success=True, message_id="93")
    ui.adapter.send_document.side_effect = send
    async def run():
        await finalize(tmp_path, source, sid, ui)
        row = store.load_session(tmp_path, source.user_id, sid)
        assert (row["status"], row["failure_class"], row["verified_report_sha256"]) == (
            "paused", "report_delivery_failed", hashlib.sha256(body).hexdigest())
        await asyncio.gather(command(ui, source, f"resume {sid}"), command(ui, source, f"resume {sid}"))
        await command(ui, source, f"resume {sid}")
        await finalize(tmp_path, source, sid, ui)
    asyncio.run(run())
    assert sent == [body, body]
    row = store.load_session(tmp_path, source.user_id, sid)
    assert (row["status"], row["final_response_status"], row["latest_reply_message_id"]) == ("completed", "delivered", "93")
    ui.adapter.handle_message.assert_not_awaited()
    ui.adapter.edit_message.assert_awaited_once()


@pytest.mark.parametrize("outcome", ["no-id", "timeout"])
def test_ambiguous_send_needs_owner_confirmation_in_original_topic(tmp_path, outcome):
    source, sid, body, ui = setup_case(tmp_path)
    calls = 0
    async def send(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            return SimpleNamespace(success=True, message_id="93")
        if outcome == "timeout":
            raise TimeoutError("unobserved ACK")
        return SimpleNamespace(success=True, message_id=None, error="no document message ID")
    ui.adapter.send_document.side_effect = send
    async def run():
        await finalize(tmp_path, source, sid, ui)
        assert store.load_session(tmp_path, source.user_id, sid)["failure_class"] == "report_delivery_unknown"
        await command(ui, source, f"resume {sid}")
        await command(ui, replace(source, thread_id=None), f"resume --confirm-missing {sid}")
        await command(ui, replace(source, thread_id="88"), f"resume --confirm-missing {sid}")
        await command(ui, replace(source, user_id="456"), f"resume --confirm-missing {sid}")
        await command(ui, replace(source, chat_id="456"), f"resume --confirm-missing {sid}")
        assert calls == 1
        await command(ui, source, f"resume --confirm-missing {sid}")
    asyncio.run(run())
    assert calls == 2
    ui.adapter.handle_message.assert_not_awaited()


def test_changed_report_never_resends_or_launches_new_research(tmp_path):
    source, sid, _, ui = setup_case(tmp_path)
    ui.adapter.send_document.return_value = SimpleNamespace(success=False, error="Telegram MTProto client is disconnected")
    async def run():
        await finalize(tmp_path, source, sid, ui)
        report = store.resolve_session_dir(tmp_path, source.user_id, sid) / "report.md"
        report.write_bytes(report.read_bytes().replace(b"Observed", b"Rewritten"))
        await command(ui, source, f"resume {sid}")
        await command(ui, source, f"resume --accept-current {sid}")
    asyncio.run(run())
    ui.adapter.send_document.assert_awaited_once()
    ui.adapter.handle_message.assert_not_awaited()
    assert store.load_session(tmp_path, source.user_id, sid)["status"] == "paused"


def test_draft_is_owner_topic_only_and_never_completes_a_session(tmp_path):
    source, sid, _, ui = setup_case(tmp_path, todos=[{"id": "r", "content": "partial", "status": "in_progress"}])
    async def run():
        await finalize(tmp_path, source, sid, ui)
        await command(ui, replace(source, chat_id="999"), f"draft {sid}")
        await command(ui, replace(source, thread_id=None), f"draft {sid}")
        await command(ui, replace(source, user_id="555"), f"draft {sid}")
        await command(ui, replace(source, thread_id="88"), f"draft {sid}")
        ui.adapter.send_document.assert_not_awaited()
        ui.adapter.send_document.return_value = SimpleNamespace(success=True, message_id="94")
        await command(ui, source, f"draft {sid}")
    asyncio.run(run())
    ui.adapter.send_document.assert_awaited_once()
    assert "Unverified" in ui.adapter.send_document.await_args.kwargs["caption"]
    row = store.load_session(tmp_path, source.user_id, sid)
    assert row["status"] == "paused" and row["final_response_status"] != "delivered"


def test_restart_sweep_only_affects_previous_process_preserving_partial_artifacts(tmp_path):
    source, old, body, _ = setup_case(tmp_path)
    _, new, _, _ = setup_case(tmp_path)
    store.update_session(tmp_path, source.user_id, old, run_process_id="0"*32)
    assert pause_previous_process_sessions(tmp_path) == 1
    assert pause_previous_process_sessions(tmp_path) == 0
    row = store.load_session(tmp_path, source.user_id, old)
    assert row["status"] == "interrupted" and row["failure_class"] == "gateway_interrupted"
    assert (Path(row["session_dir"]) / "report.md").read_bytes() == body
    assert store.validate_resume_state(tmp_path, source.user_id, old)["todos"]
    assert store.load_session(tmp_path, source.user_id, new)["status"] == "running"


def test_orphan_followup_does_not_claim_a_research_turn_even_with_live_inbound_guard(tmp_path):
    source, sid, _, _ = setup_case(tmp_path)
    store.update_session(tmp_path, source.user_id, sid, run_process_id="0"*32)
    runner = SimpleNamespace(_resolve_profile_home_for_source=lambda s: tmp_path,
                             _deep_research_topic_record=lambda s: store.load_session(tmp_path,s.user_id,sid),
                             _TELEGRAM_GENERAL_TOPIC_IDS=set(), _hmwa_deep_research_context=AsyncMock())
    async def run():
        event=SimpleNamespace(metadata={}, message_id="945")
        method=GatewayTurnPrepareMixin._hmwa_rehydrate_deep_research_topic
        assert await method(runner, event, source, {}, None)
        assert "deep_research" not in event.metadata and event.metadata["telegram_strict_thread"]
        assert not await method(runner, SimpleNamespace(internal=True), source, {}, None)
        assert not await method(runner, event, source, {}, {"session_id":sid,"run_process_id":"0"*32})
        row = store.load_session(tmp_path, source.user_id, sid)
        assert row["status"] == "interrupted"
    asyncio.run(run())
    runner._hmwa_deep_research_context.assert_not_awaited()


def test_after_restart_explicit_owner_resume_claims_once(tmp_path):
    source, sid, _, ui = setup_case(tmp_path)
    store.update_session(tmp_path, source.user_id, sid, run_process_id="0"*32)
    ui._launch_session = AsyncMock()
    asyncio.run(command(ui, source, f"resume {sid}"))
    ui._launch_session.assert_awaited_once()
    assert ui._launch_session.await_args.kwargs["resumed"]
    assert ui._launch_session.await_args.args[1]["status"] == "starting"


def test_explicit_resume_rebinds_fresh_launch_and_finishes_via_registered_callback(tmp_path, monkeypatch):
    import sys
    from types import ModuleType
    source, sid, _, ui = setup_case(tmp_path)
    store.update_session(tmp_path, source.user_id, sid, run_process_id="0"*32)
    mem = ModuleType("gateway.telegram_personal_settings")
    mem.load_personal_settings = lambda *_: {}
    mem.set_personal_memory_context = lambda *args, **kwargs: "fixture"
    mem.reset_personal_memory_context = lambda *_: None
    monkeypatch.setitem(sys.modules, "gateway.telegram_personal_settings", mem)
    callbacks = {}
    ui.adapter.register_post_delivery_callback = callbacks.__setitem__
    ui.adapter.send_document.return_value = SimpleNamespace(success=True, message_id="93")
    route = SimpleNamespace(_validate_deep_research_route=lambda s, m: s == source and m["session_id"] == sid)
    route._hmwa_rehydrate_deep_research_topic = lambda *args: GatewayTurnPrepareMixin._hmwa_rehydrate_deep_research_topic(route, *args)
    async def study(event):
        assert event.source == source
        meta = event.metadata["deep_research"]
        assert meta["run_process_id"] == store.RESEARCH_PROCESS_ID and meta["resumed"]
        assert await GatewayTurnPrepareMixin._hmwa_deep_research_gate(route, event, source, event.metadata)
        event._gateway_accepted = True  # transport boundary: gateway accepted the synthetic turn
        await callbacks["fixture:77"]()
    ui.adapter.handle_message.side_effect = study
    asyncio.run(command(ui, source, f"resume {sid}"))
    row = store.load_session(tmp_path, source.user_id, sid)
    assert row["run_process_id"] == store.RESEARCH_PROCESS_ID and row["status"] == "completed"


def test_startup_only_pauses_served_telegram_homes(tmp_path, monkeypatch):
    import sys
    from types import ModuleType
    locations = {name: tmp_path/name for name in ("primary", "secondary", "not-served")}
    keys = {}
    for name, home in locations.items():
        source, sid, _, _ = setup_case(home)
        store.update_session(home, source.user_id, sid, run_process_id="0"*32)
        keys[name] = sid
    from unittest.mock import Mock
    constants = ModuleType("hermes_constants")
    constants.get_routing_process_hermes_home = lambda: locations["primary"]
    run = ModuleType("gateway.run")
    run._multiplex_profile_homes = lambda cfg: [(k, v) for k, v in locations.items() if k != "primary"]
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    monkeypatch.setitem(sys.modules, "gateway.run", run)
    runner = SimpleNamespace(config=SimpleNamespace(multiplex_profiles=True), adapters={Platform.TELEGRAM: Mock()},
                             _profile_adapters={"secondary": {Platform.TELEGRAM: Mock()}})
    asyncio.run(pause_served_research_homes(runner))
    assert [store.load_session(home, "123", keys[name])["status"] for name,home in locations.items()] == [
        "interrupted", "interrupted", "running"]


def test_review_repairs_in_one_turn_then_delivery_only_retry(tmp_path, monkeypatch):
    """Drive the real text stop gate, checkpoint review and owner command on one research session."""
    from agent import turn_stop_gates as gates
    from gateway.deep_research_review import ResearchRepairGate

    source, sid, valid_body, ui = setup_case(tmp_path)
    folder = store.resolve_session_dir(tmp_path, source.user_id, sid)
    report = folder / "report.md"
    report.write_bytes(valid_body.replace(b"https://two.example/b", b"https://unread.example/c"))
    still_editing = report.read_bytes()
    review = ResearchRepairGate()
    actor = SimpleNamespace()
    worker = SimpleNamespace()
    model_calls = 0
    history = []
    mock_send_results = iter([
        SimpleNamespace(success=False, error="Telegram MTProto client is disconnected"),
        SimpleNamespace(success=True, message_id="209"),
    ])
    ui.adapter.send_document.side_effect = lambda *args, **kwargs: next(mock_send_results)
    for method in ("_late_lsp_verdicts", "_verify_on_stop_nudge", "_pre_verify_nudge", "_kanban_stop_nudge"):
        monkeypatch.setattr(gates, method, lambda *_: None)
    monkeypatch.setattr("agent.turn_finite_completions.finite_completion_note", lambda *_: None)

    def feedback():
        snapshot = store.load_checkpoint(tmp_path, source.user_id, sid)
        return review.feedback(folder, snapshot["research_evidence"], snapshot["todos"])

    def stop(who):
        return gates.apply_stop_gates(
            who, {"role": "assistant", "content": "The report is complete."},
            final_response="The report is complete.", messages=history, conversation_history=[],
            pending_verification_response=None, pending_verification_response_previewed=False,
        )

    async def story():
        nonlocal model_calls
        token = gates.research_stop_review.set((actor, feedback))
        try:
            assert not stop(worker).continue_turn and not history  # inherited context can't review a worker
            model_calls += 1
            first = stop(actor)
            assert first.continue_turn and first.pending_verification_response is None
            assert history[-2]["display_kind"] == "hidden"
            assert "unread_reference" in history[-1]["content"]
            assert report.read_bytes() == still_editing
            assert feedback() is None  # no second nudge for unchanged work
            model_calls += 1
            report.write_bytes(valid_body)
            assert not stop(actor).continue_turn
        finally:
            gates.research_stop_review.reset(token)
        assert model_calls == 2
        await finalize(tmp_path, source, sid, ui)
        paused = store.load_session(tmp_path, source.user_id, sid)
        assert paused["verified_report_sha256"] == hashlib.sha256(valid_body).hexdigest()
        assert paused["status"] == "paused"
        await command(ui, replace(source, chat_id="500"), f"resume {sid}")
        assert ui.adapter.send_document.await_count == 1
        await command(ui, source, f"resume {sid}")
        await command(ui, source, f"resume {sid}")
        assert ui.adapter.send_document.await_count == 2
        assert model_calls == 2
        assert store.load_session(tmp_path, source.user_id, sid)["final_response_status"] == "delivered"
        ui.adapter.handle_message.assert_not_awaited()
    asyncio.run(story())
