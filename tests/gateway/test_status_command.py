from persistence_assembly import open_persistence, profile_scope
"""Tests for gateway /status behavior and token persistence."""

from datetime import datetime
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.session import (
    AsyncSessionStore,
    SessionEntry,
    SessionSource,
    SessionStore,
    build_session_key,
)
from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta
from terminal_backends.process_registry import ProcessSession, process_registry
from tests.fixtures.storage_seed import seed_session


def _make_source(platform: Platform = Platform.TELEGRAM) -> SessionSource:
    return SessionSource(
        platform=platform,
        user_id="u1",
        chat_id="c1",
        user_name="tester",
        chat_type="dm",
    )


def _make_event(text: str, *, platform: Platform = Platform.TELEGRAM) -> MessageEvent:
    return MessageEvent(
        text=text,
        source=_make_source(platform),
        message_id="m1",
    )


def _status_row(label: str, value: str) -> str:
    value = re.sub(r"`([^`]+)`", r"<code>\1</code>", value)
    return f"<td>{label}</td><td>{value}</td>"

def _row(**fields):
    """A session record as the storage interface returns it; fields /status reads and the test omits are None."""
    columns = ("model", "billing_provider", "billing_base_url", "title", "input_tokens", "output_tokens",
               "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")
    return SimpleNamespace(**{**dict.fromkeys(columns), **fields})


def _route(model, billing_provider, billing_base_url=None):
    """A recent-route usage row as the storage interface returns it."""
    return SimpleNamespace(route=SimpleNamespace(model=model, billing_provider=billing_provider,
                                                 billing_base_url=billing_base_url, billing_mode=None),
                           api_call_count=0)


def _make_runner(session_entry: SessionEntry, *, platform: Platform = Platform.TELEGRAM):
    from gateway.run import GatewayRunner

    class _Runner(GatewayRunner):
        persistence = None  # the storage interface handle the test gives the runner

    runner = object.__new__(_Runner)
    runner.config = GatewayConfig(
        platforms={platform: PlatformConfig(enabled=True, token="***")}
    )
    adapter = MagicMock()
    adapter.send = AsyncMock()
    adapter.send_command_card = AsyncMock(return_value=True)
    runner.adapters = {platform: adapter}
    runner._voice_mode = {}
    runner.hooks = SimpleNamespace(emit=AsyncMock(), loaded_hooks=False)
    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = session_entry
    runner.session_store.load_transcript.return_value = []
    runner.session_store.has_any_sessions.return_value = True
    runner.session_store.append_to_transcript = MagicMock()
    runner.session_store.rewrite_transcript = MagicMock()
    runner.session_store.update_session = MagicMock()
    runner._running_agents = {}
    runner._pending_messages = {}
    runner._session_db = MagicMock()
    runner.persistence = MagicMock()
    runner.persistence.aio.sessions.get_title = AsyncMock(return_value=None)
    runner.persistence.aio.usage.recent_route = AsyncMock(return_value=None)
    # Default: no DB row → /status reports 0 tokens.  Tests that exercise
    # the populated path override this.
    runner.persistence.aio.sessions.get = AsyncMock(return_value=None)
    runner._reasoning_config = None
    runner._provider_routing = {}
    runner._fallback_model = None
    runner._agent_cache = {}
    runner._agent_cache_lock = MagicMock()
    runner._show_reasoning = False
    runner._is_user_authorized = lambda _source: True
    runner._set_session_env = lambda _context: None
    runner._should_send_voice_reply = lambda *_args, **_kwargs: False
    runner._send_voice_reply = AsyncMock()
    runner._emit_gateway_run_progress = AsyncMock()
    return runner


async def _handle_and_card(runner, event):
    """Drive ``_handle_message`` and return the rich-card html it sent."""
    await runner._handle_message(event)
    card = runner.adapters[event.source.platform].send_command_card
    assert card.await_args is not None, "expected a Telegram rich card"
    return card.await_args.kwargs["html"]


async def _handle_context_and_card(runner, event):
    """Drive ``_handle_context_command`` and return the rich-card html it sent."""
    result = await runner._handle_context_command(event)
    assert result is None, "expected /context to send a rich card on Telegram"
    card = runner.adapters[event.source.platform].send_command_card
    assert card.await_args is not None, "expected a Telegram rich card"
    return card.await_args.kwargs["html"]


@pytest.mark.asyncio
async def test_status_command_reads_token_totals_from_session_db():
    """Regression test for #17158: /status must source token totals from the
    SQLite store (where run_agent.py persists them) and sum all component
    counts, not from SessionEntry (which the agent never writes)."""
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
        total_tokens=0,  # SessionEntry never gets written to — always 0.
    )
    runner = _make_runner(session_entry)
    runner.persistence.aio.sessions.get.return_value = _row(
        input_tokens=1000,
        output_tokens=250,
        cache_read_tokens=500,
        cache_write_tokens=100,
        reasoning_tokens=50,
    )

    result = await _handle_and_card(runner, _make_event("/status"))

    # 1000 + 250 + 500 + 100 + 50 = 1,900
    assert _status_row("Lifetime tokens billed", "1,900") in result


@pytest.mark.asyncio
async def test_status_command_includes_live_agent_model_and_context():
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
        total_tokens=0,
    )
    runner = _make_runner(session_entry)
    runner.persistence.aio.sessions.get.return_value = _row(
        input_tokens=1000,
        output_tokens=250,
        cache_read_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
        model="openai/gpt-test",
    )
    running_agent = SimpleNamespace(
        model="openai/gpt-test",
        provider="openai",
        context_compressor=_engine(12_345, 100_000),
        interrupt=MagicMock(),
    )
    runner._running_agents[build_session_key(_make_source())] = running_agent

    result = await _handle_and_card(runner, _make_event("/status"))

    assert _status_row("Model", "`openai/gpt-test` (openai)") in result
    assert _status_row("Context", "12,345 / 100,000 (12%) (pinned)") in result
    assert _status_row("Lifetime tokens billed", "1,250") in result


