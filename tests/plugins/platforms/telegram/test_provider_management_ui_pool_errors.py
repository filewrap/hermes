"""Pool key-error ladder, manual key switch, hybrid rows, one-button
filters, and the custom-add existing-provider flow in the Telegram
provider-management UI."""

import time
from types import SimpleNamespace

import pytest

from plugins.platforms.telegram.callback_answer import answer_badge_callback
from plugins.platforms.telegram.provider_management_ui import TelegramProviderManagementUI
from plugins.platforms.telegram.provider_management_ui_text import credential_error_label
from tests.plugins.platforms.telegram.test_provider_management_ui import (
    CallbackEvent, FakeAdapter, IncomingEvent, Source, _provider, _rich_text, _state,
)


def _entry(**updates):
    row = {
        "id": "entry-1", "auth_type": "api_key", "source": "manual", "priority": 0,
        "last_status": "ok", "last_status_at": None, "last_error_code": None,
        "last_error_reason": None, "last_error_message": None,
        "last_error_reset_at": None, "failure_reason": None,
        "refresh_token": None, "runtime_api_key": "sk-live-key-x9f2",
        "access_token": None,
    }
    row.update(updates)
    return SimpleNamespace(**row)


class _FakePool:
    def __init__(self, entries):
        self._entries = list(entries)

    def entries(self):
        return list(self._entries)

    def peek(self):
        return self._entries[0] if self._entries else None


def _patch_pool(monkeypatch, entries):
    monkeypatch.setattr(
        "agent.credential_pool.load_pool", lambda slug: _FakePool(entries))


def _rows(markup):
    return [[button.text for button in row.buttons] for row in markup.rows]


def _buttons(markup):
    return [button for row in markup.rows for button in row.buttons]


def _plain(value):
    if isinstance(value, str):
        return value
    for name in ("texts", "items", "blocks"):
        children = getattr(value, name, None)
        if children is not None:
            separator = "" if name == "texts" else "\n"
            return separator.join(_plain(child) for child in children)
    if hasattr(value, "text"):
        return _plain(value.text)
    return ""


# ── Error ladder classification ───────────────────────────────────────


@pytest.mark.parametrize("updates,expected", [
    ({"last_status": "exhausted", "last_error_code": 401}, "401"),
    ({"last_status": "exhausted", "last_error_code": 403}, "403"),
    ({"last_status": "exhausted", "last_error_code": 401,
      "last_error_reason": "token_expired"}, "key expired"),
    ({"last_status": "dead", "last_error_code": 401,
      "last_error_reason": "invalid_grant"}, "key dead"),
    ({"last_status": "dead", "last_error_reason": "token_expired"}, "key expired"),
    ({"last_status": "exhausted", "last_error_code": 403,
      "last_error_message": "Cloudflare bot check: verify you are human"}, "bot check"),
    ({"last_status": "exhausted", "last_error_code": 429}, None),
    ({"last_status": "ok", "last_error_code": 401}, None),
])
def test_credential_error_label(updates, expected):
    assert credential_error_label(_entry(**updates)) == expected


def test_provider_list_dead_key_is_red_and_outranks_limited(monkeypatch):
    now = time.time()
    _patch_pool(monkeypatch, [
        _entry(id="dead-1", last_status="dead", last_error_reason="invalid_grant"),
        _entry(id="lim-1", last_status="exhausted", last_error_code=429,
               last_status_at=now - 60, last_error_reset_at=now + 3600),
    ])
    ui = TelegramProviderManagementUI(FakeAdapter())
    ui._load_credentials = lambda _provider: []
    ui._has_local_auth_material = lambda provider: True
    state = ui._new_state(
        Source(), [_provider(ready=True)], current_model="vendor/model-a",
        current_provider="openrouter", session_key="s", profile_home=None,
        view="providers",
    )
    _text, markup = ui._render(state)
    row = next(b for b in _buttons(markup)
               if b.type.data.decode().endswith(":provider:0"))
    assert "key dead" in row.text
    assert "limited" not in row.text
    assert row.style.bg_danger is True


