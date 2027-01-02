"""Providers Health Board engine for the Telegram Providers screen.

Two modes, exactly as specified for V3 item 1:

- Instant: one pulse request per added provider (its model-list endpoint),
  answering only whether the key is accepted.
- Full Detailed: a doctor's examination — every endpoint of that provider's
  website where the key can be tested for its wire style (model list, health,
  API root, Responses-style, Chat-style, Anthropic-style, Gemini native and
  OpenAI-compatible surfaces, provider key endpoints), each result reported.

Credential values are used only to build request headers. Nothing rendered
here ever contains a key: reports carry key count and key length only.
Invalid-body POST probes (``{}``) prove route + auth through the provider's
validation error without asking for any generation.
"""
from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import escape
from typing import Any, Callable, Optional
from urllib.parse import quote, urlsplit

from plugins.platforms.telegram.mtproto_rich import rich_button

logger = logging.getLogger(__name__)

# Full-report messages stay under the owner's 32,000-character line; a longer
# report continues as thread replies in the DM.
REPORT_CHUNK_CHARS = 32_000
_BODY_CAP = 262_144
_VERDICTS = {
    "ok": ("OK", "success"),
    "dead": ("Dead", "danger"),
    "review": ("Review needed", "primary"),
    "expired": ("Expired", "danger"),
    "issue": ("Issue", "danger"),
}
_NON_HTTP_AUTH = {"aws_sdk", "vertex", "external_process", "virtual"}


# Verdict -> existing global ``badge:`` toast kind (callback_answer.py), so a
# tap answers immediately instead of rendering disabled-looking.
_BADGE_CALLBACKS = {
    "ok": "badge:enabled",
    "dead": "badge:key-error:key-dead",
    "expired": "badge:key-error:key-expired",
    "review": "badge:pending",
    "issue": "badge:failed",
}


def badge(verdict: str) -> str:
    label, style = _VERDICTS.get(verdict, _VERDICTS["issue"])
    return rich_button(label, kind="callback",
                       value=_BADGE_CALLBACKS.get(verdict, "badge:failed"),
                       style=style)


def verdict_label(verdict: str) -> str:
    return _VERDICTS.get(verdict, _VERDICTS["issue"])[0]


@dataclass
class CredentialMeta:
    auth_type: str = ""
    status: str = ""
    key_length: int = 0
    expires_at: Optional[float] = None
    last_error_code: Optional[int] = None
    last_error_reason: str = ""
    last_error_reset_at: Optional[float] = None


@dataclass
class Target:
    slug: str
    name: str
    style: str = "openai"  # openai | anthropic | responses | gemini | none
    base_url: str = ""
    models_url: str = ""
    api_key: str = field(default="", repr=False)
    auth_type: str = ""
    default_model: str = ""
    credentials: list[CredentialMeta] = field(default_factory=list)
    extra_headers: dict[str, str] = field(default_factory=dict, repr=False)
    resolve_error: str = ""
    probe_without_key: bool = False

    @property
    def key_count(self) -> int:
        if self.credentials:
            return len(self.credentials)
        return 1 if self.api_key else 0

    @property
    def key_lengths(self) -> list[int]:
        if self.credentials:
            return [c.key_length for c in self.credentials]
        return [len(self.api_key)] if self.api_key else []

    @property
    def expired(self) -> bool:
        now = time.time()
        return any(c.expires_at and c.expires_at < now for c in self.credentials)


@dataclass(frozen=True)
class Endpoint:
    label: str
    method: str
    url: str
    auth: str = "bearer"  # bearer | anthropic | gemini | none
    body: Optional[dict] = None
    primary: bool = False
    models: bool = False  # response may carry a model list worth counting


@dataclass
class EndpointResult:
    endpoint: Endpoint
    status: Optional[int] = None
    error: str = ""
    elapsed: float = 0.0
    attempts: int = 0
    detail: str = ""
    retry_after: str = ""
    rate_limit: dict[str, str] = field(default_factory=dict)
    model_count: Optional[int] = None
    free_count: Optional[int] = None

    @property
    def auth_proven(self) -> bool:
        if self.status == 200:
            return True
        # An invalid-body POST answered with a validation error proves the
        # route exists and the key passed authentication to reach validation.
        return bool(self.endpoint.body is not None and self.status in {400, 422})