@pytest.mark.asyncio
async def test_status_command_uses_most_recent_persisted_model_route(tmp_path):
    """Persisted status uses the latest coherent route, not the lifetime-dominant route."""
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    runner = _make_runner(session_entry)
    runner.persistence = db = open_persistence(profile_scope(home=tmp_path))
    try:
        seed_session(db, "sess-1", "telegram", model="z-ai/glm-5.2")
        db.usage.queue_usage("sess-1", UsageDelta(
            tokens=TokenCounts(input_tokens=480),
            api_call_count=48,
            route=BillingRoute(model="z-ai/glm-5.2", billing_provider="nvidia",
                               billing_base_url="https://integrate.api.nvidia.com/v1/"),
        ))
        db.usage.queue_usage("sess-1", UsageDelta(
            tokens=TokenCounts(input_tokens=60),
            api_call_count=6,
            route=BillingRoute(model="upstage/solar-pro4:free", billing_provider="nous",
                               billing_base_url="https://inference-api.nousresearch.com/v1/"),
        ))
        db.usage.flush_usage()
        # Reproduce the inconsistent legacy summary observed in #87227.
        db.sessions.update_model("sess-1", "z-ai/glm-5.2")
        db.usage.set_billing_route(
            "sess-1",
            provider="nous",
            base_url="https://inference-api.nousresearch.com/v1/",
        )

        result = await _handle_and_card(runner, _make_event("/status"))

        assert _status_row("Model", "`upstage/solar-pro4:free` (nous)") in result
        assert _status_row("Model", "`z-ai/glm-5.2` (nvidia)") not in result
    finally:
        db.close()


@pytest.mark.asyncio
async def test_status_command_prefers_rehydrated_session_model_override(tmp_path):
    """A committed /model switch is current before the selected model records usage."""
    source = _make_source()
    store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    session_entry = store.get_or_create_session(source)
    runner = _make_runner(session_entry)
    runner.session_store = store
    runner._async_session_store = AsyncSessionStore(store)
    runner.persistence = db = open_persistence(profile_scope(home=tmp_path))
    try:
        seed_session(db, session_entry.session_id, "telegram", model="model-a")
        db.usage.queue_usage(session_entry.session_id, UsageDelta(
            tokens=TokenCounts(input_tokens=480),
            api_call_count=48,
            route=BillingRoute(model="model-a", billing_provider="provider-a"),
        ))
        db.usage.flush_usage()
        result = SimpleNamespace(
            new_model="model-b",
            target_provider="provider-b",
            provider_label="Provider B",
            api_key="secret",
            base_url="https://b.example/v1",
            api_mode=None,
            request_overrides={},
            runtime_capabilities={},
            alias_endpoint_applied=False,
        )
        switch_ctx = SimpleNamespace(
            session_key=session_entry.session_key,
            current_model="model-a",
            persist_global=False,
            restore_snapshot=None,
        )
        await runner._record_model_switch(
            result, switch_ctx, source=source, one_turn=False, picker=False
        )
        # Simulate a restart: /status must lazily recover the durable override.
        runner._session_state(session_entry.session_key).conversation.model_override = None

        status = await _handle_and_card(runner, _make_event("/status"))

        assert _status_row("Model", "`model-b` (provider-b)") in status
        assert _status_row("Model", "`model-a` (provider-a)") not in status
    finally:
        db.close()


def _runner_with_session_override(override: dict, *, last_prompt_tokens: int):
    """Runner whose session has a committed /model override but no resident agent (no compressor)."""
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    session_entry.last_prompt_tokens = last_prompt_tokens
    runner = _make_runner(session_entry)
    runner._session_state(session_entry.session_key).conversation.model_override = override
    return runner


@pytest.mark.asyncio
async def test_status_reads_policy_usage_under_the_source_profile_off_the_loop(monkeypatch, tmp_path):
    """A provider whose ``account_usage_policy()`` sets ``show_in_status`` is read inside the worker
    thread under the source's profile (its plugin + login), never on the event loop."""
    from threading import get_ident
    from hermes_constants import get_hermes_home

    runner = _runner_with_session_override(
        {"model": "pooled-test", "provider": "acme-pooled"}, last_prompt_tokens=0,
    )
    runner.config.multiplex_profiles = True
    runner._resolve_route_context = AsyncMock(return_value=None)
    runner._status_egress_lines = lambda source: []
    event = _make_event("/status")
    loop_thread = get_ident()

    def resolve(source):
        assert source is event.source and get_ident() != loop_thread
        return tmp_path

    def section(provider):
        assert get_ident() != loop_thread and get_hermes_home() == tmp_path
        return ["", f"{provider} pooled allowance"]

    runner._resolve_profile_home_for_source = resolve
    monkeypatch.setattr("hermes_cli.status_report.account_usage_status_lines", section)

    async def status_html():  # fork: Telegram /status sends a rich card, returns None
        assert await runner._handle_status_command(event) is None
        return runner.adapters[event.source.platform].send_command_card.await_args.kwargs["html"]

    assert "acme-pooled pooled allowance" in await status_html()

    def broken(provider):
        raise RuntimeError("provider down")

    monkeypatch.setattr("hermes_cli.status_report.account_usage_status_lines", broken)
    assert "pooled allowance" not in await status_html()


@pytest.mark.asyncio
async def test_status_command_resolves_window_of_session_only_model_switch():
    """After a session-only /model switch with no turn yet, /status must show used / window for the
    switched-to route (looked up against THAT route's endpoint, and never the default route's
    ``model.context_length`` pin) instead of the occupancy-only line (#111436)."""
    override = {"model": "kimi-k3", "provider": "kimi-coding",
                "base_url": "https://api.kimi.com/coding", "api_key": "sk-override"}
    runner = _runner_with_session_override(override, last_prompt_tokens=79_455)
    config = {"model": {"default": "default-model", "provider": "openrouter", "context_length": 80_000}}

    with patch("gateway.run._load_gateway_config", return_value=config), patch(
        "gateway.run._resolve_runtime_agent_kwargs"
    ) as default_runtime, patch(
        "agent.model_metadata.get_model_context_length", return_value=1_048_576
    ) as lookup:
        result = await _handle_and_card(runner, _make_event("/status"))

    assert _status_row("Model", "`kimi-k3` (kimi-coding)") in result
    assert _status_row("Context", "79,455 / 1,048,576 (8%)") in result
    assert "80,000" not in result
    default_runtime.assert_not_called()
    kwargs = lookup.call_args.kwargs
    assert (kwargs["base_url"], kwargs["api_key"], kwargs["provider"]) == (
        override["base_url"], override["api_key"], "kimi-coding")
    assert kwargs["config_context_length"] is None


