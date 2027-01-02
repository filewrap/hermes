"""Telegram /settings Compression engine row and picker.

The row shows the profile's ``context.engine``; the picker lists the
built-in ``compressor`` plus every discovered engine (the bundled
``billion-context`` included), selected first and marked, and a tap
persists the choice through the atomic config writer. The switch is
profile-wide, so only the owner can open or use the picker.
"""
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from plugins.platforms.telegram.personal_settings_ui import TelegramPersonalSettingsUI


@dataclass(frozen=True)
class Source:
    chat_id: str = "123"
    user_id: str = "123"
    user_name: str = "Test User"
    thread_id: str | None = None
    chat_type: str = "dm"
    profile: str | None = None


class CallbackEvent:
    def __init__(self, message_id):
        self.message_id = message_id
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text or "")


class FakeAdapter:
    def __init__(self):
        self._client = object()
        self.edits = []

    def _peer_for(self, chat_id):
        return chat_id

    async def _mtproto_rich_request(self, request):
        self.edits.append(request)
        return SimpleNamespace(id=100)

    @staticmethod
    def _sent_message_id(response):
        return str(response.id)


def _ui(tmp_path):
    adapter = FakeAdapter()
    adapter.gateway_runner = SimpleNamespace(
        _resolve_profile_home_for_source=lambda _source: tmp_path,
    )
    ui = TelegramPersonalSettingsUI(adapter)
    source = Source()
    state = ui._new_state(source, tmp_path, message_id=55)
    state["user_name"] = source.user_name
    return adapter, ui, source, state


def _buttons(request):
    return [
        (getattr(wrapped, "button", wrapped).text,
         getattr(wrapped, "button", wrapped).type.data.decode())
        for row in request.reply_markup.rows for wrapped in row.buttons
    ]


def _engine_index(state, name):
    return state["compression_engine_names"].index(name)


def test_home_row_shows_current_engine_with_new_badge_and_open_pill(tmp_path):
    _adapter, ui, _source, state = _ui(tmp_path)
    text, _markup = ui._home_view(state)
    assert ('<td><b>Compression engine</b> <tg-button type="callback_data" style="primary" '
            'data="badge:new">new</tg-button></td><td>compressor</td>') in text
    assert f'data="ps:{state["id"]}:compression-engine"' in text
    assert ">Open</tg-button>" in text


@pytest.mark.asyncio
async def test_engine_page_lists_both_engines_selected_first_and_marked(tmp_path):
    adapter, ui, source, state = _ui(tmp_path)
    assert await ui.handle_callback(
        CallbackEvent(55), source, f"ps:{state['id']}:compression-engine")
    text = adapter.edits[-1].message
    assert text.startswith("<h1>Compression engine</h1>")
    assert "<td><b>compressor</b></td><td>Selected</td>" in text
    assert "<td><b>billion-context</b></td><td>Not selected</td>" in text
    assert text.index("<b>compressor</b>") < text.index("<b>billion-context</b>")
    assert ">compressor ✓</tg-button>" in text
    assert ">billion-context</tg-button>" in text
    assert "<p><i>Page 1 of 1 • total 2</i></p>" in text
    buttons = _buttons(adapter.edits[-1])
    assert buttons[0][0] == "compressor ✓"
    assert buttons[0][1].endswith(":compression-engine-set:0")
    assert ("billion-context", buttons[1][1]) == buttons[1]
    assert buttons[1][1].endswith(":compression-engine-set:1")
    assert buttons[-2][0] == "‹ Personal settings"
    assert buttons[-1][0] == "Close"


