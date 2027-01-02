"""Providers screen / Providers Health redesign spec (2026-12-31)."""
import asyncio
import time
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from plugins.platforms.telegram import provider_health as health
from plugins.platforms.telegram.provider_management_ui import (
    TelegramProviderManagementUI, _STATE_TTL_SECONDS, _PROVIDER_PAGE_SIZE,
)
from plugins.platforms.telegram.provider_management_ui_text import (
    _models_catalog_lines,
)


@dataclass(frozen=True)
class Source:
    chat_id: str = "-100999"
    user_id: str = "424242"
    user_name: str = "Owner Name"
    thread_id: str | None = None
    chat_type: str = "group"
    platform: Platform = Platform.TELEGRAM
    message_id: str = "50"
    profile: str | None = None


class Event:
    def __init__(self, message_id=55):
        self.message_id = message_id
        self.answers = []

    async def answer(self, text=None, alert=False):
        self.answers.append((text or "", alert))


class Adapter:
    def __init__(self):
        self._client = object()
        self.requests = []
        self.deleted = []
        self.gateway_runner = None
        self._next = 100

    def _peer_for(self, chat_id):
        return chat_id

    async def _input_peer_for(self, chat_id):
        return chat_id

    @staticmethod
    def _sent_message_id(response):
        return str(getattr(response, "id", "")) or None

    async def _mtproto_rich_request(self, request):
        self.requests.append(request)
        self._next += 1
        return SimpleNamespace(id=self._next)

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((str(chat_id), str(message_id)))
        return True


def row(slug="openrouter", name="OpenRouter", **updates):
    data = {
        "slug": slug, "name": name, "description": "", "auth_type": "api_key",
        "api_key_env_vars": [], "base_url_env_var": "", "signup_url": "",
        "is_catalog_provider": True, "configured": True, "ready": True,
        "is_current": slug == "openrouter", "is_profile_default": slug == "openrouter",
        "profile_default_model": "vendor/model-a" if slug == "openrouter" else "",
        "models": ["vendor/model-a", "vendor/model-b:free"], "total_models": 2,
        "default_model": "vendor/model-a", "default_reasoning": "",
    }
    data.update(updates)
    return data


def ui_state(rows=None, source=None, view="providers", **state_updates):
    ui = TelegramProviderManagementUI(Adapter())
    state = ui._new_state(
        source or Source(), rows or [row()], current_model="vendor/model-a",
        current_provider="openrouter", session_key="s", profile_home=None,
        view=view, selected_provider="openrouter" if view != "providers" else None)
    state["message_id"] = "55"
    state.update(state_updates)
    ui._refresh_list_credentials = lambda s: None
    return ui, state


def labels(markup):
    return [[b.text for b in r.buttons] for r in markup.rows]


def payload(markup, suffix):
    return next(b.type.data.decode() for r in markup.rows for b in r.buttons
                if b.type.data.decode().endswith(suffix))


def test_ttl_45min_and_provider_page_size_10():
    assert _STATE_TTL_SECONDS == 45 * 60
    assert _PROVIDER_PAGE_SIZE == 10


def test_providers_screen_new_look_rows_without_stealth(monkeypatch):
    rows = [row(), row("stealthy", "Stealthy", ready=False, configured=False,
                       models=["stealth/alpha"], total_models=1),
            row("loginp", "LoginP", auth_type="oauth"),
            row("hostp", "HostP", auth_type="virtual")]
    monkeypatch.setattr(TelegramProviderManagementUI, "_refresh_recent_picks",
                        staticmethod(lambda state: state.__setitem__(
                            "recent_providers", ["openrouter"])))
    ui, state = ui_state(rows, recent_providers=["openrouter"])
    text, markup = ui._render(state)
    assert "Added:</b> 3/4" in text or "Added: 3/4" in text
    assert "<li>" in text and "Selected:" in text
    assert "vendor/model-a" in text and "●" in text
    assert text.count("Current route") == 0
    assert "Hint:" not in text
    got = labels(markup)
    assert got[0][0] == "All" and got[0][1].startswith("API keys")
    assert got[1][0].startswith("OAuth / login") and got[1][1].startswith("Host / virtual")
    # Stealth is a models Filter option, never a Providers-screen button.
    assert got[2] == ["Recent", "Search providers"]
    assert not any(label.startswith("Stealth ·") for row in got for label in row)
    assert any(r == ["Add Custom", "Custom • 0"] or r[:2] == ["Add Custom", "Custom • 0"]
               for r in got)
    assert got[-1] == ["Providers Health"]
    provider_rows = [r for r in got if any("OpenRouter" in x or "Stealthy" in x for x in r)]
    assert all(len(r) == 1 for r in provider_rows)
    assert any("Added" in x and "✅" not in x and "⚪" not in x for r in provider_rows for x in r)
    assert any("Missing" in x for r in provider_rows for x in r)