@pytest.mark.asyncio
async def test_status_command_keeps_occupancy_only_for_unknown_model_window():
    """A model the resolver cannot size falls to DEFAULT_FALLBACK_CONTEXT; /status must not present
    that invented number as the window (a catalog-listed model of the same size still counts)."""
    from agent.context_default_record import mark_context_defaulted, records_context_defaults
    from agent.model_metadata import DEFAULT_FALLBACK_CONTEXT

    @records_context_defaults  # the resolver records that it defaulted; a catalog 256K below does not
    def _unsized(model, base_url="", **_kwargs):
        mark_context_defaulted()
        return DEFAULT_FALLBACK_CONTEXT

    runner = _runner_with_session_override(
        {"model": "proxy-mystery-model", "provider": "custom:proxy", "base_url": "http://127.0.0.1:1/v1"},
        last_prompt_tokens=4_321,
    )
    with patch("gateway.run._load_gateway_config", return_value={}), patch(
        "agent.model_metadata.get_model_context_length", _unsized
    ):
        result = await _handle_and_card(runner, _make_event("/status"))
    assert _status_row("Context", "~4,321 tokens") in result
    assert f"{DEFAULT_FALLBACK_CONTEXT:,}" not in result

    runner = _runner_with_session_override(
        {"model": "grok-4", "provider": "xai", "base_url": ""}, last_prompt_tokens=4_321)
    with patch("gateway.run._load_gateway_config", return_value={}), patch(
        "agent.model_metadata.get_model_context_length", return_value=DEFAULT_FALLBACK_CONTEXT
    ):
        result = await _handle_and_card(runner, _make_event("/status"))
    assert _status_row("Context", f"4,321 / {DEFAULT_FALLBACK_CONTEXT:,} (2%)") in result


@pytest.mark.asyncio
async def test_status_command_default_route_keeps_runtime_endpoint_and_context_pin():
    """No /model switch and no resident agent (first /status after a restart): the winner is the
    persisted route or the session row, which carry no endpoint of their own. The window must then
    be resolved against the default runtime route (custom base_url + key, ``model.context_length``
    pin intact) exactly as /context does, not against an empty endpoint that drops the pin."""
    config = {"model": {"default": "my-local-model", "provider": "custom",
                        "base_url": "http://127.0.0.1:1/v1", "context_length": 32_768}}
    runtime = {"model": "my-local-model", "provider": "custom",
               "base_url": "http://127.0.0.1:1/v1", "api_key": "local-key"}
    route = {"model": "my-local-model", "billing_provider": "custom"}
    for persisted_route, session_row in ((route, None), ({}, dict(route))):
        session_entry = SessionEntry(
            session_key=build_session_key(_make_source()),
            session_id="sess-1",
            created_at=datetime.now(),
            updated_at=datetime.now(),
            platform=Platform.TELEGRAM,
            chat_type="dm",
        )
        session_entry.last_prompt_tokens = 9_000
        runner = _make_runner(session_entry)
        runner.persistence.aio.sessions.get.return_value = _row(**session_row) if session_row else None
        runner.persistence.aio.usage.recent_route.return_value = _route(**persisted_route) if persisted_route else None

        with patch("gateway.run._load_gateway_config", return_value=config), patch(
            "gateway.run._resolve_runtime_agent_kwargs", return_value=runtime
        ) as default_runtime, patch(
            "agent.model_metadata.get_model_context_length",
            side_effect=lambda _model, **kw: kw["config_context_length"] or 8_192,
        ) as lookup:
            result = await _handle_and_card(runner, _make_event("/status"))

        assert _status_row("Model", "`my-local-model` (custom)") in result
        assert _status_row("Context", "9,000 / 32,768 (27%)") in result
        default_runtime.assert_called_once()
        kwargs = lookup.call_args.kwargs
        assert (kwargs["base_url"], kwargs["api_key"], kwargs["config_context_length"]) == (
            runtime["base_url"], runtime["api_key"], 32_768)


@pytest.mark.asyncio
async def test_agents_command_reports_active_agents_and_processes(monkeypatch):
    session_key = build_session_key(_make_source())
    session_entry = SessionEntry(
        session_key=session_key,
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
        total_tokens=0,
    )
    runner = _make_runner(session_entry)
    running_agent = SimpleNamespace(
        session_id="sess-running",
        model="openrouter/test-model",
        interrupt=MagicMock(),
        get_activity_summary=lambda: {"seconds_since_activity": 0},
    )
    runner._running_agents[session_key] = running_agent
    runner._session_state(session_key).turn.started_ts = time.time() - 8
    runner._background_tasks = set()

    process = ProcessSession(id="proc-1", command="sleep 30", session_key=session_key, started_at=time.time() - 17)
    monkeypatch.setattr(process_registry, "_running", {"proc-1": process})
    monkeypatch.setattr(process_registry, "_refresh_detached_session", lambda session: session)
    monkeypatch.setattr(process_registry, "_reconcile_local_exit", lambda session: None)

    result = await _handle_and_card(runner, _make_event("/agents"))

    assert "<strong>Active agents:</strong> 1" in result
    assert "<strong>Running background processes:</strong> 1" in result
    assert "proc-1" in result
    running_agent.interrupt.assert_not_called()


@pytest.mark.asyncio
async def test_tasks_alias_routes_to_agents_command(monkeypatch):
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
        total_tokens=0,
    )
    runner = _make_runner(session_entry)
    runner._background_tasks = set()

    class _FakeRegistry:
        def list_sessions(self):
            return []

    monkeypatch.setattr("terminal_backends.process_registry.process_registry", _FakeRegistry())

    result = await _handle_and_card(runner, _make_event("/tasks"))

    assert "Active Agents &amp; Tasks" in result


