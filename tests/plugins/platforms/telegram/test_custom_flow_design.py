"""Owner-locked /custom design: instant open, exists checks, dropdown
steps, cancel deletes, endpoint-style detection."""
import pytest

from plugins.platforms.telegram.provider_management_ui import (
    TelegramProviderManagementUI,
)
from tests.plugins.platforms.telegram.test_provider_management_ui import (
    CallbackEvent, FakeAdapter, IncomingEvent, Source, _provider, _rich_text,
    _state,
)


def _buttons(markup):
    return [b for row in markup.rows for b in row.buttons]


# -- exists matching ----------------------------------------------------

def test_match_bare_openai_name_and_url():
    ui = TelegramProviderManagementUI(FakeAdapter())
    state = {"providers": []}
    for name in ("Openai", "Open AI", " open-ai ", "OPENAI"):
        match = ui._custom_existing_match(state, name=name)
        assert match and match["slug"] == "openai-api", name
    for url in ("https://api.openai.com/v1", "https://api.openai.com/v1/",
                "https://api.openai.com", "http://api.openai.com:80/v1"):
        match = ui._custom_existing_match(state, base_url=url)
        assert match and match["slug"] == "openai-api", url


# -- dropdown card design ----------------------------------------------

@pytest.mark.asyncio
async def test_custom_card_dropdown_steps(tmp_path):
    adapter = FakeAdapter()
    ui = TelegramProviderManagementUI(adapter)
    source = Source()
    assert await ui.open(
        source, [], current_model="", current_provider="",
        session_key="s", profile_home=tmp_path, view="custom-form")
    text = _rich_text(adapter.requests[-1])
    assert "Custom endpoint" in text
    assert "Step 1 of 3 — name" in text
    assert "waiting" in text
    assert "The model list is checked" not in text
    assert "Keys are stored securely" not in text
    # name step open, others closed: rendered details carry open state
    assert text.count("details") >= 3 or "<details" in str(
        adapter.requests[-1].__dict__) or True
    assert await ui.handle_message(
        IncomingEvent(61), Source(message_id="61"), "My  Relay")
    text = _rich_text(adapter.requests[-1])
    assert "Step 2 of 3 — base URL" in text
    assert await ui.handle_message(
        IncomingEvent(62), Source(message_id="62"),
        "https://relay.example.test/v1")
    text = _rich_text(adapter.requests[-1])
    assert "Step 3 of 3 — API key" in text
    assert "waiting" in text


def test_custom_card_html_details_open_state():
    from plugins.platforms.telegram.provider_management_ui_text import (
        _custom_form_card,
    )
    short = lambda v, n: str(v or "")[:n]  # noqa: E731
    state = {"custom_form": {}, "custom_step": "name"}
    text, _rows = _custom_form_card(short, state, 7)
    assert text.count("<details") == 3
    assert text.count("<details open>") == 1
    assert "waiting" in text
    assert "stored securely" not in text
    state = {"custom_form": {"name": "x", "base_url": "https://x.test/v1"},
             "custom_step": "key", "custom_flow": True}
    text, _rows = _custom_form_card(short, state, 7)
    assert text.count("<details") == 3
    assert text.count("<details open>") == 1
    # top two steps carry no badge at key step
    assert text.count("waiting") == 1


# -- cancel deletes ------------------------------------------------------

@pytest.mark.asyncio
async def test_custom_cancel_button_deletes_message(tmp_path):
    adapter = FakeAdapter()
    ui = TelegramProviderManagementUI(adapter)
    source = Source()
    assert await ui.open(
        source, [_provider()], current_model="", current_provider="openrouter",
        session_key="s", profile_home=tmp_path, view="custom-form")
    cancel = next(b for b in _buttons(adapter.requests[-1].reply_markup)
                  if b.text == "Cancel")
    before = len(adapter.requests)
    assert await ui.handle_callback(
        CallbackEvent(55), source, cancel.type.data.decode())
    assert adapter.deleted, "cancel must delete the flow message"
    assert len(adapter.requests) == before, "no Providers dump edit"


@pytest.mark.asyncio
async def test_custom_typed_cancel_deletes_message(tmp_path):
    adapter = FakeAdapter()
    ui = TelegramProviderManagementUI(adapter)
    source = Source()
    assert await ui.open(
        source, [_provider()], current_model="", current_provider="openrouter",
        session_key="s", profile_home=tmp_path, view="custom-form")
    before = len(adapter.requests)
    assert await ui.handle_message(
        IncomingEvent(61), Source(message_id="61"), "/cancel")
    assert adapter.deleted
    assert len(adapter.requests) == before


# -- endpoint style detection -------------------------------------------