def _plain(value):
    if isinstance(value, str):
        return value
    for name in ("texts", "items", "blocks"):
        children = getattr(value, name, None)
        if children is not None:
            return ("" if name == "texts" else "\n").join(
                _plain(child) for child in children)
    return _plain(value.text) if hasattr(value, "text") else ""


def test_provider_detail_health_first_in_status_no_hint():
    ui, state = ui_state(view="provider")
    text, _markup = ui._render(state)
    rendered = _plain(text)
    assert "Hint:" not in rendered
    assert rendered.index("Status & routing") < rendered.index("Health:")
    assert rendered.index("Health:") < rendered.index("Selected:")


def test_removed_stealth_provider_filter_falls_back_to_all_providers():
    ui, state = ui_state([row(), row("s", "S", models=["stealth/x"], total_models=1)],
                         filter="stealth")
    _text, markup = ui._render(state)
    flat = [x for r in labels(markup) for x in r]
    assert any(x.startswith("S ") or " S ·" in x for x in flat)
    assert any("OpenRouter ·" in x for x in flat)
    assert not any(x.startswith("Stealth ·") for x in flat)


def test_requested_by_group_only_never_dm():
    clicker = {"user_id": "1", "user_name": "O", "chat_type": "group"}
    assert "Requested by" in health.render_choice(clicker)
    dm = dict(clicker, chat_type="dm")
    assert "Requested by" not in health.render_choice(dm)
    assert "Requested by" not in health.render_running("instant", dm)
    report = health.Report(mode="full", results=[])
    assert "Requested by" not in health.render_summary(report, dm)
    # Full report is delivered in DM: never there, even if asked in a group.
    assert "Requested by" not in health.render_full(report, clicker)[0]
    assert "Providers Health" in health.render_choice(clicker)


def _result(slug, verdict):
    target = health.Target(slug=slug, name=slug.title(), base_url="https://x.example/v1",
                           api_key="k", credentials=[health.CredentialMeta(key_length=1)])
    ep = health.EndpointResult(
        endpoint=health.Endpoint("Model list", "GET", "https://x.example/v1/models"),
        status=200, elapsed=0.1, attempts=1)
    return health.ProviderResult(target=target, verdict=verdict, reason="why",
                                 elapsed=0.1, endpoints=[ep], model_count=2)


def test_health_collapsibles_order_clickable_badges():
    report = health.Report(mode="instant", elapsed=1.0, results=[
        _result("deadp", "dead"), _result("okp", "ok"),
        _result("reviewp", "review"), _result("currentp", "ok"),
        _result("issuep", "issue")])
    report.current_slug = "currentp"
    html = health.render_summary(report, {"user_id": "1", "user_name": "O",
                                          "chat_type": "dm"})
    order = [html.index(name) for name in
             ("Currentp", "Reviewp", "Okp", "Deadp", "Issuep")]
    assert order == sorted(order)
    assert "<details open><summary>" in html and "Currentp" in html
    assert html.count("<details") >= 10  # main + inner endpoint collapsible each
    assert "Endpoints" in html and "<table>" in html and "<li>" in html
    assert 'type="disabled"' not in html
    assert 'type="callback_data"' in html


@pytest.mark.asyncio
async def test_health_does_not_kill_original_card():
    ui, state = ui_state()
    ui._is_owner_actor = lambda source, home: True
    _text, markup = ui._render(state)
    original_payload = payload(markup, ":filter:all")
    await ui.handle_callback(Event(55), Source(), payload(markup, ":health"))
    # Original state/message binding untouched; health is its own state.
    assert state["view"] == "providers" and state["message_id"] == "55"
    assert ui._states[state["id"]] is state
    event = Event(55)
    assert await ui.handle_callback(event, Source(), original_payload)
    assert not any("expired" in a[0] for a in event.answers)