@pytest.mark.asyncio
async def test_first_run_slack_home_channel_onboarding_uses_parent_command(monkeypatch):
    import gateway.run as gateway_run

    session_entry = SessionEntry(
        session_key=build_session_key(_make_source(Platform.SLACK)),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.SLACK,
        chat_type="dm",
    )
    runner = _make_runner(session_entry, platform=Platform.SLACK)
    runner.session_store.load_transcript.return_value = []
    runner.session_store.has_any_sessions.return_value = False
    runner._run_agent = AsyncMock(
        return_value={
            "final_response": "ok",
            "messages": [],
            "tools": [],
            "history_offset": 0,
            "last_prompt_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "model": "openai/test-model",
        }
    )

    monkeypatch.delenv("SLACK_HOME_CHANNEL", raising=False)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"})
    monkeypatch.setattr(
        "agent.model_metadata.get_model_context_length",
        lambda *_args, **_kwargs: 100000,
    )

    result = await runner._handle_message(_make_event("hello", platform=Platform.SLACK))

    assert result == "ok"
    runner.adapters[Platform.SLACK].send.assert_awaited_once()
    onboarding = runner.adapters[Platform.SLACK].send.await_args.args[1]
    assert "/hermes sethome" in onboarding
    assert "Type /sethome" not in onboarding


@pytest.mark.asyncio
async def test_handle_message_stale_result_keeps_newer_generation_callback(monkeypatch):
    import gateway.run as gateway_run

    class _Adapter:
        def __init__(self):
            self._post_delivery_callbacks = {}

        async def send(self, *args, **kwargs):
            return None

        def pop_post_delivery_callback(self, session_key, *, generation=None):
            entry = self._post_delivery_callbacks.get(session_key)
            if entry is None:
                return None
            if isinstance(entry, tuple):
                entry_generation, callback = entry
                if generation is not None and entry_generation != generation:
                    return None
                self._post_delivery_callbacks.pop(session_key, None)
                return callback
            if generation is not None:
                return None
            return self._post_delivery_callbacks.pop(session_key, None)

    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    runner = _make_runner(session_entry)
    runner.session_store.load_transcript.return_value = [{"role": "user", "content": "earlier"}]
    session_key = session_entry.session_key
    adapter = _Adapter()
    runner.adapters[Platform.TELEGRAM] = adapter

    async def _stale_result(**kwargs):
        # Simulate a newer run claiming the callback slot before the stale run unwinds.
        runner._session_state(session_key).persistent.run_generation = 2
        adapter._post_delivery_callbacks[session_key] = (2, lambda: None)
        return {
            "final_response": "late reply",
            "messages": [],
            "tools": [],
            "history_offset": 0,
            "last_prompt_tokens": 80,
            "input_tokens": 120,
            "output_tokens": 45,
            "model": "openai/test-model",
        }

    runner._run_agent = AsyncMock(side_effect=_stale_result)

    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"})
    monkeypatch.setattr(
        "agent.model_metadata.get_model_context_length",
        lambda *_args, **_kwargs: 100000,
    )

    result = await runner._handle_message(_make_event("hello"))

    assert result is None
    assert session_key in adapter._post_delivery_callbacks
    assert adapter._post_delivery_callbacks[session_key][0] == 2


@pytest.mark.asyncio
async def test_profile_command_reports_source_stamped_profile(monkeypatch, tmp_path):
    """On a multiplexed gateway, /profile reports the profile SERVING the
    source (source.profile — URL prefix / per-credential adapter / room map),
    not the multiplexer's active profile, which is always the default and
    made /profile answer "default" in every persona chat."""
    hermes_home = tmp_path / ".hermes"
    profile_home = hermes_home / "profiles" / "milo"
    profile_home.mkdir(parents=True)
    (profile_home / "config.yaml").write_text("{}\n")  # identity marker: a bare dir is not a profile

    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    runner = _make_runner(session_entry)
    runner.config.multiplex_profiles = True
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    event = _make_event("/profile")
    event.source.profile = "milo"

    runner._delivery_adapter_for = lambda source: runner.adapters[Platform.TELEGRAM]
    await runner._handle_profile_command(event)
    card = runner.adapters[Platform.TELEGRAM].send_command_card
    assert card.await_args is not None, "expected a Telegram rich card"
    result = card.await_args.kwargs["html"]

    assert "<strong>Profile:</strong> <code>milo</code>" in result
    # The reply renders display_hermes_home() for the routed profile, which abbreviates a home
    # under $HOME to ``~/…``; compare against the same rendering rather than the raw path.
    from gateway.run import _profile_runtime_scope
    from hermes_constants import display_hermes_home

    with _profile_runtime_scope(profile_home):
        expected_home = display_hermes_home()
    assert f"<strong>Home:</strong> <code>{expected_home}</code>" in result


_CUSTOM_RELAY = "http://127.0.0.1:9/v1"
_CUSTOM_CONFIG = {"providers": {"wolverine": {"api": _CUSTOM_RELAY, "key_env": "WOLVERINE_KEY"}}}


def _custom_session_entry() -> SessionEntry:
    return SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-custom",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )


@pytest.mark.asyncio
async def test_status_names_the_named_custom_provider_a_live_agent_runs():
    """#179686: ``custom`` is the billing class every named entry reports; /status names the
    ``custom:<name>`` entry the live agent actually runs on, as /model does."""
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner._running_agents[session_entry.session_key] = SimpleNamespace(
        model="wolverine-30b", provider="custom", requested_provider="custom:wolverine",
        base_url=_CUSTOM_RELAY, context_compressor=_engine(1_000, 32_768), interrupt=MagicMock(),
    )
    with patch("hermes_cli.runtime_provider.load_config", return_value=_CUSTOM_CONFIG), patch(
        "gateway.run._load_gateway_config",
        return_value={"model": {"default": "wolverine-30b", "provider": "custom:wolverine"}},
    ):
        result = await _handle_and_card(runner, _make_event("/status"))  # fork: Telegram rich card
    assert _status_row("Model", "`wolverine-30b` (custom:wolverine)") in result


@pytest.mark.asyncio
async def test_status_names_the_named_custom_entry_a_cold_row_records():
    """No resident agent and no resolvable next turn: the SessionDB row's billing endpoint names
    the entry its bare ``custom`` billing provider came from."""
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner.persistence.aio.sessions.get.return_value = _row(
        model="wolverine-30b", billing_provider="custom", billing_base_url=_CUSTOM_RELAY,
    )
    runner._status_next_turn_route = MagicMock(return_value=("", "", ""))
    with patch("hermes_cli.runtime_provider.load_config", return_value=_CUSTOM_CONFIG), patch(
        "gateway.run._load_gateway_config", return_value={},
    ):
        result = await _handle_and_card(runner, _make_event("/status"))  # fork: Telegram rich card
    assert _status_row("Model", "`wolverine-30b` (custom:wolverine)") in result