@pytest.mark.asyncio
async def test_tap_switches_engine_and_switch_back(tmp_path):
    from hermes_cli.config import read_user_config_raw

    adapter, ui, source, state = _ui(tmp_path)
    assert await ui.handle_callback(
        CallbackEvent(55), source, f"ps:{state['id']}:compression-engine")

    index = _engine_index(state, "billion-context")
    assert await ui.handle_callback(
        CallbackEvent(55), source, f"ps:{state['id']}:compression-engine-set:{index}")
    assert read_user_config_raw(tmp_path / "config.yaml")["context"]["engine"] == "billion-context"
    text = adapter.edits[-1].message
    assert "Compression engine set to billion-context. It takes effect on the next message." in text
    # The newly selected engine now leads the list, marked.
    assert text.index("<b>billion-context</b>") < text.index("<b>compressor</b>")
    assert "<td><b>billion-context</b></td><td>Selected</td>" in text
    assert _buttons(adapter.edits[-1])[0][0] == "billion-context ✓"

    index = _engine_index(state, "compressor")
    assert await ui.handle_callback(
        CallbackEvent(55), source, f"ps:{state['id']}:compression-engine-set:{index}")
    assert read_user_config_raw(tmp_path / "config.yaml")["context"]["engine"] == "compressor"
    text = adapter.edits[-1].message
    assert text.index("<b>compressor</b>") < text.index("<b>billion-context</b>")
    assert "<td><b>compressor</b></td><td>Selected</td>" in text

    # The home row reads the same value back.
    home_text, _markup = ui._home_view(state)
    assert "<td>compressor</td>" in home_text


@pytest.mark.asyncio
async def test_unknown_engine_in_config_does_not_crash_page(tmp_path):
    from hermes_cli.config import read_user_config_raw

    (tmp_path / "config.yaml").write_text(
        "context:\n  engine: no-such-engine\n", encoding="utf-8")
    adapter, ui, source, state = _ui(tmp_path)
    home_text, _markup = ui._home_view(state)
    assert "<td>no-such-engine</td>" in home_text

    assert await ui.handle_callback(
        CallbackEvent(55), source, f"ps:{state['id']}:compression-engine")
    text = adapter.edits[-1].message
    assert "<td><b>no-such-engine (not found)</b></td><td>Selected</td>" in text
    assert "<td><b>compressor</b></td><td>Not selected</td>" in text
    assert "<td><b>billion-context</b></td><td>Not selected</td>" in text
    assert _buttons(adapter.edits[-1])[0][0] == "no-such-engine (not found) ✓"

    # Switching away from the unknown value works and replaces it.
    index = _engine_index(state, "compressor")
    assert await ui.handle_callback(
        CallbackEvent(55), source, f"ps:{state['id']}:compression-engine-set:{index}")
    assert read_user_config_raw(tmp_path / "config.yaml")["context"]["engine"] == "compressor"


@pytest.mark.asyncio
async def test_non_owner_cannot_open_or_switch_engine(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("OWNER_TELEGRAM_ID=222\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = FakeAdapter()
    adapter.gateway_runner = SimpleNamespace(
        _resolve_profile_home_for_source=lambda _source: tmp_path,
    )
    ui = TelegramPersonalSettingsUI(adapter)
    source = Source(user_id="999")
    state = ui._new_state(source, tmp_path, message_id=55)
    state["user_name"] = source.user_name
    assert state["is_owner"] is False

    text, _markup = ui._home_view(state)
    assert "<b>Compression engine</b>" in text
    assert "compression-engine\"" not in text.replace("badge:new", "")

    assert await ui.handle_callback(
        CallbackEvent(55), source, f"ps:{state['id']}:compression-engine")
    assert "Only the profile owner can change compression engine." in adapter.edits[-1].message
    assert await ui.handle_callback(
        CallbackEvent(55), source, f"ps:{state['id']}:compression-engine-set:0")
    assert not (tmp_path / "config.yaml").exists()


def test_engine_switch_busts_the_cached_agent():
    """``context.engine`` is baked into the agent at construction, so it
    rides the cache-busting signature: a switch rebuilds the cached
    agent on the next message instead of waiting for a restart."""
    from gateway.run import GatewayRunner

    base = GatewayRunner._extract_cache_busting_config({})
    switched = GatewayRunner._extract_cache_busting_config(
        {"context": {"engine": "billion-context"}})
    assert base["context.engine"] == "compressor"
    assert switched["context.engine"] == "billion-context"
    assert base != switched