def test_provider_list_limited_only_is_untouched(monkeypatch):
    now = time.time()
    _patch_pool(monkeypatch, [
        _entry(last_status="exhausted", last_error_code=429,
               last_status_at=now - 60, last_error_reset_at=now + 3600),
    ])
    ui = TelegramProviderManagementUI(FakeAdapter())
    ui._load_credentials = lambda _provider: []
    ui._has_local_auth_material = lambda provider: True
    state = ui._new_state(
        Source(), [_provider(ready=True)], current_model="vendor/model-a",
        current_provider="openrouter", session_key="s", profile_home=None,
        view="providers",
    )
    _text, markup = ui._render(state)
    row = next(b for b in _buttons(markup)
               if b.type.data.decode().endswith(":provider:0"))
    assert row.text == "Current · OpenRouter · Added · ⚠ limited · 1h"
    assert row.style.bg_success is True


def test_provider_detail_heading_shows_all_badges(monkeypatch):
    from telethon import types

    now = time.time()
    _patch_pool(monkeypatch, [
        _entry(id="dead-1", last_status="dead", last_error_reason="invalid_grant"),
        _entry(id="forbid-1", last_status="exhausted", last_error_code=403,
               last_status_at=now - 60, last_error_reset_at=now + 3600),
        _entry(id="lim-1", last_status="exhausted", last_error_code=429,
               last_status_at=now - 60, last_error_reset_at=now + 3600),
    ])
    ui = TelegramProviderManagementUI(FakeAdapter())
    state = ui._new_state(
        Source(), [_provider(ready=True)], current_model="vendor/model-a",
        current_provider="openrouter", session_key="s", profile_home=None,
        view="provider", selected_provider="openrouter",
    )
    text, _markup = ui._render(state)
    heading = next(b for b in text.blocks if isinstance(b, types.PageBlockHeading1))
    heading_text = _plain(heading.text)
    assert "key dead" in heading_text
    assert "403" in heading_text
    assert "limited" in heading_text
    assert "Added" not in heading_text  # heading follows key state


def test_credentials_view_names_failed_key_and_why(monkeypatch):
    entries = [
        _entry(id="ok-1", runtime_api_key="sk-good-key-1111"),
        _entry(id="bad-1", priority=1, runtime_api_key="sk-bad-key-2222",
               last_status="exhausted", last_error_code=401),
    ]
    _patch_pool(monkeypatch, entries)
    ui = TelegramProviderManagementUI(FakeAdapter())
    provider = _provider(ready=True)
    credentials = ui._load_credentials(provider)
    assert credentials[1]["error_label"] == "401"
    state = ui._new_state(
        Source(), [provider], current_model="vendor/model-a",
        current_provider="openrouter", session_key="s", profile_home=None,
        view="credentials", selected_provider="openrouter",
    )
    state["providers"][0]["credentials"] = credentials
    text, _markup = ui._render(state)
    rendered = _plain(text)
    assert "sk-…222" in rendered
    assert "failed: 401" in rendered


@pytest.mark.asyncio
async def test_key_error_badge_toast_explains_plainly(monkeypatch):
    _patch_pool(monkeypatch, [
        _entry(last_status="dead", last_error_reason="invalid_grant"),
    ])
    event = CallbackEvent(55)
    assert await answer_badge_callback(
        event, "badge:key-error:key-dead:openrouter") is True
    answer = event.answers[-1][0]
    assert "dead" in answer
    assert "sk-…9f2" in answer


# ── Manual key switch ─────────────────────────────────────────────────


def _credentials_state(ui, credentials):
    state = ui._new_state(
        Source(), [_provider(ready=True)], current_model="vendor/model-a",
        current_provider="openrouter", session_key="s", profile_home=None,
        view="credentials", selected_provider="openrouter",
    )
    state["message_id"] = "55"
    state["providers"][0]["credentials"] = credentials
    ui._load_credentials = lambda _provider: credentials
    ui._has_local_auth_material = lambda _provider: True
    return state


def _cred(cid, hint, *, active=False, priority=0):
    return {"id": cid, "label": "Credential", "auth_type": "api_key",
            "source": "manual", "active": active, "priority": priority,
            "status": "ok", "refreshable": False, "hint": hint}


