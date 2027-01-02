"""Provider Health Board (V3 item 1): mocked-HTTP engine + Telegram wiring."""
import asyncio
import json
import time
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from plugins.platforms.telegram import provider_health as health
from plugins.platforms.telegram.provider_management_ui import (
    TelegramProviderManagementUI,
)

SECRET = "sk-test-SECRET-VALUE-1234567890"


def _target(**updates):
    target = health.Target(
        slug="openrouter", name="OpenRouter", style="openai",
        base_url="https://openrouter.ai/api/v1", api_key=SECRET,
        auth_type="api_key", default_model="vendor/model-a",
        credentials=[health.CredentialMeta(
            auth_type="api_key", status="ok", key_length=len(SECRET))],
    )
    for key, value in updates.items():
        setattr(target, key, value)
    return target


def _http(responses, calls=None):
    """Mock HTTP: responses maps (method, url-suffix) -> (status, headers, body)."""
    def call(method, url, headers, body, timeout):
        if calls is not None:
            calls.append((method, url, dict(headers), body))
        for (want_method, suffix), response in responses.items():
            if method == want_method and url.endswith(suffix):
                status, resp_headers, payload = response
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                return status, resp_headers, raw
        return 404, {}, b'{"error": {"message": "not found"}}'
    return call


MODELS = {"data": [{"id": "vendor/model-a"}, {"id": "vendor/model-b:free"},
                   {"id": "vendor/free-model"}]}


# ── Endpoint matrix ───────────────────────────────────────────────────────

def test_openai_matrix_covers_every_key_testable_surface():
    eps = health.endpoint_matrix(_target())
    urls = [(e.method, e.url) for e in eps]
    assert eps[0].primary and urls[0] == ("GET", "https://openrouter.ai/api/v1/models")
    assert ("GET", "https://openrouter.ai/api/v1/key") in urls  # OpenRouter key info
    assert ("GET", "https://openrouter.ai/health") in urls
    assert ("GET", "https://openrouter.ai/api/v1/health") in urls
    assert ("GET", "https://openrouter.ai/api/v1") in urls
    assert ("POST", "https://openrouter.ai/api/v1/responses") in urls
    assert ("POST", "https://openrouter.ai/api/v1/chat/completions") in urls
    assert ("POST", "https://openrouter.ai/api/v1/messages") in urls
    assert len(urls) == len(set(urls))


def test_anthropic_matrix_uses_x_api_key_and_messages():
    target = _target(slug="anthropic", name="Anthropic", style="anthropic",
                     base_url="https://api.anthropic.com")
    eps = health.endpoint_matrix(target)
    assert eps[0].url == "https://api.anthropic.com/v1/models"
    assert eps[0].auth == "anthropic"
    assert any(e.url.endswith("/v1/messages") and e.auth == "anthropic" for e in eps)
    assert any(e.url.endswith("/v1/chat/completions") and e.auth == "bearer" for e in eps)
    calls = []
    http = _http({("GET", "/v1/models"): (200, {}, {"data": [{"id": "claude-x"}]})}, calls)
    result = health.probe_target(target, "instant", http)
    assert result.verdict == "ok"
    assert calls[0][2]["x-api-key"] == SECRET
    assert calls[0][2]["anthropic-version"] == "2023-06-01"
    assert "Authorization" not in calls[0][2]