@pytest.mark.asyncio
async def test_status_names_the_named_custom_entry_beyond_the_recorded_route():
    """A recorded route from an older default is replaced by the route the next turn resolves — and
    that route names its own entry, not the shared ``custom`` class."""
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner.persistence.aio.sessions.get.return_value = _row(
        model="old-model", billing_provider="openrouter", billing_base_url="https://old.example/v1",
    )
    runner._session_model_override = MagicMock(return_value=None)
    runtime = {"provider": "custom", "requested_provider": "custom:wolverine", "base_url": _CUSTOM_RELAY}
    with patch("hermes_cli.runtime_provider.load_config", return_value=_CUSTOM_CONFIG), patch(
        "gateway.run._load_gateway_config",
        return_value={"model": {"default": "wolverine-30b", "provider": "custom", "base_url": _CUSTOM_RELAY}},
    ), patch("gateway.run._resolve_runtime_agent_kwargs", return_value=runtime):
        result = await _handle_and_card(runner, _make_event("/status"))  # fork: Telegram rich card
    assert _status_row("Model", "`wolverine-30b` (custom:wolverine)") in result


@pytest.mark.asyncio
async def test_status_does_not_inherit_the_endpoint_of_an_entry_the_next_turn_left():
    """Two unnamed custom endpoints share the bare provider string: switching from the named entry to
    another bare ``custom`` endpoint must drop the recorded route, not relabel the old endpoint."""
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner.persistence.aio.sessions.get.return_value = _row(
        model="wolverine-30b", billing_provider="custom", billing_base_url=_CUSTOM_RELAY,
    )
    other_relay = "http://127.0.0.1:9/other/v1"
    runner._session_model_override = MagicMock(return_value=None)
    runner._status_next_turn_route = MagicMock(return_value=("wolverine-30b", "custom", other_relay))
    with patch("hermes_cli.runtime_provider.load_config", return_value=_CUSTOM_CONFIG), patch(
        "gateway.run._load_gateway_config", return_value={},
    ):
        result = await _handle_and_card(runner, _make_event("/status"))  # fork: Telegram rich card
    assert _status_row("Model", "`wolverine-30b` (custom)") in result


@pytest.mark.asyncio
async def test_status_falls_back_to_the_bare_provider_when_config_is_unavailable():
    """``ConfigBackendUnavailable`` is a ``SystemExit``: it must not abort /status."""
    from hermes_cli.config_backend import ConfigBackendUnavailable
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner._running_agents[session_entry.session_key] = SimpleNamespace(
        model="wolverine-30b", provider="custom", base_url=_CUSTOM_RELAY,
        context_compressor=_engine(1_000, 32_768), interrupt=MagicMock(),
    )
    with patch("hermes_cli.runtime_provider_custom.session_provider_identity",
               side_effect=ConfigBackendUnavailable("config backend down")), patch(
        "gateway.run._load_gateway_config", return_value={},
    ):
        result = await _handle_and_card(runner, _make_event("/status"))  # fork: Telegram rich card
    assert _status_row("Model", "`wolverine-30b` (custom)") in result


@pytest.mark.asyncio
async def test_status_names_a_secondary_profiles_own_custom_entry(tmp_path, monkeypatch):
    """A multiplexed secondary profile's ``custom:<name>`` comes from ITS config, not the default
    profile's entry on the same relay URL."""
    from gateway import run
    home = tmp_path / ".hermes"
    secondary = home / "profiles" / "secondary"
    secondary.mkdir(parents=True)
    (home / "config.yaml").write_text(json.dumps({"providers": {"other": {"api": _CUSTOM_RELAY}}}))
    (secondary / "config.yaml").write_text(json.dumps({
        "model": {"default": "wolverine-30b", "provider": "custom", "base_url": _CUSTOM_RELAY},
        **_CUSTOM_CONFIG,
    }))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(run, "_hermes_home", home)
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner.config.multiplex_profiles = True
    runner._resolve_route_context = AsyncMock(return_value=None)
    runner._session_model_override = MagicMock(return_value=None)
    runner._profile_scope_for_source = lambda _source: run._profile_runtime_scope(secondary)
    runner._status_session_db_facts = AsyncMock(return_value=(None, {}, 0, {}))
    runtime = {"provider": "custom", "requested_provider": "custom:wolverine", "base_url": _CUSTOM_RELAY}
    event = _make_event("/status")
    event.source.profile = "secondary"
    with patch("gateway.run._resolve_runtime_agent_kwargs", return_value=runtime):
        result = await runner._handle_status_command(event)
    assert _status_row("Model", "`wolverine-30b` (custom:wolverine)") in result


@pytest.mark.asyncio
async def test_status_route_lookup_uses_the_source_profiles_custom_entries(tmp_path, monkeypatch):
    """``_status_model_route_scoped`` names the entry from the SOURCE profile's config, while the
    route it returns keeps the raw ``custom`` the context-window lookup compares against config."""
    from gateway import run
    home = tmp_path / ".hermes"
    secondary = home / "profiles" / "secondary"
    secondary.mkdir(parents=True)
    (home / "config.yaml").write_text(json.dumps({"providers": {"other": {"api": _CUSTOM_RELAY}}}))
    (secondary / "config.yaml").write_text(json.dumps(_CUSTOM_CONFIG))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(run, "_hermes_home", home)
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner.config.multiplex_profiles = True
    runner._profile_scope_for_source = lambda _source: run._profile_runtime_scope(secondary)
    agent = SimpleNamespace(model="wolverine-30b", provider="custom", base_url=_CUSTOM_RELAY)
    model, provider, _used, _total, route = runner._status_model_route_scoped(
        _make_source(), agent, {}, {}, {}, session_entry, None)
    assert (model, provider) == ("wolverine-30b", "custom:wolverine")
    assert route["provider"] == "custom"


_SHARED_RELAY = "http://127.0.0.1:9/shared/v1"
_SHARED_CONFIG = {"providers": {
    "glm": {"api": _SHARED_RELAY, "default_model": "glm-5.3"},
    "deepseek": {"api": _SHARED_RELAY, "default_model": "deepseek-v4.1-flash"},
}}