@pytest.mark.asyncio
async def test_switch_key_rotates_primary_to_next_key(monkeypatch):
    from hermes_cli import auth_commands

    calls = []
    monkeypatch.setattr(
        auth_commands, "set_credential_priority_for_ui",
        lambda provider, target, priority: calls.append((provider, target, priority)),
    )
    adapter = FakeAdapter()
    ui = TelegramProviderManagementUI(adapter)
    credentials = [_cred("a", "sk-…111", active=True),
                   _cred("b", "sk-…222", priority=1)]
    state = _credentials_state(ui, credentials)
    _text, markup = ui._render(state)
    assert ["Switch key"] in _rows(markup)
    assert await ui.handle_callback(
        CallbackEvent(55), Source(), f"pv:{state['id']}:switch-key")
    assert calls == [("openrouter", "b", 0)]
    assert "sk-…222" in _rich_text(adapter.requests[-1])
    assert "Primary key switched" in _rich_text(adapter.requests[-1])


def test_switch_key_hidden_with_one_key():
    ui = TelegramProviderManagementUI(FakeAdapter())
    state = _credentials_state(ui, [_cred("a", "sk-…111", active=True)])
    _text, markup = ui._render(state)
    assert "Switch key" not in [b.text for b in _buttons(markup)]


# ── Hybrid rows ───────────────────────────────────────────────────────


def test_long_model_label_gets_full_width_row_untruncated():
    ui = TelegramProviderManagementUI(FakeAdapter())
    long_model = "vendor/very-long-model-name-for-testing-12345"
    models = [long_model, "vendor/short-a", "vendor/short-b"]
    state = ui._new_state(
        Source(), [_provider(models=models, total_models=3)],
        current_model="vendor/short-a", current_provider="openrouter",
        session_key="s", profile_home=None, view="models",
        selected_provider="openrouter",
    )
    text, markup = ui._render(state)
    rows = _rows(markup)
    assert ["very-long-model-name-for-testing-12345"] in rows
    assert any("short-a" in label for row in rows for label in row)
    assert "*Page 1 of 1" in text


def test_provider_search_row_packs_context_buttons(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "_recent_providers:\n  - openrouter\n")
    ui = TelegramProviderManagementUI(FakeAdapter())
    state = ui._new_state(
        Source(), [_provider()], current_model="vendor/model-a",
        current_provider="openrouter", session_key="s", profile_home=tmp_path,
        view="providers",
    )
    state["search_query"] = "open"
    _text, markup = ui._render(state)
    rows = _rows(markup)
    assert ["Recent", "Search providers"] in rows
    assert ["Clear search"] in rows
    assert not any(label.startswith("Stealth ·") for row in rows for label in row)


# ── One-button filters ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_model_filter_one_button_applies_then_clears_and_closes(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "platforms:\n  telegram:\n    model_picker_filters: true\n")
    adapter = FakeAdapter()
    ui = TelegramProviderManagementUI(adapter)
    models = ["vendor/model-a:free", "vendor/model-b"]
    state = ui._new_state(
        Source(), [_provider(models=models, total_models=2)],
        current_model=models[1], current_provider="openrouter",
        session_key="s", profile_home=tmp_path, view="models",
        selected_provider="openrouter",
    )
    state["message_id"] = "55"
    source = Source()
    assert await ui.handle_callback(
        CallbackEvent(55), source, f"pv:{state['id']}:model-filter")
    assert await ui.handle_callback(
        CallbackEvent(55), source, f"pv:{state['id']}:model-filter-value:free")
    assert "Filter applied: Free" in _rich_text(adapter.requests[-1])
    _text, markup = ui._render(state)
    assert "Clear filter" not in [b.text for b in _buttons(markup)]
    # Pressing the same Filter button again clears and closes the panel.
    assert await ui.handle_callback(
        CallbackEvent(55), source, f"pv:{state['id']}:model-filter")
    assert "Filter cleared" in _rich_text(adapter.requests[-1])
    _text, markup = ui._render(state)
    labels = [b.text for b in _buttons(markup)]
    assert "Free" not in labels
    assert any("model-b" in label for label in labels)