@dataclass
class ProviderResult:
    target: Target
    verdict: str
    reason: str
    elapsed: float = 0.0
    endpoints: list[EndpointResult] = field(default_factory=list)
    primary_attempts: int = 0
    succeeded_attempt: Optional[int] = None
    model_count: Optional[int] = None
    free_count: Optional[int] = None

    @property
    def slowest(self) -> Optional[EndpointResult]:
        return max(self.endpoints, key=lambda r: r.elapsed, default=None)


@dataclass
class Report:
    mode: str  # instant | full
    results: list[ProviderResult] = field(default_factory=list)
    skipped: int = 0
    elapsed: float = 0.0
    current_slug: str = ""

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for result in self.results:
            out[result.verdict] = out.get(result.verdict, 0) + 1
        return out


# ── Style + endpoint matrix ──────────────────────────────────────────────

def classify_style(slug: str, api_mode: str, base_url: str, auth_type: str) -> str:
    slug = str(slug or "").casefold()
    host = (urlsplit(base_url).hostname or "").casefold() if base_url else ""
    path = (urlsplit(base_url).path or "").rstrip("/") if base_url else ""
    if slug == "moa" or str(auth_type or "").casefold() in _NON_HTTP_AUTH:
        # Vertex express / native Gemini bases are key-testable HTTP even
        # though the vertex auth type is host-managed; only a native Google
        # host earns the exception, never the OpenAI-compat endpoints route.
        if host in {"generativelanguage.googleapis.com", "aiplatform.googleapis.com"} \
                and "/endpoints/" not in (base_url or ""):
            return "gemini"
        return "none"
    if slug in {"gemini", "google", "google-gemini", "google-ai-studio"} \
            or host == "generativelanguage.googleapis.com":
        return "gemini"
    if api_mode == "anthropic_messages" or path.endswith("/anthropic"):
        return "anthropic"
    if api_mode == "codex_responses":
        return "responses"
    if api_mode == "bedrock_converse":
        return "none"
    return "openai"


def _origin(base: str) -> str:
    parts = urlsplit(base)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else base


def _v1_root(base: str) -> str:
    return base if base.rstrip("/").endswith("/v1") else base.rstrip("/") + "/v1"


def endpoint_matrix(target: Target) -> list[Endpoint]:
    """Every key-testable endpoint for the target's wire style, primary first."""
    base = target.base_url.rstrip("/")
    if not base or target.style == "none":
        return []
    origin = _origin(base)
    v1 = _v1_root(base)
    models_url = target.models_url.rstrip("/") or f"{base}/models"
    eps: list[Endpoint] = []
    if target.style == "anthropic":
        eps = [
            Endpoint("Model list (Anthropic)", "GET", f"{v1}/models", "anthropic",
                     primary=True, models=True),
            Endpoint("Health", "GET", f"{origin}/health", "anthropic"),
            Endpoint("Health (API path)", "GET", f"{base}/health", "anthropic"),
            Endpoint("API root", "GET", v1, "anthropic"),
            Endpoint("Messages (Anthropic-style)", "POST", f"{v1}/messages",
                     "anthropic", body={}),
            Endpoint("Chat completions (OpenAI-style)", "POST",
                     f"{v1}/chat/completions", "bearer", body={}),
            Endpoint("Responses (OpenAI-style)", "POST", f"{v1}/responses",
                     "bearer", body={}),
        ]
    elif target.style == "gemini":
        eps = [
            Endpoint("Model list (Gemini native)", "GET", f"{base}/models",
                     "gemini", primary=True, models=True),
            Endpoint("Model list (OpenAI-compatible)", "GET",
                     f"{base}/openai/models", "bearer", models=True),
            Endpoint("Chat completions (OpenAI-compatible)", "POST",
                     f"{base}/openai/chat/completions", "bearer", body={}),
            Endpoint("Health", "GET", f"{origin}/health", "gemini"),
            Endpoint("API root", "GET", base, "gemini"),
        ]
        model = target.default_model.strip().removeprefix("models/")
        if model and "/" not in model:
            eps.insert(3, Endpoint(
                "Generate content (Gemini native)", "POST",
                f"{base}/models/{quote(model, safe='')}:generateContent",
                "gemini", body={}))
    elif target.style == "responses":
        eps = [
            Endpoint("Model list", "GET", models_url, "bearer",
                     primary=True, models=True),
            Endpoint("Responses", "POST", f"{base}/responses", "bearer", body={}),
            Endpoint("Chat completions (OpenAI-style)", "POST",
                     f"{base}/chat/completions", "bearer", body={}),
            Endpoint("Messages (Anthropic-style)", "POST", f"{v1}/messages",
                     "anthropic", body={}),
            Endpoint("Health", "GET", f"{origin}/health", "bearer"),
            Endpoint("Health (API path)", "GET", f"{base}/health", "bearer"),
            Endpoint("API root", "GET", base, "bearer"),
        ]
    else:  # openai
        eps = [
            Endpoint("Model list", "GET", models_url, "bearer",
                     primary=True, models=True),
            Endpoint("Health", "GET", f"{origin}/health", "bearer"),
            Endpoint("Health (API path)", "GET", f"{base}/health", "bearer"),
            Endpoint("API root", "GET", base, "bearer"),
            Endpoint("Responses (OpenAI-style)", "POST", f"{base}/responses",
                     "bearer", body={}),
            Endpoint("Chat completions (OpenAI-style)", "POST",
                     f"{base}/chat/completions", "bearer", body={}),
            Endpoint("Messages (Anthropic-style)", "POST", f"{v1}/messages",
                     "anthropic", body={}),
        ]
        if target.slug.casefold() == "openrouter":
            eps.insert(1, Endpoint("Key info", "GET", f"{base}/key", "bearer"))
    seen: set[tuple[str, str]] = set()
    unique = []
    for ep in eps:
        if (ep.method, ep.url) not in seen:
            seen.add((ep.method, ep.url))
            unique.append(ep)
    return unique