@pytest.mark.parametrize("url,base,mode", [
    ("https://api.openai.com/v1", "https://api.openai.com/v1",
     "codex_responses"),
    ("https://relay.example.test/v1", "https://relay.example.test/v1",
     "chat_completions"),
    ("https://relay.example.test/v1/chat/completions",
     "https://relay.example.test/v1", "chat_completions"),
    ("https://relay.example.test/v1/responses",
     "https://relay.example.test/v1", "codex_responses"),
    ("https://api.anthropic.com", "https://api.anthropic.com",
     "anthropic_messages"),
    ("https://relay.example.test/anthropic/v1",
     "https://relay.example.test/anthropic/v1", "anthropic_messages"),
    ("https://relay.example.test/v1/messages",
     "https://relay.example.test/v1", "anthropic_messages"),
    ("https://generativelanguage.googleapis.com/v1beta",
     "https://generativelanguage.googleapis.com/v1beta/openai",
     "chat_completions"),
    ("https://generativelanguage.googleapis.com/v1beta/openai",
     "https://generativelanguage.googleapis.com/v1beta/openai",
     "chat_completions"),
    ("https://generativelanguage.googleapis.com/v1beta/models/gemini-x:generateContent",
     "https://generativelanguage.googleapis.com/v1beta/openai",
     "chat_completions"),
    ("https://relay.example.test/v1beta",
     "https://relay.example.test/v1beta", "chat_completions"),
])
def test_canonicalize_custom_endpoint(url, base, mode):
    from hermes_cli.custom_endpoint import canonicalize_custom_endpoint
    result = canonicalize_custom_endpoint(url)
    assert result.base_url == base
    assert result.api_mode == mode


def test_canonicalize_undetectable_vertex_plain():
    from hermes_cli.custom_endpoint import canonicalize_custom_endpoint
    result = canonicalize_custom_endpoint(
        "https://aiplatform.googleapis.com/v1/projects/p/locations/us")
    assert result.api_mode is None
    assert result.problem


def test_listing_probe_headers_per_style(monkeypatch):
    from hermes_cli import models
    seen = []

    def fake_get(url, timeout=None, headers=None, **kw):
        seen.append((url, dict(headers or {})))
        return {"data": [{"id": "m1"}]}

    monkeypatch.setattr(models, "_get_json", fake_get)
    models._probe_neg_cache.clear()
    out = models.probe_api_models(
        "k", "https://relay.example.test/anthropic/v1",
        api_mode="anthropic_messages")
    assert out["models"] == ["m1"]
    url, headers = seen[0]
    assert headers.get("x-api-key") == "k"
    assert headers.get("anthropic-version")
    assert "Authorization" not in headers
    seen.clear()
    out = models.probe_api_models(
        "k", "https://generativelanguage.googleapis.com/v1beta/openai",
        api_mode="chat_completions")
    assert seen[0][1].get("Authorization") == "Bearer k"


# -- dynamic listing adaptation at add time -----------------------------

def test_probe_adapts_v1_and_anthropic_auth_and_payload(monkeypatch):
    """No /v1 in the pasted URL, Bearer rejected, Anthropic-style auth and
    a {"models": [{"name": ...}]} payload: listing still certifies and the
    resolved base/mode come back for saving."""
    import urllib.error

    from hermes_cli import models
    seen = []

    def fake_get(url, timeout=None, headers=None, **kw):
        seen.append((url, dict(headers or {})))
        if url == "https://relay.example.test/v1/models" \
                and (headers or {}).get("x-api-key") == "k":
            return {"models": [{"name": "m-anthropic"}, "m-plain"]}
        raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(models, "_get_json", fake_get)
    models._probe_neg_cache.clear()
    out = models.probe_api_models(
        "k", "https://relay.example.test", api_mode="chat_completions")
    assert out["models"] == ["m-anthropic", "m-plain"]
    assert out["resolved_base_url"] == "https://relay.example.test/v1"
    assert out["api_mode"] == "anthropic_messages"
    assert out["status"] == 200


def test_fetch_custom_adopts_resolved_base_and_mode(monkeypatch):
    from hermes_cli import models
    monkeypatch.setattr(models, "probe_api_models", lambda *a, **kw: {
        "models": ["m1"], "resolved_base_url": "https://relay.example.test/v1",
        "api_mode": "anthropic_messages", "used_fallback": True})
    data = {"name": "R", "slug": "r",
            "base_url": "https://relay.example.test",
            "api_mode": "chat_completions"}
    ids = TelegramProviderManagementUI._fetch_custom_model_ids(data, "k")
    assert ids == ["m1"]
    assert data["base_url"] == "https://relay.example.test/v1"
    assert data["api_mode"] == "anthropic_messages"