@pytest.mark.asyncio
async def test_status_names_the_entry_serving_the_model_on_a_shared_relay_url():
    """Two named entries can share one relay URL: the model names the one that serves it."""
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner._running_agents[session_entry.session_key] = SimpleNamespace(
        model="deepseek-v4.1-flash", provider="custom", base_url=_SHARED_RELAY,
        context_compressor=_engine(1_000, 32_768), interrupt=MagicMock(),
    )
    with patch("hermes_cli.runtime_provider.load_config", return_value=_SHARED_CONFIG), patch(
        "gateway.run._load_gateway_config", return_value={},
    ):
        result = await _handle_and_card(runner, _make_event("/status"))  # fork: Telegram rich card
    assert _status_row("Model", "`deepseek-v4.1-flash` (custom:deepseek)") in result


# ── /context command tests ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_context_command_keeps_configured_window_without_resident_agent():
    """The no-agent fallback must not replace a custom-provider context pin."""
    model = "unsloth/Qwen3.8-27B-GGUF:Q8_0"
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-context-pin",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    session_entry.last_prompt_tokens = 66_570
    runner = _make_runner(session_entry)
    runner.persistence.aio.sessions.get.return_value = _row(model=model)

    config = {
        "model": {
            "default": model,
            "provider": "custom-local-qwen",
            "context_length": 262_144,
        },
        "custom_providers": [
            {
                "name": "custom-local-qwen",
                "base_url": "http://127.0.0.1:8080/v1",
                "models": {},
            }
        ],
    }
    runtime = {
        "provider": "custom-local-qwen",
        "base_url": "http://127.0.0.1:8080/v1",
        "api_key": "",
    }

    with patch("gateway.run._load_gateway_config", return_value=config), patch(
        "gateway.run._resolve_runtime_agent_kwargs", return_value=runtime
    ), patch(
        "hermes_cli.config.get_compatible_custom_providers",
        return_value=config["custom_providers"],
    ), patch(
        "agent.model_metadata.get_model_context_length",
        side_effect=lambda *args, **kwargs: kwargs.get("config_context_length") or 131_072,
    ) as context_lookup:
        result = await _handle_context_and_card(runner, _make_event("/context"))

    assert "<th>Measure</th><th>Tokens</th><th>Window</th>" in result
    assert "<td>In use</td><td>66,570</td><td>25%" in result
    assert "<td>Headroom</td><td>195,574</td>" in result
    assert "131,072" not in result
    from plugins.platforms.telegram.mtproto_rich import detect_rich_format, send_request
    from telethon import types
    assert result.startswith("<h1>Context window</h1>")
    assert detect_rich_format(result) == "html"
    request = send_request(types.InputPeerSelf(), result)
    assert isinstance(request.rich_message, types.InputRichMessageHTML)
    assert context_lookup.call_count == 1
    assert context_lookup.call_args.kwargs["config_context_length"] == 262_144


@pytest.mark.asyncio
async def test_context_cold_start_restores_persisted_usage_and_keeps_full_honest_layout():
    """After restart, durable window/usage and transcript estimates remain useful without inventing live state."""
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()), session_id="sess-cold-context",
        created_at=datetime.now(), updated_at=datetime.now(), platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    session_entry.last_prompt_tokens = 31_250
    runner = _make_runner(session_entry)
    runner._session_db.aio.sessions.get = AsyncMock(
        return_value=SimpleNamespace(
            as_session_row=lambda: {
                "model": "openai/gpt-test", "input_tokens": 1_000, "output_tokens": 600,
                "cache_read_tokens": 2_000, "cache_write_tokens": 80,
                "reasoning_tokens": 120, "api_call_count": 7,
            }))
    history = [
        {"role": "user", "content": "A persisted conversation message with enough text to estimate tokens."},
        {"role": "assistant", "content": "A persisted assistant reply for transcript-only reconstruction."},
    ]
    runner.session_store.load_transcript.return_value = history
    runner._resident_agent_for = lambda _key: None  # cold start: no compressor or prompt inventory in memory
    runner._resolve_context_figures = AsyncMock(
        return_value=(31_250, 128_000, "openai/gpt-test", "")
    )

    result = await _handle_context_and_card(runner, _make_event("/context all"))

    assert "<h2>Current model window</h2>" in result
    assert "<td>In use</td><td>31,250</td><td>24%</td>" in result
    assert "<td>Capacity</td><td>128,000</td><td>100%</td>" in result
    assert "<td>Headroom</td><td>96,750</td><td>76%</td>" in result
    assert "Cumulative session totals; these are not the current model window." in result
    assert "<td>Input</td><td>1,000</td>" in result
    assert "<td>Output</td><td>600</td>" in result
    assert "<td>Reasoning</td><td>120</td>" in result
    assert "<td>Cache read</td><td>2,000</td>" in result
    assert "<td>Cache write</td><td>80</td>" in result
    assert "<td>Total input + output + cache</td><td>3,680</td>" in result
    assert "Reasoning is reported separately and is part of output" in result
    assert "<td>API calls</td><td>7</td>" in result
    assert "Automatic compression" in result
    assert "Compression count" in result and "Unavailable after restart" in result
    assert "Conversation transcript (rough)" in result and "Share of window" in result
    assert "Context files and sizes" in result and "Inventory unavailable" in result
    assert "Toolsets and skills (/context all)" in result
    assert "Toolset breakdown unavailable" in result
    assert "Skill breakdown unavailable" in result
    # This used to be inserted as an untranslated Markdown footer into an HTML response.
    assert "_(Full compression" not in result
    assert "**" not in result
    assert "<h1>Context window</h1>" == result.splitlines()[0]
    runner._resolve_context_figures.assert_awaited_once()


def _engine(prompt_tokens: int, window: int, *, compressions: int = 0, savings: float = 0.0):
    """A real built-in engine with one provider reading: what /status, /usage and /context read through
    the typed ``ContextSnapshot``."""
    from agent.compaction.context_compressor import ContextCompressor
    engine = ContextCompressor(model="openai/gpt-test", config_context_length=window, quiet_mode=True)
    engine.update_from_response({"prompt_tokens": prompt_tokens, "completion_tokens": 0})
    engine.compression_count = compressions
    if savings:
        engine._last_compression_savings_pct = savings
    return engine