@pytest.mark.asyncio
async def test_close_expired_dm_instant_and_group_refusal_exact():
    ui, _state = ui_state()
    event = Event(99)
    dm = Source(chat_id="424242", chat_type="dm")
    assert await ui.handle_callback(event, dm, "pv:9999:close")
    assert ui.adapter.deleted == [("424242", "99")]
    # Group, unknown/expired card, stranger: exact refusal, no delete.
    stranger = Source(user_id="777")
    event2 = Event(88)
    assert await ui.handle_callback(event2, stranger, "pv:9999:close")
    assert ("-100999", "88") not in ui.adapter.deleted
    assert "owner" in event2.answers[0][0] and "allowed" in event2.answers[0][0]


@pytest.mark.asyncio
async def test_known_card_past_ttl_no_expiry_refusal_and_exact_wrong_user():
    ui, state = ui_state()
    state["created_at"] = time.monotonic() - 46 * 60
    _text, markup = ui._render(state)
    event = Event(55)
    await ui.handle_callback(event, Source(), payload(markup, ":filter:all"))
    assert not any("expired" in a[0] for a in event.answers)
    ui2, state2 = ui_state()
    _t, markup2 = ui2._render(state2)
    event2 = Event(55)
    await ui2.handle_callback(event2, Source(user_id="777"),
                              payload(markup2, ":filter:all"))
    assert "belongs to" in event2.answers[0][0]


def test_independent_provider_screen_spec():
    ui, state = ui_state(view="provider",
                         health_results={"openrouter": {"verdict": "dead",
                                                        "label": "Dead"}})
    text, _markup = ui._render(state)
    from plugins.platforms.telegram.provider_management_ui_text import _plain_rich_text
    def flatten(node):
        if isinstance(node, (list, tuple)):
            return " ".join(flatten(n) for n in node)
        parts = [_plain_rich_text(node)]
        for attr in ("blocks", "items", "text"):
            value = getattr(node, attr, None)
            if value is not None and not isinstance(value, str):
                parts.append(flatten(value))
        return " ".join(parts)
    plain = flatten(getattr(text, "blocks", text))
    assert "Selected" in plain and "Provider ID" in plain
    assert "Not selected" not in plain
    assert "Provider-listed default" not in plain
    assert "Dead" in plain


def test_models_screen_spec():
    state = {"current_provider": "openrouter", "current_model": "vendor/model-a"}
    provider = row()
    lines = _models_catalog_lines(
        lambda v, n: str(v)[:n], lambda s: "openrouter / vendor/model-a",
        state, provider, provider["models"], [0, 1], "", False, "")
    joined = "\n".join(lines)
    assert "Entries:" not in joined and "matching:" not in joined
    assert "Freshness" not in joined and "Green marks" not in joined
    assert "Provider-listed default" not in joined
    assert "Total" in joined and "Free" in joined
    assert "Current setup" in joined
    assert "**`vendor/model-a`** ● **`openrouter`**" in joined


@pytest.mark.asyncio
async def test_credential_success_checks_models_dead_and_rate_limit(monkeypatch):
    ui, state = ui_state(view="credentials")
    provider = state["providers"][0]
    outcomes = iter([
        {"attempted": True, "status": 401, "count": None, "error": "HTTPError",
         "models": []},
        {"attempted": True, "status": 429, "count": None, "error": "HTTPError",
         "models": []},
        {"attempted": True, "status": 200, "count": 2, "error": None,
         "models": ["m1", "m2:free"]},
    ])
    monkeypatch.setattr(TelegramProviderManagementUI, "_probe_live_catalog",
                        staticmethod(lambda p: next(outcomes)))
    edits = []
    async def fake_edit(s):
        edits.append((time.monotonic(), s.get("notice", "")))
    ui._edit = fake_edit
    await ui._finish_credential_added(state, provider, "Credential added.")
    assert "Checking models" in edits[0][1]
    assert "dead" in edits[-1][1].casefold()
    assert state["health_results"]["openrouter"]["verdict"] == "dead"
    await ui._finish_credential_added(state, provider, "Credential added.")
    assert "rate" in edits[-1][1].casefold() or "limited" in edits[-1][1].casefold()
    await ui._finish_credential_added(state, provider, "Credential added.")
    assert provider["models"] == ["m1", "m2:free"] and provider["total_models"] == 2
    assert "checked" in edits[-1][1].casefold()
    # No double-edit inside the same second.
    stamps = [t for t, _n in edits]
    assert all(b - a >= 0.99 for a, b in zip(stamps, stamps[1:]))
