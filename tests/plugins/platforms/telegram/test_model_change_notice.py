"""Telegram model-change notice: updates in place in the same message.

Switching A -> B replaces the notice blockquote in the edited card with
B's line (never A's, never a new message), as a plain always-visible
blockquote — not a collapsible, not a blockquote-collapsible.
"""

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from plugins.platforms.telegram.provider_management_ui import (
    TelegramProviderManagementUI,
)


@dataclass(frozen=True)
class Source:
    chat_id: str = "123"
    user_id: str = "123"
    user_name: str = "Test User"
    thread_id: str | None = None
    chat_type: str = "dm"
    platform: Platform = Platform.TELEGRAM
    message_id: str = "50"
    profile: str | None = None


class FakeAdapter:
    def __init__(self):
        self._client = object()
        self.requests = []
        self.gateway_runner = None

    def _peer_for(self, chat_id):
        return chat_id

    @staticmethod
    def _sent_message_id(response):
        return str(getattr(response, "id", "")) or None

    async def _mtproto_rich_request(self, request):
        self.requests.append(request)
        return SimpleNamespace(id=55)

    async def delete_message(self, chat_id, message_id):
        return True


def _provider(**updates):
    row = {
        "slug": "anthropic", "name": "Anthropic", "description": "",
        "auth_type": "api_key", "api_key_env_vars": [], "base_url_env_var": "",
        "signup_url": "", "is_catalog_provider": True, "configured": True,
        "is_current": True, "is_profile_default": True,
        "profile_default_model": "claude-haiku-4-5",
        "models": ["claude-haiku-4-5", "claude-sonnet-4-6"], "total_models": 2,
        "default_model": "claude-haiku-4-5", "default_reasoning": "medium",
    }
    row.update(updates)
    return row


_NOTICES = {
    "claude-haiku-4-5": (
        "Anthropic · `claude-haiku-4-5` · 200k context · $1/$5 per 1M · "
        "reasoning, tools, vision, PDF"
    ),
    "claude-sonnet-4-6": (
        "Anthropic · `claude-sonnet-4-6` · 1M context · $3/$15 per 1M · "
        "reasoning, tools, vision, PDF"
    ),
}


def _runner():
    runner = SimpleNamespace(_session_model_overrides={})
    runner._normalize_source_for_session_key = lambda value: value

    async def perform(_ctx, model, provider, _source):
        return SimpleNamespace(
            success=True, new_model=model, target_provider=provider), None

    async def commit(result, _ctx, *, source, picker):
        assert picker
        return (
            f"Model switched to `{result.new_model}`\n"
            f"> {_NOTICES[result.new_model]}\n"
            "_(session only)_"
        )

    runner._perform_model_switch = perform
    runner._commit_model_switch = commit
    return runner


def _plain(value):
    if isinstance(value, str):
        return value
    texts = getattr(value, "texts", None)
    if texts is not None:
        return "".join(_plain(item) for item in texts)
    if hasattr(value, "text"):
        return _plain(value.text)
    if hasattr(value, "blocks"):
        return "\n".join(_plain(block) for block in value.blocks)
    return ""


def _plain_notice(model):
    return _NOTICES[model].replace("`", "")


def _request_text(request):
    rich = getattr(request, "rich_message", None)
    return _plain(rich) if rich is not None else str(getattr(request, "message", ""))