@pytest.mark.asyncio
async def test_provider_filter_pressing_active_returns_to_all(tmp_path):
    adapter = FakeAdapter()
    ui = TelegramProviderManagementUI(adapter)
    source = Source()
    assert await ui.open(
        source, [_provider()], current_model="vendor/model-a",
        current_provider="openrouter", session_key="s", profile_home=tmp_path)
    state = _state(ui)
    assert await ui.handle_callback(
        CallbackEvent(55), source, f"pv:{state['id']}:filter:api_key")
    state = _state(ui)
    assert state["filter"] == "api_key"
    assert await ui.handle_callback(
        CallbackEvent(55), source, f"pv:{state['id']}:filter:api_key")
    state = _state(ui)
    assert state["filter"] == "all"
    assert "Filter cleared" in _rich_text(adapter.requests[-1])


# ── Custom add flow ───────────────────────────────────────────────────


async def _open_custom_create(ui, adapter, tmp_path, providers):
    source = Source()
    assert await ui.open(
        source, providers, current_model="", current_provider="openrouter",
        session_key="s", profile_home=tmp_path)
    state = _state(ui)
    assert await ui.handle_callback(
        CallbackEvent(55), source, f"pv:{state['id']}:custom-create")
    return source, _state(ui)


@pytest.mark.asyncio
async def test_custom_name_match_offers_proceed_with_key(tmp_path, monkeypatch):
    from hermes_cli import auth_commands

    added = []
    monkeypatch.setattr(
        auth_commands, "add_api_key_credential_for_ui",
        lambda provider, secret, added_by=None: added.append((provider, secret)),
    )
    adapter = FakeAdapter()
    ui = TelegramProviderManagementUI(adapter)
    custom = _provider(slug="custom", name="Custom", auth_type="virtual",
                       api_key_env_vars=[], is_current=False)
    source, state = await _open_custom_create(
        ui, adapter, tmp_path, [_provider(), custom])
    assert "Step 1 of 3 — name" in _rich_text(adapter.requests[-1])
    assert await ui.handle_message(IncomingEvent(61), Source(message_id="61"), "OpenRouter")
    rendered = _rich_text(adapter.requests[-1])
    assert "Step 2 of 3 — base URL" in rendered
    assert "OpenRouter already exists" in rendered
    markup = adapter.requests[-1].reply_markup
    proceed = next(b for b in _buttons(markup) if b.text == "Proceed with key")
    assert await ui.handle_callback(
        CallbackEvent(55), source, proceed.type.data.decode())
    assert "Send the API key" in _rich_text(adapter.requests[-1])
    assert await ui.handle_message(
        IncomingEvent(62), Source(message_id="62"), "sk-new-key-7777")
    assert added == [("openrouter", "sk-new-key-7777")]
    assert _state(ui)["selected_provider"] == "openrouter"


@pytest.mark.asyncio
async def test_custom_name_match_ignored_by_sending_url(tmp_path):
    adapter = FakeAdapter()
    ui = TelegramProviderManagementUI(adapter)
    custom = _provider(slug="custom", name="Custom", auth_type="virtual",
                       api_key_env_vars=[], is_current=False)
    _source, _state0 = await _open_custom_create(
        ui, adapter, tmp_path, [_provider(), custom])
    assert await ui.handle_message(IncomingEvent(61), Source(message_id="61"), "OpenRouter")
    assert "already exists" in _rich_text(adapter.requests[-1])
    assert await ui.handle_message(
        IncomingEvent(62), Source(message_id="62"), "https://example.test/v1")
    rendered = _rich_text(adapter.requests[-1])
    assert "Step 3 of 3 — API key" in rendered
    assert "already exists" not in rendered
    assert "Proceed with key" not in [
        b.text for b in _buttons(adapter.requests[-1].reply_markup)]