# ── Target resolution (credential pool + runtime; values never rendered) ──

def _parse_expiry(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if float(value) > 10_000_000_000 else float(value)
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def _credential_meta(entry: Any) -> CredentialMeta:
    key = ""
    try:
        key = str(entry.runtime_api_key or "")
    except Exception:
        key = ""
    if not key:
        key = str(getattr(entry, "access_token", "") or "")
    expiry = _parse_expiry(getattr(entry, "expires_at_ms", None)) \
        or _parse_expiry(getattr(entry, "expires_at", None)) \
        or _parse_expiry(getattr(entry, "agent_key_expires_at", None))
    return CredentialMeta(
        auth_type=str(getattr(entry, "auth_type", "") or "")[:24],
        status=str(getattr(entry, "last_status", "") or "ok")[:24],
        key_length=len(key),
        expires_at=expiry,
        last_error_code=getattr(entry, "last_error_code", None),
        last_error_reason=str(getattr(entry, "last_error_reason", "") or "")[:64],
        last_error_reset_at=_parse_expiry(getattr(entry, "last_error_reset_at", None)),
    )


def resolve_target(provider: dict) -> Target:
    """Resolve one added provider to a probe target inside the profile scope."""
    slug = str(provider.get("slug") or "")
    target = Target(
        slug=slug,
        name=str(provider.get("name") or slug or "Provider"),
        auth_type=str(provider.get("auth_type") or ""),
        default_model=str(provider.get("default_model") or ""),
    )
    profile = None
    try:
        from providers import get_provider_profile
        profile = get_provider_profile(slug)
    except Exception:
        profile = None
    try:
        from agent.credential_pool import load_pool
        target.credentials = [_credential_meta(e) for e in load_pool(slug).entries()]
    except Exception as exc:
        logger.debug("Provider health pool read failed for %s (%s)", slug, type(exc).__name__)
    runtime: dict[str, Any] = {}
    try:
        from hermes_cli.runtime_provider import resolve_runtime_provider
        runtime = resolve_runtime_provider(requested=slug) or {}
    except Exception as exc:
        target.resolve_error = type(exc).__name__
    target.api_key = str(runtime.get("api_key") or "")
    profile_base = str(getattr(profile, "base_url", "") or "")
    target.base_url = str(runtime.get("base_url") or profile_base or "").strip()
    if profile is not None and target.base_url.rstrip("/") == profile_base.rstrip("/"):
        target.models_url = str(getattr(profile, "models_url", "") or "").strip()
    if not target.auth_type:
        target.auth_type = str(getattr(profile, "auth_type", "") or "")
    api_mode = str(runtime.get("api_mode") or getattr(profile, "api_mode", "") or "")
    target.style = classify_style(slug, api_mode, target.base_url, target.auth_type)
    if profile is not None:
        try:
            target.extra_headers = {
                str(k): str(v) for k, v in dict(profile.default_headers or {}).items()
            }
        except Exception:
            target.extra_headers = {}
    if target.base_url:
        try:
            from hermes_cli.config import get_custom_provider_extra_headers
            target.extra_headers.update(get_custom_provider_extra_headers(target.base_url) or {})
        except Exception:
            pass
    # Keyless probing is only meaningful where a key is genuinely optional
    # (custom/local endpoints); elsewhere a missing key is reported, not
    # misread as a rejected key.
    target.probe_without_key = bool(
        slug.casefold().startswith("custom") or slug.casefold() in {"lmstudio", "ollama"}
    )
    return target


def collect_targets(
    providers: list[dict], resolver: Callable[[dict], Target] = resolve_target,
) -> tuple[list[Target], int]:
    """Targets for added (configured/ready) providers; the rest are skipped."""
    targets, skipped = [], 0
    for provider in providers:
        if provider.get("ready") or provider.get("configured"):
            targets.append(resolver(provider))
        else:
            skipped += 1
    return targets, skipped


# ── Probing ───────────────────────────────────────────────────────────────

HttpFn = Callable[[str, str, dict, Optional[dict], float], tuple[int, dict, bytes]]


def default_http(method: str, url: str, headers: dict, body: Optional[dict],
                 timeout: float) -> tuple[int, dict, bytes]:
    import urllib.error
    import urllib.request

    from hermes_cli.urllib_security import open_credentialed_url

    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    for name, value in headers.items():
        request.add_header(name, value)
    try:
        with open_credentialed_url(request, timeout=timeout) as response:
            return (int(response.getcode()),
                    {k.casefold(): v for k, v in response.headers.items()},
                    response.read(_BODY_CAP))
    except urllib.error.HTTPError as exc:
        return (int(exc.code),
                {k.casefold(): v for k, v in (exc.headers or {}).items()},
                exc.read(_BODY_CAP) if exc.fp else b"")


def _auth_headers(target: Target, auth: str) -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": "hermes-cli"}
    # Provider-declared headers (e.g. gateway access tokens) ride along, but
    # never replace the credential header built below.
    for name, value in target.extra_headers.items():
        if name.casefold() not in {"authorization", "x-api-key", "x-goog-api-key"}:
            headers[name] = value
    key = target.api_key
    if key and auth == "bearer":
        headers["Authorization"] = f"Bearer {key}"
    elif key and auth == "gemini":
        headers["x-goog-api-key"] = key
    elif auth == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
        if key.startswith("sk-ant-oat"):
            headers["Authorization"] = f"Bearer {key}"
        elif key:
            headers["x-api-key"] = key
    return headers


def _redact(text: str, key: str) -> str:
    if key:
        text = text.replace(key, "[redacted]")
    try:
        from agent.redact import redact_sensitive_text
        text = redact_sensitive_text(text, force=True, redact_url_credentials=True)
    except Exception:
        return ""
    return " ".join(text.split())[:200]


def _error_detail(body: bytes, key: str) -> str:
    try:
        payload = json.loads(body.decode(errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        parts = [str(error.get(k) or "") for k in ("code", "type", "status", "message")]
        return _redact(" · ".join(p for p in parts if p), key)
    if isinstance(payload, dict):
        for name in ("message", "detail", "error_description"):
            if payload.get(name):
                return _redact(str(payload[name]), key)
    return ""


def _model_ids(body: bytes) -> list[str]:
    try:
        payload = json.loads(body.decode(errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return []
    items: Any = payload
    if isinstance(payload, dict):
        items = next((payload[k] for k in ("data", "models", "items")
                      if isinstance(payload.get(k), list)), [])
    ids = []
    for item in items if isinstance(items, list) else []:
        value = item if isinstance(item, str) else (
            item.get("id") or item.get("name") or item.get("model")
            if isinstance(item, dict) else None)
        if value:
            ids.append(str(value).removeprefix("models/"))
    return ids


def _probe_endpoint(target: Target, endpoint: Endpoint, http: HttpFn,
                    timeout: float, *, max_attempts: int,
                    sleep: Callable[[float], None]) -> EndpointResult:
    result = EndpointResult(endpoint=endpoint)
    headers = _auth_headers(target, endpoint.auth)
    for attempt in range(1, max_attempts + 1):
        result.attempts = attempt
        started = time.monotonic()
        try:
            status, resp_headers, body = http(
                endpoint.method, endpoint.url, headers, endpoint.body, timeout)
            result.status, result.error = status, ""
            result.retry_after = str(resp_headers.get("retry-after") or "")
            result.rate_limit = {
                k: str(v) for k, v in resp_headers.items()
                if "ratelimit" in k or k in {"x-ratelimit-limit", "x-ratelimit-remaining",
                                             "x-ratelimit-reset"}
            }
            result.detail = _error_detail(body, target.api_key) if status >= 400 else ""
            if endpoint.models and status == 200:
                ids = _model_ids(body)
                result.model_count = len(ids)
                result.free_count = sum(1 for m in ids if "free" in m.casefold())
        except Exception as exc:  # network, TLS, timeout: an outcome, not a crash
            result.status, result.error = None, type(exc).__name__
            result.detail = _redact(str(exc), target.api_key)
        result.elapsed += time.monotonic() - started
        transient = result.status is None or result.status == 429 or (
            result.status is not None and result.status >= 500)
        if not transient or attempt >= max_attempts:
            break
        wait = 0.5 * attempt
        if result.retry_after.isdigit():
            if int(result.retry_after) > 5:
                break  # honour a long Retry-After instead of hammering
            wait = max(wait, float(result.retry_after))
        sleep(wait)
        result.elapsed += wait
    return result


def _verdict(target: Target, results: list[EndpointResult]) -> tuple[str, str, Optional[int]]:
    primary = next((r for r in results if r.endpoint.primary), None)
    proven = next((r for r in results if r.auth_proven), None)
    succeeded = primary.attempts if primary and primary.auth_proven else None
    if primary is not None and primary.status in {401, 403}:
        detail = primary.detail.casefold()
        if target.expired or "expir" in detail:
            return "expired", f"Key rejected as expired (HTTP {primary.status}).", None
        return "dead", f"Key rejected by the model-list endpoint (HTTP {primary.status}).", None
    if primary is not None and primary.status == 429:
        return "review", "Rate limited on the model-list endpoint (HTTP 429).", None
    if primary is not None and primary.status == 200:
        return "ok", "Key accepted; model list returned.", succeeded
    if proven is not None:
        return "ok", (f"Key accepted at {proven.endpoint.label} "
                      f"(HTTP {proven.status}); model list did not answer cleanly."), \
            (primary.attempts if primary else proven.attempts)
    if primary is not None and primary.status is None:
        if all(r.status is None for r in results):
            return "dead", f"Unreachable: every endpoint failed ({primary.error}).", None
        return "review", f"Model list unreachable ({primary.error}); other endpoints answered.", None
    if primary is not None and primary.status is not None and primary.status >= 500:
        return "review", f"Provider error on the model-list endpoint (HTTP {primary.status}).", None
    if primary is not None:
        return "issue", f"Model-list endpoint answered HTTP {primary.status}.", None
    return "review", "No endpoint could be tested.", None


def probe_target(target: Target, mode: str, http: HttpFn = default_http, *,
                 timeout: float = 10.0,
                 sleep: Callable[[float], None] = time.sleep) -> ProviderResult:
    started = time.monotonic()
    if target.style == "none" or not target.base_url:
        verdict = "expired" if target.expired else "review"
        reason = ("Stored credential is past its expiry; this provider has no "
                  "HTTP key endpoint to test." if target.expired else
                  "Host-managed credential with no HTTP key endpoint to test; "
                  "presence only, no remote validation was made.")
        if not target.base_url and target.resolve_error:
            reason = (f"Runtime resolution failed ({target.resolve_error}); "
                      "no endpoint could be tested.")
        return ProviderResult(target, verdict, reason, time.monotonic() - started)
    if not target.api_key and not target.probe_without_key:
        verdict = "expired" if target.expired else "review"
        return ProviderResult(
            target, verdict,
            "No usable key could be resolved from the credential pool or "
            "environment, so no request was sent.",
            time.monotonic() - started)
    endpoints = endpoint_matrix(target)
    if mode == "instant":
        endpoints = [ep for ep in endpoints if ep.primary]
    results = [
        _probe_endpoint(target, ep, http, timeout,
                        max_attempts=3 if (mode == "full" and ep.primary) else 1,
                        sleep=sleep)
        for ep in endpoints
    ]
    verdict, reason, succeeded = _verdict(target, results)
    primary = next((r for r in results if r.endpoint.primary), None)
    counted = next((r for r in results if r.model_count is not None), None)
    return ProviderResult(
        target=target, verdict=verdict, reason=reason,
        elapsed=time.monotonic() - started, endpoints=results,
        primary_attempts=primary.attempts if primary else 0,
        succeeded_attempt=succeeded,
        model_count=counted.model_count if counted else None,
        free_count=counted.free_count if counted else None,
    )


def run_health(targets: list[Target], mode: str, http: HttpFn = default_http, *,
               skipped: int = 0, max_workers: int = 8,
               timeout: float = 10.0,
               sleep: Callable[[float], None] = time.sleep) -> Report:
    """Probe providers concurrently; endpoints within a provider stay serial."""
    started = time.monotonic()
    if targets:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(targets))) as pool:
            results = list(pool.map(
                lambda t: probe_target(t, mode, http, timeout=timeout, sleep=sleep),
                targets))
    else:
        results = []
    return Report(mode=mode, results=results, skipped=skipped,
                  elapsed=time.monotonic() - started)


# ── Rendering (rich HTML; badges are clickable callback buttons) ────────

def _fmt_seconds(value: float) -> str:
    return f"{value:.1f}s" if value >= 1 else f"{value * 1000:.0f}ms"


def _fmt_epoch(value: Optional[float]) -> str:
    if not value:
        return ""
    return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%d %H:%M UTC")


def clicker_html(clicker: dict) -> str:
    """'Requested by' line: group/forum cards only, never a DM card."""
    if str(clicker.get("chat_type") or "") not in {"group", "forum"}:
        return ""
    user_id = str(clicker.get("user_id") or "")
    name = str(clicker.get("user_name") or user_id or "Owner")
    if user_id.isdecimal():
        pill = rich_button(name, kind="profile", value=user_id)
    else:
        pill = f"<b>{escape(name)}</b>"
    return f"Requested by {pill} (<code>{escape(user_id)}</code>)"


def _requested_line(clicker: dict) -> list[str]:
    line = clicker_html(clicker)
    return [f"<p>{line}</p>"] if line else []


def render_choice(clicker: dict) -> str:
    return "\n".join([
        "<h1>Providers Health</h1>",
        *_requested_line(clicker),
        "<p><b>Instant</b> sends one pulse request to each added provider and "
        "reports whether its key is accepted.</p>",
        "<p><b>Full Detailed</b> examines every endpoint where each key can be "
        "tested. The full report arrives in your DM; a summary replies here.</p>",
    ])


def render_running(mode: str, clicker: dict) -> str:
    label = "Instant pulse check" if mode == "instant" else "Full Detailed examination"
    note = ("When it finishes, the result will appear here; if it takes "
            "longer than a few minutes, a new message will be sent instead."
            if mode == "instant" else
            "The full report will arrive in your DM and a summary will reply here.")
    return "\n".join([
        "<h1>Providers Health</h1>",
        *_requested_line(clicker),
        f"<p>{rich_button('Running', kind='callback', value='badge:running', style='primary')} "
        f"<b>{label}</b> is running now.</p>",
        f"<p>{note}</p>",
    ])


def _counts_line(report: Report) -> str:
    counts = report.counts()
    parts = [f"{badge(v)} {counts[v]}" for v in
             ("ok", "dead", "expired", "review", "issue") if counts.get(v)]
    return " · ".join(parts) if parts else "No added providers were checked."


def _models_text(result: ProviderResult) -> str:
    if result.model_count is None:
        return "Models: not returned"
    if result.free_count:
        return f"Models: {result.model_count} total · {result.free_count} free"
    return f"Models: {result.model_count} total"


# Order: current first (open), then review, OK, dead, the rest closed.
_VERDICT_ORDER = {"review": 1, "ok": 2, "dead": 3, "expired": 4, "issue": 4}


def sorted_results(report: Report) -> list[ProviderResult]:
    current = str(report.current_slug or "").casefold()

    def rank(result: ProviderResult) -> int:
        if current and result.target.slug.casefold() == current:
            return 0
        return _VERDICT_ORDER.get(result.verdict, 4)

    return sorted(report.results, key=rank)


def _is_current(report: Report, result: ProviderResult) -> bool:
    current = str(report.current_slug or "").casefold()
    return bool(current) and result.target.slug.casefold() == current


def render_summary(report: Report, clicker: dict, *, dm_note: str = "") -> str:
    title = "Providers Health — Instant" if report.mode == "instant" \
        else "Providers Health — Full Detailed summary"
    lines = [
        f"<h1>{title}</h1>",
        *_requested_line(clicker),
        f"<p>{_counts_line(report)}</p>",
        f"<p>Checked {len(report.results)} added provider(s) in "
        f"{_fmt_seconds(report.elapsed)}"
        + (f"; {report.skipped} not-configured provider(s) skipped." if report.skipped else ".")
        + "</p>",
    ]
    if dm_note:
        lines.append(f"<p>{escape(dm_note)}</p>")
    lines.append("<hr />")
    header = lines
    sections = [
        _provider_section(result, open_section=_is_current(report, result),
                          detailed=False)
        for result in sorted_results(report)
    ] or ["<p>No added providers were checked.</p>"]
    html = "\n".join(header + sections)
    if len(html) > REPORT_CHUNK_CHARS:  # keep the summary one message
        compact = [
            _provider_section(result, open_section=_is_current(report, result),
                              detailed=False, compact=True)
            for result in sorted_results(report)
        ]
        html = "\n".join(header + compact)
    return html


def _why_slow(result: ProviderResult) -> str:
    notes = []
    slowest = result.slowest
    if slowest is not None and slowest.elapsed >= 1:
        notes.append(f"slowest endpoint {slowest.endpoint.label} took "
                     f"{_fmt_seconds(slowest.elapsed)}")
    retries = sum(r.attempts - 1 for r in result.endpoints)
    if retries:
        notes.append(f"{retries} retry attempt(s) on the model-list endpoint")
    timeouts = [r for r in result.endpoints if r.status is None]
    if timeouts:
        notes.append(f"{len(timeouts)} endpoint(s) did not answer "
                     f"({', '.join(sorted({r.error for r in timeouts}))})")
    return "; ".join(notes) if notes else "every endpoint answered promptly"


def _rate_limit_text(result: ProviderResult) -> str:
    limited = [r for r in result.endpoints if r.status == 429]
    cooldown = [c for c in result.target.credentials
                if c.last_error_reset_at and c.last_error_reset_at > time.time()]
    if not limited and not cooldown:
        return ""
    parts = []
    for r in limited:
        detail = r.detail or "no reason given by the provider"
        if r.retry_after:
            detail += f"; Retry-After: {r.retry_after}"
        if r.rate_limit:
            detail += "; " + ", ".join(f"{k}: {v}" for k, v in sorted(r.rate_limit.items()))
        parts.append(f"{r.endpoint.label}: {detail}")
    for cred in cooldown:
        parts.append("credential pool cooldown until "
                     f"{_fmt_epoch(cred.last_error_reset_at)}"
                     + (f" ({cred.last_error_reason})" if cred.last_error_reason else ""))
    return "Rate limit: " + " · ".join(parts)


def _provider_section(result: ProviderResult, *, open_section: bool = False,
                      detailed: bool = True, compact: bool = False) -> str:
    """One provider: main collapsible (name + clickable badge); opening it
    shows the bulleted overview, with the endpoint table in a second,
    inner collapsible below it (hidden until opened)."""
    target = result.target
    lengths = ", ".join(str(n) for n in target.key_lengths) or "none resolved"
    lines = [
        "<ul>",
        f"<li>Verdict: {escape(result.reason)}</li>",
        f"<li>Time taken: {_fmt_seconds(result.elapsed)} — {_why_slow(result)}</li>",
        f"<li>{_models_text(result)}</li>",
    ]
    rate = _rate_limit_text(result)
    if rate:
        lines.append(f"<li>{escape(rate)}</li>")
    if detailed and not compact:
        if result.primary_attempts:
            attempt = (f"succeeded on attempt {result.succeeded_attempt}"
                       if result.succeeded_attempt else
                       f"no successful attempt in {result.primary_attempts} attempt(s)")
            lines.append(f"<li>Model-list attempts: {result.primary_attempts} ({attempt})</li>")
        lines.append(f"<li>Keys added: {target.key_count} · key length(s): {lengths} "
                     "characters (values never shown)</li>")
        for index, cred in enumerate(target.credentials, 1):
            bits = [f"Credential {index}: {cred.auth_type or 'unknown type'}",
                    f"status {cred.status or 'ok'}", f"key length {cred.key_length}"]
            if cred.expires_at:
                bits.append(f"expires {_fmt_epoch(cred.expires_at)}")
            if cred.last_error_code or cred.last_error_reason:
                bits.append("last error "
                            + " ".join(str(x) for x in
                                       (cred.last_error_code, cred.last_error_reason) if x))
            lines.append(f"<li>{escape(' · '.join(bits))}</li>")
        lines.append(f"<li>Website / base URL: <code>{escape(target.base_url or 'not resolved')}</code></li>")
        lines.append(f"<li>Wire style: {escape(target.style)} · auth: "
                     f"{escape(target.auth_type or 'unknown')}</li>")
    lines.append("</ul>")
    if result.endpoints and not compact:
        rows = ["<table><tbody>"]
        for r in result.endpoints:
            outcome = f"HTTP {r.status}" if r.status is not None else escape(r.error)
            if r.detail:
                outcome += f" — {escape(r.detail)}"
            rows.append(
                f"<tr><td>{escape(r.endpoint.label)}</td>"
                f"<td><code>{r.endpoint.method} {escape(r.endpoint.url)}</code></td>"
                f"<td>{outcome}</td><td>{_fmt_seconds(r.elapsed)}</td>"
                f"<td>{r.attempts} attempt(s)</td></tr>")
        rows.append("</tbody></table>")
        lines.append("<details><summary>Endpoints</summary>"
                     + "\n".join(rows) + "</details>")
    elif not result.endpoints:
        lines.append("<p>No endpoint was tested for this provider.</p>")
    open_attr = " open" if open_section else ""
    summary = f"<b>{escape(target.name)}</b> {badge(result.verdict)}"
    return (f"<details{open_attr}><summary>{summary}</summary>"
            + "\n".join(lines) + "</details>")


def render_full(report: Report, clicker: dict) -> list[str]:
    """Full DM report, split into ≤32,000-char messages at provider boundaries."""
    header = "\n".join([
        "<h1>Providers Health — Full Detailed report</h1>",
        f"<p>{_counts_line(report)}</p>",
        f"<p>Checked {len(report.results)} added provider(s) in "
        f"{_fmt_seconds(report.elapsed)}; providers ran in parallel, endpoints "
        "within a provider one after another."
        + (f" {report.skipped} not-configured provider(s) skipped." if report.skipped else "")
        + "</p>",
        "<p>Key values are never shown; only key count and key length.</p>",
        "<hr />",
    ])
    sections = [_provider_section(r, open_section=_is_current(report, r)) for r in sorted_results(report)] or [
        "<p>No added providers were found to examine.</p>"]
    chunks: list[str] = []
    current = header
    for section in sections:
        for piece in _split_section(section):
            if len(current) + len(piece) + 1 > REPORT_CHUNK_CHARS and current != header:
                chunks.append(current)
                current = ("<h1>Providers Health — Full Detailed report (continued)</h1>\n"
                           + piece)
            else:
                current = f"{current}\n{piece}" if current else piece
    chunks.append(current)
    return chunks


def _split_section(section: str) -> list[str]:
    if len(section) <= REPORT_CHUNK_CHARS - 200:
        return [section]
    pieces, current = [], ""
    for line in section.split("\n"):
        while len(line) > REPORT_CHUNK_CHARS - 200:
            pieces.append(line[:REPORT_CHUNK_CHARS - 200])
            line = line[REPORT_CHUNK_CHARS - 200:]
        if len(current) + len(line) + 1 > REPORT_CHUNK_CHARS - 200 and current:
            pieces.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        pieces.append(current)
    return pieces