def _stub_agent(**overrides) -> SimpleNamespace:
    """Build a stub agent with the attributes _handle_context_command reads."""
    props = dict(
        model="openai/gpt-test",
        context_compressor=_engine(47_231, 200_000, compressions=2, savings=63.0),
        session_api_calls=47,
        session_input_tokens=410_000,
        session_output_tokens=38_000,
        session_reasoning_tokens=12_000,
        session_total_tokens=3_158_641,
        session_cache_read_tokens=2_900_000,
        session_cache_write_tokens=48_000,
    )
    props.update(overrides)
    return SimpleNamespace(**props)


@pytest.mark.asyncio
async def test_context_all_appends_expanded_listings():
    """/context all appends per-toolset and per-skill cost listings."""
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-6",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    runner = _make_runner(session_entry)
    agent = _stub_agent()
    runner._running_agents[session_entry.session_key] = agent

    fake_payload = {
        "categories": [
            {"id": "skills", "label": "Skills <estimate>", "tokens": 2_000},
        ],
        "context_max": 200_000,
        "context_percent": 24,
        "context_used": 47_231,
        "estimated_total": 2_000,
        "model": "openai/gpt-test",
    }
    fake_details = {
        "skills": [
            {"name": "<hermes-agent>", "index_tokens": 30, "skill_md_tokens": 2_500},
        ],
        "toolsets": [
            {"toolset": "<terminal>", "tool_count": 4, "schema_tokens": 5_100},
        ],
    }
    from unittest.mock import patch as _patch
    with _patch(
        "agent.compaction.ui.display.compute_session_context_breakdown",
        return_value=fake_payload,
    ), _patch(
        "agent.compaction.ui.display.compute_context_details",
        return_value=fake_details,
    ):
        result = await _handle_context_and_card(runner, _make_event("/context all"))

    assert "<details><summary>Toolsets by schema cost (1)" in result
    assert "&lt;terminal&gt;" in result and "5,100 tokens" in result
    assert "<details><summary>Skills by cost (1)" in result
    assert "&lt;hermes-agent&gt;" in result
    assert "&lt;Skills &lt;estimate&gt;&gt;" not in result
    assert "Skills &lt;estimate&gt;" in result
    assert "Auto-compression at 150,000 tokens (75%); 102,769 tokens to go." in result
    assert "Last savings" in result and "63%" in result
    assert "Cumulative session totals; these are not the current model window." in result
    assert "410,000" in result and "3,158,641" in result
    # Expanded view drops the hint
    assert "Use /context all" not in result


@pytest.mark.asyncio
async def test_context_for_a_group_does_not_read_another_users_private_agent():
    """The context lookup is bound to the inbound chat, never an owner's DM session."""
    tenant_source = SessionSource(
        platform=Platform.TELEGRAM, user_id="tenant-7", chat_id="group-7",
        user_name="tenant", chat_type="group",
    )
    owner_source = SessionSource(
        platform=Platform.TELEGRAM, user_id="owner-1", chat_id="owner-1",
        user_name="owner", chat_type="dm",
    )
    session_entry = SessionEntry(
        session_key=build_session_key(tenant_source), session_id="tenant-session",
        created_at=datetime.now(), updated_at=datetime.now(), platform=Platform.TELEGRAM,
        chat_type="group",
    )
    runner = _make_runner(session_entry)
    runner._running_agents[build_session_key(owner_source)] = _stub_agent(model="owner-private-model")
    looked_up = []
    runner._resident_agent_for = lambda key: looked_up.append(key) or runner._running_agents.get(key)
    runner._resolve_context_figures = AsyncMock(return_value=(0, 0, "", ""))

    result = await _handle_context_and_card(runner, MessageEvent(text="/context", source=tenant_source))

    assert "owner-private-model" not in result
    assert looked_up == [build_session_key(tenant_source)]


def test_context_rich_explanations_math_and_file_sizes_are_complete():
    from gateway.slash_commands_status import _telegram_context_html

    agent = _stub_agent(session_input_tokens=1_000, session_output_tokens=600,
                        session_reasoning_tokens=120, session_total_tokens=3_680,
                        session_cache_read_tokens=2_000, session_cache_write_tokens=80)
    agent.context_compressor.threshold_tokens = 150_000
    agent.context_compressor.threshold_percent = .75
    result = _telegram_context_html(
        agent=agent, ctx=agent.context_compressor, used=16_689, context_length=200_000,
        model_name='openrouter/free', estimated=False,
        payload={'categories': [
            {'label': 'System prompt', 'tokens': 2_000},
            {'label': 'Tool definitions', 'tokens': 10_000},
        ]}, files=[{'label': 'SOUL.md', 'chars': 668, 'est_tokens': 167, 'status': 'loaded'}],
        files_available=True,
    )
    assert 'Tokens are chunks of text, not messages.' in result
    assert 'Usage % = in-use tokens ÷ capacity × 100' in result
    assert '<td>In use</td><td>16,689</td><td>8%</td>' in result
    assert '<td>Headroom</td><td>183,311</td><td>92%</td>' in result
    assert '150,000 tokens (75%); 133,311 tokens to go.' in result
    assert 'Compression count</strong>　2' in result
    assert 'Each model call sends its context again' in result
    assert '<td>Total input + output + cache</td><td>3,680</td>' in result
    assert '<td>Reasoning</td><td>120</td>' in result
    assert 'avoids double-counting' in result
    assert '<td>System prompt</td><td>~2,000 tokens</td><td>~1.0%</td>' in result
    assert '<td>Tool definitions</td><td>~10,000 tokens</td><td>~5.0%</td>' in result
    assert '<td>SOUL.md</td><td>668 chars</td><td>~167 tokens</td><td>Loaded</td>' in result
    assert '<code>/context all</code>' in result