def test_gemini_matrix_native_and_openai_compatible():
    target = _target(
        slug="gemini", name="Gemini", style="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        default_model="gemini-3-flash")
    eps = health.endpoint_matrix(target)
    assert eps[0].auth == "gemini" and eps[0].url.endswith("/v1beta/models")
    assert any(e.url.endswith("/v1beta/openai/models") for e in eps)
    assert any(e.url.endswith("/v1beta/openai/chat/completions") for e in eps)
    assert any(":generateContent" in e.url for e in eps)
    calls = []
    http = _http({("GET", "/v1beta/models"): (
        200, {}, {"models": [{"name": "models/gemini-3-flash"},
                             {"name": "models/gemini-free"}]})}, calls)
    result = health.probe_target(target, "instant", http)
    assert result.verdict == "ok" and result.model_count == 2 and result.free_count == 1
    assert calls[0][2]["x-goog-api-key"] == SECRET


def test_responses_and_none_styles():
    codex = _target(slug="openai-codex", style="responses",
                    base_url="https://chatgpt.com/backend-api/codex",
                    auth_type="oauth_external")
    urls = [e.url for e in health.endpoint_matrix(codex)]
    assert any(u.endswith("/codex/responses") for u in urls)
    assert health.classify_style("bedrock", "bedrock_converse", "", "aws_sdk") == "none"
    assert health.classify_style("moa", "", "", "virtual") == "none"
    assert health.classify_style("custom:relay", "chat_completions",
                                 "https://relay.example/v1", "api_key") == "openai"
    assert health.classify_style("gemini", "", "", "api_key") == "gemini"


# ── Probing verdicts ──────────────────────────────────────────────────────

def test_instant_is_exactly_one_request_and_counts_free_models():
    calls = []
    http = _http({("GET", "/models"): (200, {}, MODELS)}, calls)
    result = health.probe_target(_target(), "instant", http)
    assert len(calls) == 1
    assert result.verdict == "ok"
    assert result.model_count == 3 and result.free_count == 2
    assert calls[0][2]["Authorization"] == f"Bearer {SECRET}"


def test_full_rejected_key_is_dead_and_expired_wording_is_expired():
    http = _http({("GET", "/models"): (401, {}, {"error": {"message": "invalid key"}})})
    assert health.probe_target(_target(), "full", http).verdict == "dead"
    http = _http({("GET", "/models"): (401, {}, {"error": {"message": "key expired"}})})
    assert health.probe_target(_target(), "full", http).verdict == "expired"
    past = _target(credentials=[health.CredentialMeta(
        auth_type="oauth", status="ok", key_length=10,
        expires_at=time.time() - 60)])
    assert health.probe_target(past, "full", http).verdict == "expired"


def test_full_rate_limit_retries_then_review_with_reason():
    calls = []
    http = _http({("GET", "/models"): (
        429, {"retry-after": "30", "x-ratelimit-remaining": "0"},
        {"error": {"message": "quota exceeded for this key"}})}, calls)
    result = health.probe_target(_target(), "full", http, sleep=lambda _s: None)
    assert result.verdict == "review"
    # A long Retry-After is honoured: no hammering retries.
    assert result.primary_attempts == 1
    section = health._provider_section(result)
    assert "Rate limit:" in section and "quota exceeded" in section
    assert "Retry-After: 30" in section


def test_full_transient_failure_succeeds_on_later_attempt():
    attempts = {"n": 0}

    def http(method, url, headers, body, timeout):
        if url.endswith("/models"):
            attempts["n"] += 1
            if attempts["n"] < 3:
                return 503, {}, b'{"error": {"message": "upstream"}}'
            return 200, {}, json.dumps(MODELS).encode()
        return 404, {}, b"{}"

    result = health.probe_target(_target(), "full", http, sleep=lambda _s: None)
    assert result.verdict == "ok"
    assert result.primary_attempts == 3 and result.succeeded_attempt == 3


def test_unreachable_everywhere_is_dead_and_no_key_sends_nothing():
    def http(method, url, headers, body, timeout):
        raise TimeoutError("timed out")

    assert health.probe_target(_target(), "full", http).verdict == "dead"
    calls = []
    keyless = _target(api_key="", credentials=[])
    result = health.probe_target(keyless, "full", _http({}, calls))
    assert result.verdict == "review" and calls == []
    local = _target(slug="bedrock", style="none", base_url="", auth_type="aws_sdk")
    assert health.probe_target(local, "full", _http({}, calls)).verdict == "review"
    assert calls == []


def test_validation_error_proves_auth_when_model_list_missing():
    http = _http({
        ("GET", "/models"): (404, {}, {"error": {"message": "no route"}}),
        ("POST", "/responses"): (400, {}, {"error": {"message": "model is required"}}),
    })
    result = health.probe_target(_target(), "full", http)
    assert result.verdict == "ok"


def test_collect_targets_only_added_providers():
    providers = [
        {"slug": "a", "name": "A", "ready": True},
        {"slug": "b", "name": "B", "configured": True},
        {"slug": "c", "name": "C"},
    ]
    targets, skipped = health.collect_targets(
        providers, resolver=lambda p: _target(slug=p["slug"], name=p["name"]))
    assert [t.slug for t in targets] == ["a", "b"] and skipped == 1


# ── Rendering: badges, clicker, redaction, split ──────────────────────────

def _report(mode="full"):
    http = _http({("GET", "/models"): (200, {}, MODELS),
                  ("GET", "/key"): (200, {}, {"data": {"label": "x"}})})
    return health.run_health([_target()], mode, http, skipped=2)


def test_rendering_badges_clicker_and_never_the_key():
    clicker = {"user_id": "424242", "user_name": "Owner Name", "chat_type": "group"}
    report = _report()
    summary = health.render_summary(report, clicker, dm_note="sent")
    full = health.render_full(report, clicker)
    for html in [summary, *full, health.render_choice(clicker),
                 health.render_running("full", clicker)]:
        assert SECRET not in html
    assert "Owner Name" in summary and "tg://user?id=424242" in summary
    assert "Requested by" not in full[0]  # full report is a DM card
    assert ">OK<" in summary  # rich badge
    assert f"key length(s): {len(SECRET)}" in full[0]
    assert "Keys added: 1" in full[0]
    assert "https://openrouter.ai/api/v1" in full[0]  # base URL / where sent
    assert "Models: 3 total · 2 free" in full[0]
    assert "attempt" in full[0] and "Time taken" in full[0]


def test_full_report_splits_over_32000_chars():
    targets = [_target(slug=f"custom:p{i}", name=f"Provider {i} " + "x" * 80)
               for i in range(60)]
    http = _http({("GET", "/models"): (200, {}, MODELS)})
    report = health.run_health(targets, "full", http)
    chunks = health.render_full(report, {"user_id": "1", "user_name": "O"})
    assert len(chunks) > 1
    assert all(len(c) <= health.REPORT_CHUNK_CHARS for c in chunks)
    assert "continued" in chunks[1]


# ── Telegram wiring ───────────────────────────────────────────────────────

@dataclass(frozen=True)
class Source:
    chat_id: str = "-100999"
    user_id: str = "424242"
    user_name: str = "Owner Name"
    thread_id: str | None = "77"
    chat_type: str = "group"
    platform: Platform = Platform.TELEGRAM
    message_id: str = "50"
    profile: str | None = None


class CallbackEvent:
    def __init__(self, message_id):
        self.message_id = message_id
        self.answers = []

    async def answer(self, text=None, alert=False):
        self.answers.append((text or "", alert))


class FakeAdapter:
    def __init__(self):
        self._client = object()
        self.requests = []
        self.deleted = []
        self.gateway_runner = None
        self._next_id = 100

    def _peer_for(self, chat_id):
        return chat_id

    async def _input_peer_for(self, chat_id):
        return chat_id

    @staticmethod
    def _sent_message_id(response):
        return str(getattr(response, "id", "")) or None

    async def _mtproto_rich_request(self, request):
        self.requests.append(request)
        self._next_id += 1
        return SimpleNamespace(id=self._next_id)

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((str(chat_id), str(message_id)))
        return True


def _provider_row(**updates):
    row = {
        "slug": "openrouter", "name": "OpenRouter", "description": "",
        "auth_type": "api_key", "api_key_env_vars": ["OPENROUTER_API_KEY"],
        "base_url_env_var": "", "signup_url": "", "is_catalog_provider": True,
        "configured": True, "ready": True, "is_current": True,
        "is_profile_default": True, "profile_default_model": "vendor/model-a",
        "models": ["vendor/model-a"], "total_models": 1,
        "default_model": "vendor/model-a", "default_reasoning": "",
    }
    row.update(updates)
    return row


def _ui_with_state(adapter=None):
    ui = TelegramProviderManagementUI(adapter or FakeAdapter())
    state = ui._new_state(
        Source(), [_provider_row()], current_model="vendor/model-a",
        current_provider="openrouter", session_key="s1", profile_home=None,
        view="providers")
    state["message_id"] = "55"
    return ui, state


def _buttons(markup):
    return [[b.text for b in row.buttons] for row in markup.rows]


def _payload(markup, suffix):
    return next(
        b.type.data.decode() for row in markup.rows for b in row.buttons
        if b.type.data.decode().endswith(suffix))


def test_provider_health_button_is_very_bottom_of_providers_screen():
    ui, state = _ui_with_state()
    _text, markup = ui._render(state)
    assert _buttons(markup)[-1] == ["Providers Health"]


@pytest.mark.asyncio
async def test_health_is_owner_only():
    ui, state = _ui_with_state()
    ui._is_owner_actor = lambda source, home: False
    _text, markup = ui._render(state)
    event = CallbackEvent(55)
    assert await ui.handle_callback(event, Source(), _payload(markup, ":health"))
    assert event.answers == [("Providers Health is owner-only.", True)]
    assert ui.adapter.requests == []


@pytest.mark.asyncio
async def test_health_opens_new_choice_message_with_back_and_close(monkeypatch):
    ui, state = _ui_with_state()
    ui._is_owner_actor = lambda source, home: True
    _text, markup = ui._render(state)
    event = CallbackEvent(55)
    assert await ui.handle_callback(event, Source(), _payload(markup, ":health"))
    assert len(ui.adapter.requests) == 1  # a NEW message, not an edit
    request = ui.adapter.requests[0]
    assert type(request).__name__ == "SendMessageRequest"
    # Health is its own state/message; the original card stays alive.
    assert state["view"] == "providers" and state["message_id"] == "55"
    health_state = next(v for v in ui._states.values() if v is not state)
    assert health_state["view"] == "health" and health_state["message_id"] != "55"
    labels = [label for row in _buttons(request.reply_markup) for label in row]
    assert labels == ["Instant", "Full Detailed", "Back", "Close"]


def _mock_report(monkeypatch, mode="instant"):
    report = _report(mode)
    monkeypatch.setattr(
        TelegramProviderManagementUI, "_collect_health_report",
        lambda self, state, m: report)
    return report


async def _open_health(ui, state):
    ui._is_owner_actor = lambda source, home: True
    _text, markup = ui._render(state)
    await ui.handle_callback(CallbackEvent(55), Source(), _payload(markup, ":health"))
    return ui.adapter.requests[-1].reply_markup


@pytest.mark.asyncio
async def test_instant_edits_running_card_when_quick(monkeypatch):
    ui, state = _ui_with_state()
    _mock_report(monkeypatch, "instant")
    markup = await _open_health(ui, state)
    health_state = next(v for v in ui._states.values() if v is not state)
    event = CallbackEvent(int(health_state["message_id"]))
    await ui.handle_callback(event, Source(), _payload(markup, ":health-instant"))
    assert event.answers and event.answers[0][1] is True  # alert
    await asyncio.gather(*list(ui._health_jobs.values()), return_exceptions=True)
    assert health_state["view"] == "health-result"
    assert state["health_results"]["openrouter"]["verdict"] == "ok"
    edits = [r for r in ui.adapter.requests if type(r).__name__ == "EditMessageRequest"]
    assert edits, "quick Instant result edits the running card"
    html = getattr(edits[-1].rich_message, "html", "") or edits[-1].message
    assert ">OK<" in html and "Owner Name" in html and SECRET not in html
    labels = [label for row in _buttons(edits[-1].reply_markup) for label in row]
    assert labels == ["Back", "Close"]


@pytest.mark.asyncio
async def test_full_detailed_dm_report_and_thread_summary(monkeypatch):
    ui, state = _ui_with_state()
    _mock_report(monkeypatch, "full")
    markup = await _open_health(ui, state)
    health_state = next(v for v in ui._states.values() if v is not state)
    click_id = int(health_state["message_id"])
    event = CallbackEvent(click_id)
    await ui.handle_callback(event, Source(), _payload(markup, ":health-full"))
    assert "full report will arrive in your DM" in event.answers[0][0]
    assert event.answers[0][1] is True
    await asyncio.gather(*list(ui._health_jobs.values()), return_exceptions=True)
    sends = [r for r in ui.adapter.requests if type(r).__name__ == "SendMessageRequest"]
    dm = [r for r in sends if str(r.peer) == "424242"]
    summary = [r for r in sends if str(r.peer) == "-100999"]
    assert dm, "full report must go to the clicker's DM"
    dm_html = getattr(dm[-1].rich_message, "html", "") or dm[-1].message
    assert "Full Detailed report" in dm_html and SECRET not in dm_html
    assert summary, "summary must be sent in the originating chat"
    reply = summary[-1].reply_to
    assert getattr(reply, "reply_to_msg_id", None) == click_id
    summary_html = getattr(summary[-1].rich_message, "html", "") or summary[-1].message
    assert ">OK<" in summary_html and "tg://user?id=424242" in summary_html
    labels = [label for row in _buttons(summary[-1].reply_markup) for label in row]
    assert labels == ["Back", "Close"]