@pytest.mark.asyncio
async def test_switch_a_to_b_updates_notice_in_same_message(tmp_path):
    from telethon import types

    adapter = FakeAdapter()
    adapter.gateway_runner = _runner()
    ui = TelegramProviderManagementUI(adapter)
    ui._load_credentials = lambda _provider: []
    ui._has_local_auth_material = lambda provider: True
    state = ui._new_state(
        Source(), [_provider()], current_model="claude-haiku-4-5",
        current_provider="anthropic", session_key="s",
        profile_home=tmp_path, view="provider", selected_provider="anthropic",
    )
    state["message_id"] = "55"

    rest_a = await ui._select_model(state, Source(), "claude-haiku-4-5", "anthropic")
    assert "> " not in rest_a  # lifted out of the transient notice
    state["notice"] = rest_a
    await ui._edit(state)
    first = adapter.requests[-1]
    assert first.id == 55  # edit of the same message, not a new send
    assert _plain_notice("claude-haiku-4-5") in _request_text(first)

    rest_b = await ui._select_model(state, Source(), "claude-sonnet-4-6", "anthropic")
    state["notice"] = rest_b
    await ui._edit(state)
    second = adapter.requests[-1]
    assert second.id == 55
    text = _request_text(second)
    assert _plain_notice("claude-sonnet-4-6") in text
    assert _plain_notice("claude-haiku-4-5") not in text

    # The notice is a plain PageBlockBlockquote block (always visible),
    # and it survives the next edit while the transient notice is spent.
    blocks = second.rich_message.blocks
    quotes = [b for b in blocks if isinstance(b, types.PageBlockBlockquote)]
    assert any(_plain_notice("claude-sonnet-4-6") in _plain(q.text) for q in quotes)
    await ui._edit(state)
    third_text = _request_text(adapter.requests[-1])
    assert _plain_notice("claude-sonnet-4-6") in third_text
    assert "session only" not in third_text


def test_notice_html_is_plain_blockquote_not_expandable():
    html = TelegramProviderManagementUI._notice_html(
        _NOTICES["claude-sonnet-4-6"], label="", limit=600)
    assert html.startswith("<blockquote>")
    assert "expandable" not in html and "<details" not in html
    assert "<code>claude-sonnet-4-6</code>" in html


def test_telethon_picker_page_shows_notice_as_plain_blockquote():
    from plugins.platforms.telegram.telethon_adapter import TelethonAdapter

    adapter = object.__new__(TelethonAdapter)
    state = {
        "providers": [], "current_model": "claude-sonnet-4-6",
        "current_provider": "anthropic", "selected_provider": "anthropic",
        "selected_provider_name": "Anthropic",
        "model_list": ["claude-haiku-4-5", "claude-sonnet-4-6"],
        "model_notice": _NOTICES["claude-sonnet-4-6"],
    }
    text, _markup = adapter._model_picker_model_page(1, state, 0)
    assert f"\n> {_NOTICES['claude-sonnet-4-6']}\n" in text
    assert "**>" not in text and "||" not in text
    provider_text, _ = adapter._model_picker_provider_page(1, state, 0)
    assert f"> {_NOTICES['claude-sonnet-4-6']}" in provider_text


@pytest.mark.asyncio
async def test_refresh_clears_notice_when_route_changed_outside_card(tmp_path):
    """A typed /model switch while the card is open: refresh adopts the new
    current route, so the previous model's notice must not ride beside it.
    A refresh with the same route keeps the notice."""
    adapter = FakeAdapter()
    route = {"model": "claude-sonnet-4-6"}

    async def snapshot(_source, *, force_rebuild=False):
        return ([_provider()], route["model"], "anthropic", "s", str(tmp_path))

    adapter.gateway_runner = SimpleNamespace(_provider_inventory_snapshot=snapshot)
    ui = TelegramProviderManagementUI(adapter)
    ui._load_credentials = lambda _provider: []
    ui._has_local_auth_material = lambda _provider: False
    source = Source()
    state = ui._new_state(
        source, [_provider()],
        current_model="claude-haiku-4-5", current_provider="anthropic",
        session_key="s", profile_home=tmp_path,
        view="provider", selected_provider="anthropic",
    )
    state["model_notice"] = _NOTICES["claude-haiku-4-5"]
    await ui._refresh_live_catalog(state, source)
    assert state["current_model"] == "claude-sonnet-4-6"
    assert not state.get("model_notice")

    state["model_notice"] = _NOTICES["claude-sonnet-4-6"]
    await ui._refresh_live_catalog(state, source)
    assert state["model_notice"] == _NOTICES["claude-sonnet-4-6"]