def test_context_expanded_lists_are_bounded_and_disclose_partial_display_counts():
    from gateway.slash_commands_status import _telegram_context_html
    from plugins.platforms.telegram.mtproto_rich import input_rich_message
    from telethon import types

    long_name = "'" * 1_000
    agent = _stub_agent()
    result = _telegram_context_html(
        agent=agent, ctx=agent.context_compressor, used=47_231, context_length=200_000,
        model_name=long_name, estimated=False, expanded=True,
        payload={'categories': [{'label': long_name, 'tokens': 1_000}] * 5},
        files=[{'label':long_name, 'chars':800, 'est_tokens':200, 'status':'loaded'}] * 70,
        files_available=True,
        details={'toolsets':[{'toolset':long_name, 'tool_count':4, 'schema_tokens':100}] * 80,
                 'skills':[{'name':long_name, 'index_tokens':30, 'skill_md_tokens':200}] * 90},
    )
    assert len(result) < 32_768
    assert 'Showing 20 of 70 context files.' in result
    assert 'Showing 15 of 80 toolsets.' in result
    assert 'Showing 15 of 90 skills.' in result
    assert result.count('<table>') == result.count('</table>')
    assert result.count('<details>') == result.count('</details>')
    native = input_rich_message(result)
    assert isinstance(native, types.InputRichMessageHTML) and bytes(native)


def test_status_host_lines_disk_uptime_sessions_commit():
    import time as _time

    from gateway.slash_commands_status import GatewayStatusCommandsMixin, _format_uptime

    assert _format_uptime(30) == "30s"
    assert _format_uptime(750) == "12m 30s"
    assert _format_uptime(4 * 3600 + 12 * 60) == "4h 12m"
    assert _format_uptime(3 * 86400 + 4 * 3600) == "3d 4h"

    runner = object.__new__(GatewayStatusCommandsMixin)
    runner._gateway_started_at = _time.time() - 750
    runner.session_store = SimpleNamespace(list_sessions=lambda: [object(), object(), object()])
    with patch("gateway.slash_commands_status._disk_status_value",
               return_value="3.2 GB free of 20.0 GB (84.0% used)"), \
         patch("gateway.slash_commands_status._commit_status_value",
               return_value="abc1234567 (main def6789012, 3 behind, 0 ahead)"):
        lines = runner._status_host_lines()
    assert lines == [
        "**Disk:** 3.2 GB free of 20.0 GB (84.0% used)",
        "**Uptime:** 12m 30s",
        "**Active Sessions:** 3",
        "**Commit:** `abc1234567 (main def6789012, 3 behind, 0 ahead)`",
    ]


def _context_entry(session_id: str, *, stored_prompt_tokens: int = 0,
                   platform: Platform = Platform.TELEGRAM) -> SessionEntry:
    entry = SessionEntry(session_key=build_session_key(_make_source(platform)), session_id=session_id,
                         created_at=datetime.now(), updated_at=datetime.now(), platform=platform,
                         chat_type="dm")
    entry.last_prompt_tokens = stored_prompt_tokens
    return entry


@pytest.mark.asyncio
async def test_context_full_view_reads_every_compaction_figure_off_the_snapshot():
    """The full view's trigger, its percent, the headroom to it, the count and the last savings are the
    engine's ``ContextSnapshot`` (the route plan the runtime compacts by), not raw ledger fields."""
    from agent.compaction.ui.display import context_snapshot
    # Discord: the plain-text view (Telegram renders the fork rich card instead).
    runner = _make_runner(_context_entry("sess-snap", platform=Platform.DISCORD), platform=Platform.DISCORD)
    agent = _stub_agent()
    snapshot = context_snapshot(agent)
    assert snapshot is not None and snapshot.threshold_tokens > snapshot.used_tokens == 47_231
    with patch.object(type(runner), "_resident_agent_for", lambda self, key: agent, create=True), \
            patch.object(type(runner), "_context_breakdown_block", lambda self, *a: [], create=True):
        result = await runner._handle_context_command(_make_event("/context", platform=Platform.DISCORD))

    assert f"In use: 47,231 / 200,000 ({snapshot.percent}%)" in result
    assert (f"Auto-compresses at: {snapshot.threshold_tokens:,} ({snapshot.threshold_percent * 100:.0f}%) "
            f"— {snapshot.headroom_tokens:,} to go") in result
    assert "Compressions this session: 2" in result
    assert "Last compression freed: 63% of context" in result


@pytest.mark.asyncio
async def test_surfaces_show_no_pre_compaction_figure_while_awaiting_the_first_reading():
    """Right after a compaction the engine's last reading priced the old prompt, and so did the figure the
    SessionStore kept. /status, /usage and /context must not show either as the current occupancy."""
    from gateway.slash_commands_status import _usage_agent_stats_lines
    stale = 181_234
    agent = _stub_agent(provider="openai", interrupt=MagicMock(), get_rate_limit_state=lambda: None)
    agent.context_compressor.update_from_response({"prompt_tokens": stale, "completion_tokens": 0})
    agent.context_compressor.awaiting_real_usage_after_compression = True  # what a committed compaction leaves
    runner = _make_runner(_context_entry("sess-await", stored_prompt_tokens=stale, platform=Platform.DISCORD),
                          platform=Platform.DISCORD)
    runner._running_agents[build_session_key(_make_source(Platform.DISCORD))] = agent

    status = await runner._handle_message(_make_event("/status", platform=Platform.DISCORD))
    usage = "\n".join(_usage_agent_stats_lines(agent, include_rate_limits=False))
    with patch.object(type(runner), "_resident_agent_for", lambda self, key: agent, create=True), \
            patch.object(type(runner), "_context_breakdown_block", lambda self, *a: [], create=True):
        context = await runner._handle_context_command(_make_event("/context", platform=Platform.DISCORD))

    for text in (status, usage, context):
        assert f"{stale:,}" not in text
    assert "**Context:** 0 / 200,000 (0%)" in status
    assert "Context:" not in usage and "Compressions: 2" in usage
    assert "In use:" not in context
    # The live agent's details survive the compaction; only the gauge and the trigger headroom wait.
    assert "Compressions this session: 2" in context and "200,000" in context
    assert "Auto-compresses at" not in context and "Estimated context" not in context

    # The first real reading after the compaction is shown again everywhere.
    agent.context_compressor.update_from_response({"prompt_tokens": 61_000, "completion_tokens": 0})
    status = await runner._handle_message(_make_event("/status", platform=Platform.DISCORD))
    assert "**Context:** 61,000 / 200,000 (30%)" in status
    assert any("61,000 / 200,000 (30%)" in line for line in _usage_agent_stats_lines(agent, include_rate_limits=False))
