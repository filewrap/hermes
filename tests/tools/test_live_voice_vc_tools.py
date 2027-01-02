"""Text-side VC tools: same manager/session as Live, visible on Telegram.

Regression: live_voice sat in telegram_admin, which tool-search deferral
hid behind the catalog stub; the model answered "no VC way" instead of
joining. The VC surface is its own Telegram-platform toolset so it stays
direct (never deferred) in Telegram sessions and absent elsewhere.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

VC_TOOLS = [
    "vc_participants", "vc_invite", "vc_mute", "vc_unmute", "vc_volume",
    "vc_leave", "vc_end", "vc_title", "vc_join_muted", "vc_messages",
    "vc_record", "vc_invite_link", "vc_message",
]


def test_vc_surface_is_direct_in_telegram_sessions():
    from tools.schemas import get_tool_definitions
    from tools.toolsets import _get_platform_tools, get_toolset

    assert set(get_toolset("telegram_vc")["tools"]) == {"live_voice", *VC_TOOLS}
    for config in ({}, {"platform_toolsets": {"telegram": ["web", "file"]}}):
        enabled = sorted(_get_platform_tools(config, "telegram"))
        assert "telegram_vc" in enabled
        names = [d["function"]["name"] for d in get_tool_definitions(
            enabled_toolsets=enabled, quiet_mode=True)]
        # Direct schemas, not deferred behind tool_search.
        for name in ["live_voice", *VC_TOOLS]:
            assert name in names


def test_vc_surface_absent_off_telegram():
    from tools.toolsets import session_disabled_toolsets

    assert "telegram_vc" in session_disabled_toolsets(None, "discord")
    assert "telegram_vc" not in (session_disabled_toolsets(None, "telegram") or [])


def test_join_description_maps_vc_requests():
    from tools.live_voice_tool import LIVE_VOICE_SCHEMA

    desc = LIVE_VOICE_SCHEMA["description"]
    assert "VC pe aake baat kar" in desc
    assert "action=join" in desc
    assert "with your Use" not in desc  # the old broken sentence


class _Assistant:
    def __init__(self):
        self.requests = []

    async def get_input_entity(self, entity):
        return ("peer", getattr(entity, "id", entity))

    async def get_entity(self, target):
        return SimpleNamespace(id=7, first_name="Owner", username="owner")

    async def __call__(self, request):
        self.requests.append(request)
        if type(request).__name__ == "GetFullChannelRequest":
            return SimpleNamespace(full_chat=SimpleNamespace(call="CALL"))
        return SimpleNamespace()


def _live_manager(tmp_path, monkeypatch, cfg=None):
    import plugins.platforms.telegram.live_voice.manager as manager_mod
    from plugins.platforms.telegram.live_voice.manager import LiveVoiceManager

    monkeypatch.setattr(manager_mod, "_config", lambda: cfg or {"owner_id": 7})
    manager = LiveVoiceManager(home=tmp_path)
    manager.state = "live"
    manager.chat_id = -1001
    manager._assistant = _Assistant()
    manager._assistant_id = 42
    manager.participants = {7: "Owner"}
    return manager


def test_execute_vc_tool_refuses_without_active_call(tmp_path, monkeypatch):
    manager = _live_manager(tmp_path, monkeypatch)
    manager.state = "idle"
    manager.chat_id = None
    result = asyncio.run(manager.execute_vc_tool(
        "vc_participants", {}, actor_id=7, chat_id=-1001))
    assert "join" in result.lower()


def test_execute_vc_tool_refuses_other_chat(tmp_path, monkeypatch):
    manager = _live_manager(tmp_path, monkeypatch)
    result = asyncio.run(manager.execute_vc_tool(
        "vc_title", {"title": "X"}, actor_id=7, chat_id=-2002))
    assert "different chat" in result
    assert manager._assistant.requests == []


def test_execute_vc_tool_rejects_non_vc_names(tmp_path, monkeypatch):
    manager = _live_manager(tmp_path, monkeypatch)
    for name in ("ask_hermes", "nope"):
        result = asyncio.run(manager.execute_vc_tool(
            name, {}, actor_id=7, chat_id=-1001))
        assert "Unknown" in result


def test_execute_vc_tool_owner_guard_uses_text_actor(tmp_path, monkeypatch):
    async def run():
        manager = _live_manager(tmp_path, monkeypatch)
        # A non-owner text actor cannot end/record/mute others, even
        # though no voice speaker is set.
        for name, args in (("vc_end", {}),
                           ("vc_record", {"start": True}),
                           ("vc_mute", {"user": "Owner"})):
            result = await manager.execute_vc_tool(
                name, args, actor_id=99, chat_id=-1001)
            assert "owner-only" in result, (name, result)
        assert manager._assistant.requests == []
        # The owner actor dispatches through the same phone.* path.
        result = await manager.execute_vc_tool(
            "vc_title", {"title": "Chill"}, actor_id=7, chat_id=-1001)
        assert "title is now Chill" in result
        kinds = [type(r).__name__ for r in manager._assistant.requests]
        assert "EditGroupCallTitleRequest" in kinds

    asyncio.run(run())


def test_execute_vc_tool_routes_every_vc_name(tmp_path, monkeypatch):
    async def run():
        manager = _live_manager(tmp_path, monkeypatch)
        seen = []

        async def fake(self, args):
            seen.append(args)
            return "ok"

        handlers = {name: fake for name in VC_TOOLS}
        monkeypatch.setattr(type(manager), "_TOOL_HANDLERS",
                            {**type(manager)._TOOL_HANDLERS, **handlers})
        for name in VC_TOOLS:
            assert await manager.execute_vc_tool(
                name, {}, actor_id=7, chat_id=-1001) == "ok"
        assert len(seen) == len(VC_TOOLS)

    asyncio.run(run())


def test_vc_tool_handler_requires_telegram_session(monkeypatch):
    from tools.live_voice_tool import VC_TOOL_SCHEMAS, make_vc_tool_handler

    assert [s["name"] for s in VC_TOOL_SCHEMAS] == VC_TOOLS
    monkeypatch.delenv("HERMES_SESSION_PLATFORM", raising=False)
    result = make_vc_tool_handler("vc_participants")({})
    assert "Telegram" in result


def test_rejoin_action_and_compact_status():
    from tools.live_voice_tool import LIVE_VOICE_SCHEMA, _compact_status

    assert "rejoin" in LIVE_VOICE_SCHEMA["parameters"]["properties"]["action"]["enum"]
    full = {
        "state": "live", "transport": "api_key", "last_transport": "ephemeral_token",
        "model": "gemini-3.8-live", "behaviour": {"x": True},
        "schedules": [{"id": "1"}], "persona": "blunt",
    }
    compact = _compact_status(full)
    assert compact["transport"] == "api_key"
    assert "behaviour" not in compact and "schedules" not in compact
    assert "persona" not in compact


def test_gemini_quota_falls_back_to_luvi():
    import asyncio as _asyncio

    from plugins.platforms.telegram.live_voice.gemini_live import (
        GeminiLiveClient, GeminiLiveConfig, GeminiLiveError,
    )

    async def run():
        cfg = GeminiLiveConfig(
            api_key="k", model="gemini-3.8-live",
            token_url="https://example.invalid/mint", transport="api_key")
        client = GeminiLiveClient(cfg, lambda *a: None)
        attempts = []

        async def fake_connect():
            attempts.append(client._use_token)
            if not client._use_token:
                raise GeminiLiveError("1011 quota exceeded", quota=True)
            client.transport_used = "ephemeral_token"

        client._connect = fake_connect
        await client.open()
        assert attempts == [False, True]
        assert client.transport_used == "ephemeral_token"
        assert "Luvi ok" in client.quota_state

    _asyncio.run(run())
