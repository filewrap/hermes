"""Tests for gateway warning when an unrecognized /command is dispatched.

Without this warning, unknown slash commands get forwarded to the LLM as plain
text, which often leads to silent failure (e.g. the model inventing a bogus
delegate_task call instead of telling the user the command doesn't exist).
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionEntry, SessionSource, build_session_key
from gateway.telegram_personal_settings import save_personal_settings


def _make_source() -> SessionSource:
    return SessionSource(
        platform=Platform.TELEGRAM,
        user_id="123",
        chat_id="c1",
        user_name="tester",
        chat_type="dm",
    )


def _make_event(text: str) -> MessageEvent:
    return MessageEvent(text=text, source=_make_source(), message_id="m1")


def _make_voice_event(text: str = "voice_message_1.ogg") -> MessageEvent:
    source = _make_source()
    return MessageEvent(
        text=text,
        message_type=MessageType.VOICE,
        source=source,
        message_id="m1",
        media_urls=["/tmp/voice_message_1.ogg"],
        media_types=["audio/ogg"],
    )


def _make_runner():
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(
        platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="***")}
    )
    adapter = MagicMock()
    adapter.send = AsyncMock()
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._voice_mode = {}
    runner.hooks = SimpleNamespace(
        emit=AsyncMock(),
        emit_collect=AsyncMock(return_value=[]),
        loaded_hooks=False,
    )

    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = session_entry
    runner.session_store.load_transcript.return_value = []
    runner.session_store.has_any_sessions.return_value = True
    runner.session_store.append_to_transcript = MagicMock()
    runner.session_store.rewrite_transcript = MagicMock()
    runner.session_store.update_session = MagicMock()
    runner._running_agents = {}
    runner._pending_messages = {}
    runner._session_db = None
    runner._reasoning_config = None
    runner._provider_routing = {}
    runner._fallback_model = None
    runner._show_reasoning = False
    runner._is_user_authorized = lambda _source: True
    runner._set_session_env = lambda _context: None
    runner._should_send_voice_reply = lambda *_args, **_kwargs: False
    runner._send_voice_reply = AsyncMock()
    runner._emit_gateway_run_progress = AsyncMock()
    return runner


@pytest.mark.asyncio
async def test_unknown_slash_command_off_is_sent_by_gateway(tmp_path, monkeypatch):
    """Setting OFF: the gateway SENDS the guidance itself and
    returns None, with a 5s self-delete so unknown commands leave no flood —
    never react + send, and never through to the LLM."""
    import gateway.run as gateway_run

    runner = _make_runner()
    adapter = runner.adapters[Platform.TELEGRAM]
    adapter.send_reaction = AsyncMock(return_value=True)
    adapter._settings_home = lambda _source: tmp_path
    save_personal_settings(tmp_path, "123", {"reactions_enabled": False})
    runner._delivery_adapter_for = lambda _source: adapter
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # If the LLM were called, this would fail: the guard must short-circuit
    # before _run_agent is invoked.
    runner._run_agent = AsyncMock(
        side_effect=AssertionError(
            "unknown slash command leaked through to the agent"
        )
    )

    monkeypatch.setattr(
        gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"}
    )

    result = await runner._handle_message(_make_event("/definitely-not-a-command"))

    assert result is None
    adapter.send.assert_awaited_once()
    args, kwargs = adapter.send.await_args.args, adapter.send.await_args.kwargs
    assert "/definitely-not-a-command" in args[1]
    assert "Unknown command" in args[1]
    # The guidance names /help, not /commands (locales/en.yaml: unknown_command).
    assert "/help" in args[1]
    assert "/commands" not in args[1]
    assert kwargs["reply_to"] == "m1"
    assert kwargs["metadata"] == {"telegram_self_delete_after_s": 5}
    adapter.send_reaction.assert_not_awaited()
    runner._run_agent.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_slash_command_on_reacts_and_sends_nothing(tmp_path, monkeypatch):
    """Setting ON: react 🤷 to the unknown command and send NOTHING."""
    import gateway.run as gateway_run

    runner = _make_runner()
    adapter = runner.adapters[Platform.TELEGRAM]
    adapter.send_reaction = AsyncMock(return_value=True)
    adapter._settings_home = lambda _source: tmp_path
    save_personal_settings(tmp_path, "123", {"reactions_enabled": True})
    runner._delivery_adapter_for = lambda _source: adapter
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner._run_agent = AsyncMock(
        side_effect=AssertionError(
            "unknown slash command leaked through to the agent"
        )
    )

    monkeypatch.setattr(
        gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"}
    )

    result = await runner._handle_message(_make_event("/definitely-not-a-command"))

    assert result is None
    adapter.send_reaction.assert_awaited_once_with("c1", "m1", "🤷")
    adapter.send.assert_not_awaited()
    runner._run_agent.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_slash_command_on_react_failure_falls_back_to_send(tmp_path, monkeypatch):
    """Setting ON but the reaction fails: send the guidance and delete it after 5s."""
    import gateway.run as gateway_run

    runner = _make_runner()
    adapter = runner.adapters[Platform.TELEGRAM]
    adapter.send_reaction = AsyncMock(return_value=False)
    adapter._settings_home = lambda _source: tmp_path
    save_personal_settings(tmp_path, "123", {"reactions_enabled": True})
    runner._delivery_adapter_for = lambda _source: adapter
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner._run_agent = AsyncMock(
        side_effect=AssertionError(
            "unknown slash command leaked through to the agent"
        )
    )

    monkeypatch.setattr(
        gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"}
    )

    result = await runner._handle_message(_make_event("/definitely-not-a-command"))

    assert result is None
    adapter.send_reaction.assert_awaited_once_with("c1", "m1", "🤷")
    adapter.send.assert_awaited_once()
    args, kwargs = adapter.send.await_args.args, adapter.send.await_args.kwargs
    assert "Unknown command" in args[1]
    assert kwargs["metadata"] == {"telegram_self_delete_after_s": 5}
    runner._run_agent.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_slash_command_without_delivery_adapter_returns_guidance(tmp_path, monkeypatch):
    """No delivery adapter (non-Telegram / bare runner): fail open, the plain
    guidance string is returned as before."""
    import gateway.run as gateway_run

    runner = _make_runner()
    adapter = runner.adapters[Platform.TELEGRAM]
    adapter.send_reaction = AsyncMock(return_value=True)
    runner._delivery_adapter_for = lambda _source: None
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner._run_agent = AsyncMock(
        side_effect=AssertionError(
            "unknown slash command leaked through to the agent"
        )
    )

    monkeypatch.setattr(
        gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"}
    )

    result = await runner._handle_message(_make_event("/definitely-not-a-command"))

    assert result is not None
    assert "Unknown command" in result
    assert "/definitely-not-a-command" in result
    assert "/help" in result
    assert "/commands" not in result
    adapter.send.assert_not_awaited()
    adapter.send_reaction.assert_not_awaited()
    runner._run_agent.assert_not_called()


@pytest.mark.asyncio
async def test_search_slash_is_known_and_falls_through_to_agent():
    from hermes_cli.commands import GATEWAY_KNOWN_COMMANDS, resolve_command

    command = resolve_command("search")
    assert command is not None
    assert command.gateway_only is True
    assert command.args_hint == "<query>"
    assert "search" in GATEWAY_KNOWN_COMMANDS

    runner = _make_runner()
    runner._gateway_plain_command_handlers = dict
    runner._gateway_idle_command_handlers = dict
    event = _make_event("/search latest Mars mission")
    handled, result = await runner._hm_dispatch_canonical_command(
        event, event.source, "test-session", "search"
    )

    assert (handled, result) == (False, None)
    assert event.text == "/search latest Mars mission"
    assert runner._hm_unknown_slash_reply("search", event.source) is None


@pytest.mark.asyncio
async def test_known_slash_command_not_flagged_as_unknown(monkeypatch):
    """A real built-in like /status must NOT hit the unknown-command guard."""
    runner = _make_runner()
    # Make _handle_status_command exist via the normal path by running a real
    # dispatch. If the guard fires, the return string will mention "Unknown".
    runner._running_agents[build_session_key(_make_source())] = MagicMock()

    result = await runner._handle_message(_make_event("/status"))

    assert result is not None
    assert "Unknown command" not in result


@pytest.mark.asyncio
async def test_egress_slash_command_reports_proxy_status(monkeypatch):
    # Fork: /egress stays a live command (upstream folded it into /status).
    runner = _make_runner()
    monkeypatch.setattr(
        "hermes_cli.proxy_cli.format_status_text",
        lambda: "Egress proxy status\nEnabled: no",
    )

    result = await runner._handle_message(_make_event("/egress"))

    assert result is not None
    assert "Egress proxy status" in result
    assert "Unknown command" not in result


@pytest.mark.asyncio
async def test_underscored_alias_for_hyphenated_builtin_not_flagged(monkeypatch):
    """Telegram autocomplete sends /codex_runtime for the /codex-runtime built-in.
    That must NOT be flagged as unknown."""
    import gateway.run as gateway_run

    runner = _make_runner()
    # Prevent real MCP work; we only care that the unknown guard doesn't fire.
    async def _noop_runtime(*_a, **_kw):
        return "runtime shown"

    runner._handle_codex_runtime_command = _noop_runtime  # type: ignore[attr-defined]

    monkeypatch.setattr(
        gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"}
    )

    result = await runner._handle_message(_make_event("/codex_runtime"))

    # Whatever /codex_runtime returns, it must not be the unknown-command guard.
    if result is not None:
        assert "Unknown command" not in result


def test_unknown_command_typo_suggests_closest_match():
    """A typo with one clear close match leads with the suggestion, keeps
    the unknown-command guidance (so a wrong guess is still harmless)."""
    from gateway.run_unknown_command import unknown_slash_reply

    text = unknown_slash_reply("modle", _make_source())

    assert text is not None
    assert "Did you mean /model?" in text
    assert "Unknown command `/modle`" in text
    assert "/help" in text


def test_unknown_command_far_from_everything_has_no_suggestion():
    """A command far from every built-in keeps the plain reply unchanged."""
    from gateway.run_unknown_command import unknown_slash_reply

    text = unknown_slash_reply("definitely-not-a-command", _make_source())

    assert text is not None
    assert "Did you mean" not in text
    assert "Unknown command" in text


def test_suggestion_respects_owner_and_chat_scope():
    """Owner-only commands are never suggested to a non-owner; DM-only
    never outside a DM; group-only never outside a group."""
    from gateway.run_unknown_command import suggest_command

    assert suggest_command("autonomou", chat_type="dm", is_owner=False) is None
    assert suggest_command("autonomou", chat_type="dm", is_owner=True) == "autonomous"
    assert suggest_command("autonomou", chat_type="group", is_owner=True) is None
    assert suggest_command("topi", chat_type="group", is_owner=True) is None
    assert suggest_command("topi", chat_type="dm", is_owner=True) == "topic"
    # Scope suppresses, never re-ranks: "/topi" in a group means /topic
    # (DM-only), not the next-best /stop — pinned by the None above.
    assert suggest_command("allowg", chat_type="dm", is_owner=True) is None
    assert suggest_command("allowg", chat_type="group", is_owner=False) is None
    assert suggest_command("allowg", chat_type="group", is_owner=True) == "allowgc"


def test_suggestion_needs_a_unique_best_match():
    """Junk gets no suggestion; a typo with a strictly best match gets
    exactly one suggestion ("/stat" is closest to /start by ratio)."""
    from gateway.run_unknown_command import suggest_command

    assert suggest_command("xyzabc", chat_type="dm", is_owner=True) is None
    assert suggest_command("stat", chat_type="dm", is_owner=True) == "start"
    assert suggest_command("modle", chat_type="dm", is_owner=False) == "model"


@pytest.mark.asyncio
async def test_unknown_command_typo_suggestion_is_sent_not_reacted(tmp_path, monkeypatch):
    """A suggestion is SENT (never just a 🤷 react) even with react ON,
    with the 5s self-delete — a react would hide the suggestion."""
    import gateway.run as gateway_run

    runner = _make_runner()
    adapter = runner.adapters[Platform.TELEGRAM]
    adapter.send_reaction = AsyncMock(return_value=True)
    adapter._settings_home = lambda _source: tmp_path
    save_personal_settings(tmp_path, "123", {"reactions_enabled": True})
    runner._delivery_adapter_for = lambda _source: adapter
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner._run_agent = AsyncMock(
        side_effect=AssertionError(
            "unknown slash command leaked through to the agent"
        )
    )

    monkeypatch.setattr(
        gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"}
    )

    result = await runner._handle_message(_make_event("/modle"))

    assert result is None
    adapter.send_reaction.assert_not_awaited()
    adapter.send.assert_awaited_once()
    args, kwargs = adapter.send.await_args.args, adapter.send.await_args.kwargs
    assert "Did you mean /model?" in args[1]
    assert "Unknown command `/modle`" in args[1]
    assert kwargs["reply_to"] == "m1"
    assert kwargs["metadata"] == {"telegram_self_delete_after_s": 5}
    runner._run_agent.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_command_typo_suggestion_without_delivery_adapter_returns_text(tmp_path, monkeypatch):
    """No delivery adapter: fail open, the suggestion text is returned as
    the plain string, as before."""
    import gateway.run as gateway_run

    runner = _make_runner()
    adapter = runner.adapters[Platform.TELEGRAM]
    adapter.send_reaction = AsyncMock(return_value=True)
    runner._delivery_adapter_for = lambda _source: None
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner._run_agent = AsyncMock(
        side_effect=AssertionError(
            "unknown slash command leaked through to the agent"
        )
    )

    monkeypatch.setattr(
        gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"}
    )

    result = await runner._handle_message(_make_event("/modle"))

    assert result is not None
    assert "Did you mean /model?" in result
    assert "Unknown command `/modle`" in result
    adapter.send.assert_not_awaited()
    adapter.send_reaction.assert_not_awaited()
    runner._run_agent.assert_not_called()


# ------------------------------------------------------------------
# command:<name> decision hook — deny / handled / rewrite
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_command_hook_rewrite_routes_to_plugin(monkeypatch):
    """A rewrite decision should re-resolve the command and route to the new one."""
    import gateway.run as gateway_run

    runner = _make_runner()
    runner._run_agent = AsyncMock(
        side_effect=AssertionError("rewritten command leaked to the agent")
    )

    call_log = []

    async def _emit_collect(event_type, ctx):
        call_log.append(event_type)
        if event_type == "command:status":
            return [
                {
                    "decision": "rewrite",
                    "command_name": "metricas",
                    "raw_args": "dias:7",
                }
            ]
        return []

    runner.hooks.emit_collect = AsyncMock(side_effect=_emit_collect)

    monkeypatch.setattr(
        gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"}
    )
    from hermes_cli import plugins as _plugins_mod

    monkeypatch.setattr(
        _plugins_mod,
        "get_plugin_commands",
        lambda: {"metricas": {"description": "Metrics", "args_hint": "dias:7"}},
    )
    monkeypatch.setattr(
        _plugins_mod,
        "get_plugin_command_handler",
        lambda name: (lambda args: f"metrics {args}") if name == "metricas" else None,
    )

    result = await runner._handle_message(_make_event("/status"))

    assert result == "metrics dias:7"
    # First emit_collect fires on the original command; after rewrite the
    # dispatcher does NOT re-fire for the new command (one decision per turn).
    assert call_log == ["command:status"]


@pytest.mark.asyncio
async def test_sync_plugin_command_runs_off_loop_thread(monkeypatch):
    """A sync plugin handler doing blocking I/O must run off the gateway loop thread,
    else the loop stops answering shutdown_watchdog probes and is killed with exit 75."""
    import threading
    import time

    import gateway.run as gateway_run
    from hermes_cli import plugins as _plugins_mod

    runner = _make_runner()
    seen_threads = []

    def _blocking_handler(args: str) -> str:
        seen_threads.append(threading.current_thread().name)
        time.sleep(0.15)
        return f"sync {args}"

    monkeypatch.setattr(
        _plugins_mod,
        "get_plugin_command_handler",
        lambda name: _blocking_handler if name == "slow-api" else None,
    )
    monkeypatch.setattr(
        gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"}
    )

    result = await runner._handle_message(_make_event("/slow-api arg"))

    assert result == "sync arg"
    assert seen_threads, "handler must have run"
    # pytest-asyncio runs the loop on the main thread; the blocking handler must not.
    assert seen_threads[0] != threading.main_thread().name
