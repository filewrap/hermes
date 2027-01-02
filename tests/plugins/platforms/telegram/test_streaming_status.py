"""Streaming status (Beta): instant working line inside the streaming draft only."""
import asyncio
from types import SimpleNamespace

import pytest
from telethon import types

from gateway.config import PlatformConfig
from plugins.platforms.telegram.streaming_response import (
    ResponseStreamDraft,
    streaming_status_enabled,
    streaming_status_line,
)
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter
from tests.waiting import async_wait_until


class _Client:
    def __init__(self):
        self.sent = []

    async def __call__(self, request):
        self.sent.append(request)
        return SimpleNamespace()


def _adapter(client, extra=None):
    adapter = SimpleNamespace(_client=client)
    adapter.config = PlatformConfig(extra=extra or {})
    adapter._truthy_setting = TelethonAdapter._truthy_setting
    adapter._peer_cache = {}

    async def _input_peer_for(chat_id):
        return types.InputPeerUser(int(chat_id), 123)

    adapter._input_peer_for = _input_peer_for
    adapter._remember_peer = lambda chat_id, peer: adapter._peer_cache.__setitem__(str(chat_id), peer)
    return adapter


def _all_text(node, out=None):
    out = [] if out is None else out
    if node is None:
        return out
    text = getattr(node, "text", None)
    if isinstance(text, str) and text:
        out.append(text)
    elif text is not None:
        _all_text(text, out)
    for sub in getattr(node, "texts", []) or []:
        _all_text(sub, out)
    for item in getattr(node, "items", []) or []:
        _all_text(item, out)
    for block in getattr(node, "blocks", []) or []:
        _all_text(block, out)
    return out


def _frames(client):
    frames = []
    for request in client.sent:
        if type(request).__name__ != "SetTypingRequest":
            continue
        action = request.action
        if type(action).__name__ == "InputSendMessageRichMessageDraftAction":
            rich = action.rich_message
            if type(rich).__name__ == "InputRichMessageMarkdown":
                frames.append(rich.markdown)
            else:
                frames.append(" ".join(_all_text(rich)))
        elif type(action).__name__ == "SendMessageTextDraftAction":
            frames.append(action.text.text)
    return frames


def test_status_defaults_off_and_extra_enables():
    assert streaming_status_enabled(_adapter(_Client())) is False
    assert streaming_status_enabled(_adapter(_Client(), {"streaming_status": True})) is True


def test_status_line_angles():
    # Very small thing: emoji only.
    assert streaming_status_line("todo_list", {}) == "📋"
    # Bigger task: one line, at least two words.
    assert streaming_status_line("search_files", {"pattern": "x"}) == "🔍 Checking files"
    assert streaming_status_line("read_file", {"path": "a.py"}) == "📖 Reading files"
    assert streaming_status_line("skill_view", {"name": "x"}) == "📚 Reading skills"
    # Intent-clear terminal mapping.
    assert streaming_status_line("terminal", {"command": "rm -rf build"}) == "🗑️ Removing files"
    assert streaming_status_line("terminal", {"command": "pytest -q"}) == "🐛 Finding bugs"
    assert streaming_status_line("terminal", {"command": "ls -la"}) == "🔍 Checking files"
    # Unknown intent stays honest generic, never invents.
    assert streaming_status_line("terminal", {"command": "frobnicate --all"}) == "⚡ Running commands"
    assert streaming_status_line("some_plugin_tool", {}) == "⚡ Working on it"


def test_sink_factory_status_only_when_beta_on():
    client = _Client()

    def _sink(extra):
        adapter = TelethonAdapter(PlatformConfig(extra=extra))
        adapter._client = client
        source = SimpleNamespace(chat_id="77", thread_id=None, chat_type="dm")
        return adapter.streaming_response_sink(source, None)

    assert _sink({}) is None
    sink = _sink({"streaming_status": True})
    assert isinstance(sink, ResponseStreamDraft)
    assert sink.status_enabled is True
    assert sink.status_only is True
    sink2 = _sink({"streaming_response": True})
    assert sink2.status_enabled is False
    sink3 = _sink({"streaming_response": True, "streaming_status": True})
    assert sink3.status_enabled is True
    assert sink3.status_only is False


