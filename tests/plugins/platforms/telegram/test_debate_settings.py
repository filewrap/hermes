"""Debate (Beta) settings screen: plain lines, Modify For/Against picker."""
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from gateway.debate import debate_settings, set_debate_route
from plugins.platforms.telegram.personal_settings_ui import TelegramPersonalSettingsUI


@dataclass(frozen=True)
class Source:
    chat_id: str = "123"
    user_id: str = "123"
    user_name: str = "Owner"
    thread_id: str | None = None
    chat_type: str = "dm"
    profile: str | None = None


class FakeAdapter:
    def __init__(self):
        self._client = object()
        self.edits = []

    def _peer_for(self, chat_id):
        return chat_id

    async def _mtproto_rich_request(self, request):
        self.edits.append(request)
        return SimpleNamespace(id=99)

    @staticmethod
    def _sent_message_id(response):
        return str(response.id)


_PROVIDERS = [
    {"slug": "prov-a", "name": "Provider A", "models": ["model-for", "model-x"]},
    {"slug": "prov-b", "name": "Provider B", "models": ["model-against"]},
    {"slug": "prov-c", "name": "Provider C", "models": []},
]


def _ui(tmp_path):
    (tmp_path / "config.yaml").write_text("debate: {}\n")
    adapter = FakeAdapter()
    adapter.gateway_runner = SimpleNamespace(
        _resolve_profile_home_for_source=lambda _source: tmp_path)
    ui = TelegramPersonalSettingsUI(adapter)
    state = ui._new_state(Source(), tmp_path, message_id=55)
    state["is_owner"] = True
    state["user_name"] = "Owner"
    state["debate_providers"] = [dict(item) for item in _PROVIDERS]
    captured = {}

    async def fake_edit(state, text, markup, **kwargs):
        captured["text"] = text
        captured["markup"] = markup

    ui._edit = fake_edit
    return ui, state, captured


def _button_labels(markup):
    return [getattr(getattr(w, "button", w), "text", "")
            for row in markup.rows for w in row.buttons]


@pytest.mark.asyncio
async def test_debate_screen_plain_lines_and_buttons(tmp_path):
    ui, state, captured = _ui(tmp_path)
    await ui._show_debate(state)
    assert "Two-Brain Debate" in captured["text"]
    assert "Not set" in captured["text"]
    assert "current settings" not in captured["text"].lower()
    assert "The <b>For</b> side has no model yet" in captured["text"]
    assert "verdict is written by your main model" in captured["text"]
    assert _button_labels(captured["markup"]) == [
        "Modify For", "Modify Against", "‹ Back", "Close"]

    set_debate_route(tmp_path, "for", "prov-a", "model-for")
    set_debate_route(tmp_path, "against", "prov-b", "model-against")
    await ui._show_debate(state)
    assert "Ready" in captured["text"]
    assert "argued by <b>model-for</b> on <b>prov-a</b>" in captured["text"]


@pytest.mark.asyncio
async def test_modify_for_provider_first_then_model(tmp_path):
    ui, state, captured = _ui(tmp_path)
    await ui._modify_debate_side(state, Source(), "for")
    assert "choose a provider" in captured["text"]
    labels = _button_labels(captured["markup"])
    assert labels[:3] == ["Provider A", "Provider B", "Provider C"]
    assert labels[-2:] == ["‹ Back", "Close"]

    await ui._debate_provider_models(state, Source(), "against", 1)
    assert "choose a model" in captured["text"]
    assert "model-against" in _button_labels(captured["markup"])

    await ui._save_debate_model(state, Source(), "against", 1, 0)
    settings = debate_settings(tmp_path)
    assert settings.against_route.provider == "prov-b"
    assert settings.against_route.model == "model-against"
    assert "now argued by model-against on prov-b" in captured["text"]


@pytest.mark.asyncio
async def test_typed_model_fallback_flow(tmp_path):
    ui, state, _captured = _ui(tmp_path)
    await ui._type_debate_model(state, Source(), "for", 2)  # no catalog models
    assert state["pending_mode"] == "debate-model"
    event = SimpleNamespace(message=None)
    assert await ui.handle_message(event, Source(), "custom-model-1") is True
    settings = debate_settings(tmp_path)
    assert settings.for_route.provider == "prov-c"
    assert settings.for_route.model == "custom-model-1"


@pytest.mark.asyncio
async def test_debate_home_row_beta(tmp_path):
    ui, state, _captured = _ui(tmp_path)
    text, _markup = ui._home_view(state)
    assert "Debate" in text and "beta" in text
    assert "Models not set" in text
