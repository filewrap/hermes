"""Offline regressions at the Telegram research command and search tool boundaries."""
import asyncio
from dataclasses import dataclass, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import Platform
from gateway.deep_research_sessions import create_session, update_session
from gateway.deep_research_sources import successful_read_sources
from gateway.run_turn_runner import TurnRunner
from plugins.platforms.telegram.deep_research_ui import TelegramDeepResearchUI
from tools import web_tools_extract as extract, web_tools_truncate as truncate


@dataclass
class Source:
    chat_id: str = "10"
    thread_id: str | None = None
    user_id: str = "1001"
    user_name: str = "Owner"
    chat_type: str = "dm"


def _session(home, source, query, status):
    row = create_session(home, source.user_id, query, chat_id=source.chat_id,
                         chat_type=source.chat_type, thread_id=source.thread_id)
    return update_session(home, source.user_id, row["session_id"], status=status)


def _ui(home):
    adapter = SimpleNamespace(
        send=AsyncMock(), handle_message=AsyncMock(), _settings_ui=lambda: SimpleNamespace(_home=lambda _: home),
        _event_session_key=lambda e: e.source.thread_id,
        _active_sessions={"77": SimpleNamespace(is_set=lambda: False)},
    )
    return TelegramDeepResearchUI(adapter)


def test_deepresearch_status_resume_stop_survive_newer_sessions_in_other_chats(tmp_path, monkeypatch):
    # Fix timestamps, not directory iteration order: records have second precision.
    counter = iter(range(1000))
    monkeypatch.setattr("gateway.deep_research_sessions._utc_now", lambda: f"{next(counter):06}")
    source = Source()
    active = _session(tmp_path, replace(source, thread_id="77"), "read this", "running")
    paused = _session(tmp_path, replace(source, thread_id="88"), "resume this", "paused")
    for n in range(12):
        _session(tmp_path, replace(source, chat_id="20"), f"other work {n}", "completed")
    ui = _ui(tmp_path)
    ui._send_card = AsyncMock(return_value="111")
    ui._resume_session = AsyncMock()

    async def run():
        await ui.handle_command(SimpleNamespace(), source, "status")
        card = ui._send_card.await_args.args[1]
        assert active["session_id"] in card and paused["session_id"] in card
        assert "other work" not in card
        await ui.handle_command(SimpleNamespace(), source, "resume")
        await asyncio.gather(*list(ui._tasks.values()))
        assert ui._resume_session.await_args.args[1] == paused["session_id"]
        await ui.handle_command(SimpleNamespace(), source, "stop", reply_to=1)
        stop = ui.adapter.handle_message.await_args.args[0]
        assert stop.text == "/stop" and stop.source.thread_id == "77"
    asyncio.run(run())


def test_research_stop_never_cancels_an_unrelated_turn(tmp_path):
    source = Source()
    _session(tmp_path, replace(source, thread_id="77"), "only active job", "running")
    ui = _ui(tmp_path)
    asyncio.run(ui.handle_command(SimpleNamespace(), replace(source, thread_id="99"), "stop"))
    ui.adapter.handle_message.assert_not_awaited()
    assert "no active research" in ui.adapter.send.await_args.args[1].lower()


def test_root_stop_offers_a_choice_even_with_many_recent_completed_jobs(tmp_path, monkeypatch):
    times = iter(range(200))
    monkeypatch.setattr("gateway.deep_research_sessions._utc_now", lambda: f"{next(times):06}")
    source = Source()
    _session(tmp_path, replace(source, thread_id="77"), "first", "running")
    _session(tmp_path, replace(source, thread_id="88"), "second", "running")
    for n in range(12):
        _session(tmp_path, source, f"finished {n}", "completed")
    ui = _ui(tmp_path)
    asyncio.run(ui.handle_command(SimpleNamespace(), source, "stop"))
    ui.adapter.handle_message.assert_not_awaited()
    assert "more than one" in ui.adapter.send.await_args.args[1].lower()


def test_research_status_accepts_a_pasted_newline(tmp_path):
    ui = _ui(tmp_path)
    ui._show_sessions = AsyncMock()
    asyncio.run(ui.handle_command(SimpleNamespace(), Source(), "status\n012345abcdef"))
    assert ui._show_sessions.await_args.kwargs["session_id"] == "012345abcdef"


@pytest.mark.parametrize(("authored", "display", "enabled"), [
    ("/search@Hermes fixture", "[Sat 2026-12-19 12:34:56 UTC] /search@Hermes fixture", True),
    ("Tell me more", "[context]\n/search a quoted example", False),
    (None, "/search fallback", True),
    ("/search", "/search without a real query", False),
])
def test_search_detects_authored_command_not_decorated_model_text(authored, display, enabled):
    ctx = SimpleNamespace(source=SimpleNamespace(platform=Platform.TELEGRAM), title_user_message=authored,
                          message=display, deep_research=None)
    with patch("gateway.session_authorities.active_authority", return_value=None):
        runner = TurnRunner(SimpleNamespace(), ctx)
    assert runner.search_progress_enabled is enabled
    assert runner._search_task_requested is enabled


@pytest.mark.parametrize("cached", [False, True])
def test_search_and_research_record_same_redirect_after_cold_and_cached_extract(cached):
    old, final = "https://example.org/summary", "https://example.org/2026/report"
    provider = SimpleNamespace(name="fixture")
    hit = {"url": old, "final_url": final, "content": "Report", "title": "A", "error": None}
    fetched = {"url": final, "content": "Report", "title": "A", "metadata": {"sourceURL": old, "unused": "omit"}}
    fetch = AsyncMock(return_value=([fetched], False))
    with patch("tools.web_result_cache.extract_cache_get", return_value=hit if cached else None), \
         patch("tools.web_result_cache.extract_cache_put", return_value=False), \
         patch("tools.website_policy.check_website_access", return_value=None), \
         patch("tools.fetch_guard.async_is_url_allowed", AsyncMock(return_value=True)), \
         patch.object(extract, "_fetch_with_rescue", fetch):
        rows = truncate._trim_results(asyncio.run(extract._extract_safe_urls(provider, [old], None)))
    assert fetch.await_count == (0 if cached else 1)
    assert "metadata" not in rows[0]
    reads = successful_read_sources("web_extract", {"results": rows})
    assert [(r["url"], r.get("requested_url")) for r in reads] == [(final, old)]


def test_extract_does_not_promote_an_unrequested_url_to_a_citation_alias():
    asked, target, other = "https://example.org/asked", "https://example.org/report", "https://example.org/other"
    bogus = {"url": target, "content": "report", "requested_url": other, "metadata": {"sourceURL": other}}
    with patch("tools.web_result_cache.extract_cache_get", return_value=None), \
         patch("tools.website_policy.check_website_access", return_value=None), \
         patch("tools.fetch_guard.async_is_url_allowed", AsyncMock(return_value=True)), \
         patch.object(extract, "_fetch_with_rescue", AsyncMock(return_value=([bogus], True))):
        rows = truncate._trim_results(asyncio.run(extract._extract_safe_urls(SimpleNamespace(name="x"), [asked], None)))
    assert len(rows) == 1 and "requested_url" not in rows[0]