@pytest.mark.asyncio
async def test_status_inside_draft_clears_and_never_in_final():
    client = _Client()
    sink = ResponseStreamDraft(_adapter(client), "77", loop=asyncio.get_running_loop(),
                               min_interval_s=60, status_enabled=True)
    try:
        sink.prime_thinking_placeholder()
        # Status bypasses the 60s throttle: instant.
        sink.on_tool_status("🔍 Checking files", call_id="c1")
        sink.on_tool_status("🗑️ Removing files", call_id="c2")
        await async_wait_until(lambda: any("Removing files +1" in f for f in _frames(client)))
        # Completing latest falls back to still-running earlier call.
        sink.on_tool_status_clear(call_id="c2")
        await async_wait_until(lambda: _frames(client)[-1].strip().endswith("Checking files"))
        sink.on_tool_status_clear(call_id="c1")
        await async_wait_until(lambda: _frames(client)[-1] == "Thinking")
        # Status never leaks into partial/final text.
        assert "Checking" not in sink.partial_text
        sink.finish_sync_draft("Done answer")
        await async_wait_until(lambda: _frames(client)[-1] == "Done answer")
        assert "Checking" not in _frames(client)[-1]
    finally:
        sink.cancel()


@pytest.mark.asyncio
async def test_status_only_sink_ignores_content_and_reasoning():
    client = _Client()
    sink = ResponseStreamDraft(_adapter(client), "77", loop=asyncio.get_running_loop(),
                               min_interval_s=0, status_enabled=True, status_only=True)
    try:
        sink.on_reasoning("secret reasoning")
        sink.on_content("streamed content")
        sink.on_tool_status("📖 Reading files", call_id="c1")
        await async_wait_until(lambda: len(_frames(client)) >= 1)
        joined = " ".join(_frames(client))
        assert "Reading files" in joined
        assert "secret reasoning" not in joined
        assert "streamed content" not in joined
        assert sink.partial_text == ""
    finally:
        sink.cancel()


@pytest.mark.asyncio
async def test_status_rides_above_content_frame():
    client = _Client()
    sink = ResponseStreamDraft(_adapter(client), "77", loop=asyncio.get_running_loop(),
                               min_interval_s=0, status_enabled=True)
    try:
        sink.on_content("Hello")
        sink.on_tool_status("🔍 Checking files", call_id="c1")
        await async_wait_until(lambda: any("Checking files" in f and "Hello" in f
                                           for f in _frames(client)))
    finally:
        sink.cancel()


def test_dm_forum_topic_targets_topic_and_plain_group_no_sink():
    client = _Client()
    def _sink(source):
        adapter = TelethonAdapter(PlatformConfig(extra={"streaming_status": True}))
        adapter._client = client
        return adapter.streaming_response_sink(source, None)
    # Forum inside DM: multiple chats in one bot, not a group chat.
    sink = _sink(SimpleNamespace(chat_id="77", thread_id="4242", chat_type="dm"))
    assert sink is not None and sink._top_msg_id == 4242
    # Plain group: no draft exists, status honestly absent.
    assert _sink(SimpleNamespace(chat_id="-1001", thread_id=None, chat_type="group")) is None


@pytest.mark.asyncio
async def test_fast_tool_min_display_and_parallel_count_and_elapsed():
    client = _Client()
    now = [1000.0]
    sink = ResponseStreamDraft(_adapter(client), "77", loop=asyncio.get_running_loop(),
                               min_interval_s=60, status_enabled=True,
                               time_fn=lambda: now[0])
    try:
        sink.prime_thinking_placeholder()
        sink.on_tool_status("⚡ Running commands", call_id="a")
        sink.on_tool_status("⚡ Running commands", call_id="b")
        sink.on_tool_status("⚡ Running commands", call_id="c")
        assert sink.status_line == "⚡ Running commands +2"
        await async_wait_until(lambda: any("Running commands" in f for f in _frames(client)))
        # Millisecond completion: line held for min display, not strobed away.
        sink.on_tool_status_clear(call_id="a")
        sink.on_tool_status_clear(call_id="b")
        sink.on_tool_status_clear(call_id="c")
        assert _frames(client)[-1] != "Thinking"
        now[0] += 1.0
        await async_wait_until(lambda: _frames(client)[-1] == "Thinking")
        # Long silent tool: elapsed on the line.
        sink.on_tool_status("🔍 Checking files", call_id="slow")
        now[0] += 16
        assert sink.status_line == "🔍 Checking files · 15s"
    finally:
        sink.cancel()