@pytest.mark.asyncio
async def test_custom_url_match_offers_proceed_and_key_ignores(tmp_path, monkeypatch):
    import providers

    monkeypatch.setattr(providers, "list_providers", lambda: [
        SimpleNamespace(name="acme", display_name="Acme", aliases=(),
                        base_url="https://api.acme.test/v1"),
    ])
    adapter = FakeAdapter()
    ui = TelegramProviderManagementUI(adapter)
    custom = _provider(slug="custom", name="Custom", auth_type="virtual",
                       api_key_env_vars=[], is_current=False)
    _source, _state0 = await _open_custom_create(ui, adapter, tmp_path, [custom])
    assert await ui.handle_message(IncomingEvent(61), Source(message_id="61"), "my thing")
    assert await ui.handle_message(
        IncomingEvent(62), Source(message_id="62"), "https://api.acme.test/v1/")
    rendered = _rich_text(adapter.requests[-1])
    assert "Acme already exists" in rendered
    assert "Proceed with key" in [
        b.text for b in _buttons(adapter.requests[-1].reply_markup)]
    saved = []

    async def fake_save(state, *, api_key="", on_key_saved=None):
        saved.append(api_key)
        state.update(view="models", notice="saved")

    monkeypatch.setattr(ui, "_save_custom", fake_save)
    assert await ui.handle_message(
        IncomingEvent(63), Source(message_id="63"), "sk-custom-key-8888")
    assert saved == ["sk-custom-key-8888"]


def test_custom_match_checks_global_definitions(monkeypatch):
    from hermes_cli import config as config_module

    monkeypatch.setattr(config_module, "get_compatible_custom_providers", lambda: [
        {"name": "My Relay", "base_url": "https://relay.example.test/v1",
         "provider_key": "my-relay"},
    ])
    ui = TelegramProviderManagementUI(FakeAdapter())
    state = {"providers": []}
    assert ui._custom_existing_match(state, name="my relay") == {
        "slug": "custom:my-relay", "name": "My Relay"}
    assert ui._custom_existing_match(
        state, base_url="https://relay.example.test/v1/") == {
        "slug": "custom:my-relay", "name": "My Relay"}
    assert ui._custom_existing_match(state, name="something else") is None


@pytest.mark.asyncio
async def test_open_custom_form_starts_add_flow_at_name_step(tmp_path):
    """``open(view="custom-form")`` (the /custom entry) lands on step 1 with
    the name input armed, exactly like tapping add-custom in /providers."""
    adapter = FakeAdapter()
    ui = TelegramProviderManagementUI(adapter)
    source = Source()

    assert await ui.open(
        source, [_provider()], current_model="vendor/model-a",
        current_provider="openrouter", session_key="s", profile_home=tmp_path,
        view="custom-form",
    ) is True

    state = _state(ui)
    assert state["view"] == "custom-form"
    assert state["custom_step"] == "name"
    assert state["custom_form"] == {}
    pending = ui._pending_inputs[ui._user_key(source)]
    assert pending["kind"] == "custom-name"
    assert pending["state"] is state
    assert "Send the provider name" in _rich_text(adapter.requests[-1])

    # The armed input consumes the next message as the endpoint name.
    assert await ui.handle_message(IncomingEvent(60), Source(message_id="60"), "My Endpoint") is True
    assert state["custom_form"]["name"] == "My Endpoint"
    assert state["custom_step"] == "url"



# ── Sharing labels ────────────────────────────────────────────────────


def test_sharing_labels_are_plain(monkeypatch):
    from plugins.platforms.telegram import provider_management_ui_sharing as sharing

    state, provider = {}, {"slug": "openrouter"}
    monkeypatch.setattr(sharing, "provider_sharing",
                        lambda s, p=None: {"can_share": True, "shared_with_all": False})
    assert sharing.provider_share_rows(1, state, provider)[0][0][0] == "Share"
    monkeypatch.setattr(sharing, "provider_sharing",
                        lambda s, p=None: {"can_share": True, "shared_with_all": True})
    assert sharing.provider_share_rows(1, state, provider)[0][0][0] == "Stop sharing"
    monkeypatch.setattr(sharing, "provider_sharing",
                        lambda s, p=None: {"can_share": False, "can_revoke": True})
    assert sharing.provider_share_rows(1, state, provider)[0][0][0] == "Stop sharing"
