"""Pure text helpers for the Telegram provider-management UI.

Moved verbatim from ``provider_management_ui.py`` so that file stays within its
line budget: page footers, notice splitting, credential status labels,
provider/model labels, catalog text, and the custom-endpoint form/key cards.
No Telegram client state lives here —
only strings and rich-text nodes.

The rate-limit badge helpers live here too: the pool-cooldown read, the
small red "limited" badge, and its fresh toast. They read the credential
pool through the published ``agent.credential_pool`` surface only, so the
badge never invents a limit the pool does not report.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from html import escape
from typing import Any, Callable

from plugins.platforms.telegram.mtproto_rich import input_rich_message, rich_button

logger = logging.getLogger(__name__)

_CODE_SPAN_RE = re.compile(r"`([^`]+)`")

def _page_footer(page: int, pages: int, total: int) -> str:
    """Consistent page/total footer for Telegram catalogue cards."""
    return f"Page {int(page) + 1} of {int(pages)} • total {int(total)}"

def _plain_rich_text(value: Any) -> str:
    """Flatten a native RichText node for locating a provider-status list item."""
    if isinstance(value, str):
        return value
    texts = getattr(value, "texts", None)
    if texts is not None:
        return "".join(_plain_rich_text(item) for item in texts)
    if hasattr(value, "text"):
        return _plain_rich_text(value.text)
    return ""

def _notice_segments(notice: str, limit: int = 240) -> list[tuple[str, bool]]:
    """Split a notice on `code` spans, truncated to ``limit`` plain chars.

    Backtick spans render monospace in both notice paths (TextFixed in
    blocks, <code> in HTML). A lone backtick — or one cut by truncation —
    stays literal text, and a span cut by the budget stays closed.
    """
    raw = str(notice or "").replace("\n", " ")
    segments: list[tuple[str, bool]] = []
    cursor = 0
    for match in _CODE_SPAN_RE.finditer(raw):
        if match.start() > cursor:
            segments.append((raw[cursor:match.start()], False))
        segments.append((match.group(1), True))
        cursor = match.end()
    if cursor < len(raw):
        segments.append((raw[cursor:], False))
    if not segments:
        return [("", False)]
    kept: list[tuple[str, bool]] = []
    remaining = limit
    for segment, is_code in segments:
        if remaining <= 0:
            break
        if len(segment) <= remaining:
            kept.append((segment, is_code))
            remaining -= len(segment)
        else:
            kept.append((segment[:remaining], is_code))
            remaining = 0
    if sum(len(segment) for segment, _ in segments) > limit and kept:
        text, is_code = kept[-1]
        kept[-1] = (text + "…", is_code)
    return kept

def _notice_insert_at(blocks: list[Any]) -> int:
    """Where the notice block goes: least important, below the divider
    and just above the page footer."""
    from telethon import types

    insert_at = len(blocks)
    if blocks and _plain_rich_text(blocks[-1]).startswith("Page "):
        insert_at -= 1
    return insert_at

def _credential_status(provider: dict[str, Any]) -> str:
    if provider.get("credential_load_error") and not provider.get("ready"):
        return "Status unavailable"
    return "Added" if provider.get("ready") else "Missing"

def _mask_credential_hint(value: Any) -> str:
    """Masked preview of one stored credential: first 3 + last 3 characters.

    Enough to tell two credentials apart (which one is expired, which still
    works) without ever exposing the secret itself. Too short to mask safely
    means no preview at all.
    """
    text = str(value or "").strip()
    if len(text) >= 7:
        return f"{text[:3]}…{text[-3:]}"
    if len(text) >= 4:
        return f"{text[:2]}…{text[-2:]}"
    return ""

def _credential_type_label(value: Any) -> str:
    raw = str(value or "credential").strip().casefold().replace("-", "_")
    return {
        "oauth": "OAuth",
        "api_key": "API key",
        "apikey": "API key",
        "device_code": "Device sign-in",
        "external_process": "Host sign-in",
    }.get(raw, raw.replace("_", " ").title()[:24] or "Credential")

def _is_free_model(model_id: Any) -> bool:
    """A model id is free when it carries a free marker: :free, -free or _free."""
    lowered = str(model_id or "").casefold()
    return any(marker in lowered for marker in (":free", "-free", "_free"))


def _model_display_label(model_id: Any, limit: int = 24) -> str:
    """Button label for a model id: vendor prefix dropped, distinguishing tail kept.

    "anthropic/claude-fable-5.2" -> "claude-fable-5.2", so siblings that share
    a vendor prefix stay distinguishable. Longer than `limit`: front-truncated
    so the version at the end stays visible. The full id stays in the
    callback payload — only the displayed label changes.
    """
    text = str(model_id or "").strip()
    if "/" in text:
        text = text.split("/", 1)[1]
    if len(text) <= limit:
        return text
    if limit <= 1:
        return "…"
    return "…" + text[-(limit - 1):]


def _model_display_label_full(model_id: Any, limit: int = 32) -> str:
    """Full model id truncated from the front, so the distinguishing tail stays visible.

    Used when two vendor-dropped labels collide on the same page: the vendor
    part is where the models differ, so the head is dropped and the tail —
    the vendor's distinguishing end plus the model name — is kept.
    """
    text = str(model_id or "").strip()
    if len(text) <= limit:
        return text
    if limit <= 1:
        return "…"
    return "…" + text[-(limit - 1):]


# ── Pool key-error ladder ─────────────────────────────────────────────
# One short word per failed key, most important first. Dead/expired
# outrank limited; a 429 alone is limited, never a key error.
_ERROR_RANK = {"key expired": 0, "key dead": 1, "bot check": 2, "403": 3, "401": 4}
_TERMINAL_REASONS = frozenset({
    "token_invalidated", "token_revoked", "invalid_token", "invalid_grant",
    "unauthorized_client", "refresh_token_reused", "credential_persist_failed",
})
_BOT_MARKERS = ("bot check", "bot-check", "bot_check", "cloudflare", "captcha",
                "challenge", "verify you are human", "are you a robot")


def _entry_field(entry: Any, name: str) -> Any:
    if isinstance(entry, dict):
        return entry.get(name)
    return getattr(entry, name, None)


def credential_error_label(entry: Any) -> str | None:
    """Short failure word for one pool entry, or None when it has not failed.

    Fits ``last_error_code`` / ``last_error_reason`` / ``last_status``:
    expired and dead are the most specific verdicts, a bot check beats the
    bare status code it arrived with, then 403, then 401. A healthy entry
    (``ok``) never carries a stale error word, and a bare 429 is the
    limited state, not a key error.
    """
    status = str(_entry_field(entry, "last_status")
                 or _entry_field(entry, "status") or "").strip().casefold()
    if status in {"ok", "ready", "active", ""}:
        return None
    reason = str(_entry_field(entry, "last_error_reason") or "").strip().casefold()
    message = str(_entry_field(entry, "last_error_message") or "").strip().casefold()
    code = _entry_field(entry, "last_error_code")
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = None
    if "expir" in reason:
        return "key expired"
    if status == "dead" or reason in _TERMINAL_REASONS:
        return "key dead"
    if any(marker in reason or marker in message for marker in _BOT_MARKERS):
        return "bot check"
    if code == 403 or "forbidden" in reason or "permission" in reason:
        return "403"
    if code == 401 or "unauthorized" in reason or "invalid_api_key" in reason \
            or "authentication" in reason:
        return "401"
    return None


def credential_error_kind(label: str) -> str:
    """Callback-safe kind for an error label ('key dead' -> 'key-dead')."""
    return str(label or "").strip().casefold().replace(" ", "-")


def _entry_hint(entry: Any) -> str:
    try:
        material = (
            str(_entry_field(entry, "refresh_token") or "")
            or str(_entry_field(entry, "runtime_api_key") or "")
            or str(_entry_field(entry, "access_token") or "")
        )
    except Exception:
        logger.debug("credential hint unavailable for pool entry", exc_info=True)
        return ""
    return _mask_credential_hint(material)


def provider_key_errors(slug: str) -> list[dict[str, str]]:
    """Distinct key errors in a provider's pool, most important first.

    Each item is ``{"label", "kind", "hint"}`` — the masked hint names the
    failed key without exposing it. Any failure reading the pool fails
    open to no errors (no badge, never a crash).
    """
    slug = (slug or "").strip().lower()
    if not slug:
        return []
    try:
        from agent.credential_pool import load_pool

        entries = load_pool(slug).entries()
    except Exception:
        logger.debug("key-error pool read failed for %s", slug, exc_info=True)
        return []
    errors: dict[str, dict[str, str]] = {}
    for entry in entries:
        label = credential_error_label(entry)
        if label is None or label in errors:
            continue
        errors[label] = {
            "label": label,
            "kind": credential_error_kind(label),
            "hint": _entry_hint(entry),
        }
    return sorted(errors.values(), key=lambda item: _ERROR_RANK.get(item["label"], 99))


def _key_error_badges(slug: str) -> list[tuple[str, str, str]]:
    """Red badge tuples for every distinct key error, most important first."""
    badges = []
    for error in provider_key_errors(slug):
        callback = f"badge:key-error:{error['kind']}:{slug}"
        if len(callback.encode("utf-8")) > 64:
            callback = f"badge:key-error:{error['kind']}"
        badges.append((error["label"], callback, "danger"))
    return badges


_KEY_ERROR_TOASTS = {
    "key expired": "This key has expired. Add a new key, or switch to another key in Credentials.",
    "key dead": "This key is dead and will not work again. Add a new key, or switch to another key in Credentials.",
    "bot check": "The provider answered with a bot check, so this key could not be used. Try again later, or switch key in Credentials.",
    "403": "The provider refused this key (403). Check the key has access, or switch key in Credentials.",
    "401": "The provider rejected this key (401). Check the key, or switch key in Credentials.",
}


def key_error_toast_text(label: str, hint: str = "") -> str:
    """Plain toast explaining one key-error badge."""
    text = _KEY_ERROR_TOASTS.get(
        str(label or "").strip().casefold(),
        "This key failed. Add a new key, or switch to another key in Credentials.",
    )
    if hint:
        text = f"Key {hint}: {text[0].lower()}{text[1:]}"
    return text


def key_error_provider_toast(slug: str, kind: str = "") -> str | None:
    """Fresh toast for a key-error badge tap, or None when it has cleared.

    ``kind`` narrows to the tapped badge's error; without it the most
    important current error answers.
    """
    errors = provider_key_errors(slug)
    if kind:
        errors = [e for e in errors if e["kind"] == kind] or errors
    if not errors:
        return None
    error = errors[0]
    return key_error_toast_text(error["label"], error["hint"])


def _provider_status_button(provider: dict, state_id: int, label: str | None = None,
                            *, available: bool | None = None) -> Any:
    """Return an actionable native RichMessage status pill."""
    from telethon import types

    status = label or _credential_status(provider)
    lowered = status.casefold()
    style = (types.RichButtonStyle(bg_success=True) if status == "Added" else
             types.RichButtonStyle(bg_danger=True)
             if lowered in {"missing", "dead", "expired", "401", "403",
                            "key dead", "key expired", "limited", "issue"}
             or lowered.startswith("limited") else
             types.RichButtonStyle(link=True))
    return types.TextButton(
        text=types.TextPlain(text=status),
        type=types.InlineButtonTypeCallback(data=f"pv:{int(state_id)}:credential-status".encode()),
        style=style,
    )


def _provider_detail_rich_message(markdown: str, provider: dict, state_id: int,
                                  credential_count: int) -> Any:
    """Render status as plain RichMessage text; actionable controls stay in the callback keyboard."""
    from telethon import types

    rich = input_rich_message(markdown, rich_format="blocks")
    if not isinstance(rich, types.InputRichMessage):
        raise ValueError("Provider detail status controls require native rich-message blocks")
    credential_status = _credential_status(provider)
    inventory_available = not bool(provider.get("credential_load_error"))
    if inventory_available:
        inventory = f"{credential_count} cred" if credential_count == 1 else f"{credential_count} creds"
    else:
        inventory = "Inventory unavailable"
    status_text = types.TextConcat(texts=[
        types.TextBold(text=types.TextPlain(text="Credential status: ")),
        _provider_status_button(provider, state_id, credential_status),
        types.TextPlain(text=f" · {inventory}"),
    ])
    if not provider.get("enabled", True):
        status_text.texts.append(types.TextPlain(text=" · Disabled in profile configuration"))

    # The heading carries ALL badges, unlimited: every key error (most
    # important first), then limited, then the credential status. The
    # list row shows only the most important one; here nothing is hidden.
    slug = str(provider.get("slug") or "")
    heading_badges = []
    for label, callback, _style in _key_error_badges(slug):
        heading_badges.append(types.TextButton(
            text=types.TextPlain(text=label),
            type=types.InlineButtonTypeCallback(data=callback.encode()),
            style=types.RichButtonStyle(bg_danger=True),
        ))
    badge = _limited_badge(slug)
    if badge is not None:
        label, callback, _style = badge
        heading_badges.append(types.TextButton(
            text=types.TextPlain(text=label),
            type=types.InlineButtonTypeCallback(data=callback.encode()),
            style=types.RichButtonStyle(bg_danger=True),
        ))
    health_verdict = str(provider.get("health_verdict") or "").casefold()
    health_label = str(provider.get("health_label") or "").strip()
    if health_verdict and health_label:
        health_callback = {
            "ok": "badge:enabled", "dead": "badge:key-error:key-dead",
            "expired": "badge:key-error:key-expired",
            "review": "badge:pending", "issue": "badge:failed",
            "limited": "badge:limited",
        }.get(health_verdict, "badge:failed")
        heading_badges.append(types.TextButton(
            text=types.TextPlain(text=health_label),
            type=types.InlineButtonTypeCallback(data=health_callback.encode()),
            style=(types.RichButtonStyle(bg_success=True)
                   if health_verdict == "ok"
                   else types.RichButtonStyle(bg_danger=True)),
        ))
    # The heading badge follows the key state: with a 401/dead/limited/health
    # badge present, "Added" does not ride the heading beside it (the
    # Credential status bullet below still states it).
    if not heading_badges:
        heading_badges.append(
            _provider_status_button(provider, state_id, credential_status))
    for block in rich.blocks:
        if isinstance(block, types.PageBlockHeading1):
            text = block.text
            texts = list(text.texts) if isinstance(text, types.TextConcat) else [text]
            for button in heading_badges:
                texts.append(types.TextPlain(text=" "))
                texts.append(button)
            block.text = types.TextConcat(texts=texts)
            break
    else:
        # No heading to hang them on: the Credential status line carries
        # the error/limited badges (status already sits on that line).
        for button in heading_badges[:-1]:
            status_text.texts.append(types.TextPlain(text=" · "))
            status_text.texts.append(button)

    for block_index, block in enumerate(rich.blocks):
        if not isinstance(block, types.PageBlockList):
            continue
        items = list(block.items)
        for item_index, item in enumerate(items):
            if (isinstance(item, types.PageListItemText)
                    and _plain_rich_text(item.text).startswith("Credential status:")):
                items[item_index] = types.PageListItemText(
                    text=status_text,
                    checkbox=getattr(item, "checkbox", None),
                    checked=getattr(item, "checked", None),
                )
                rich.blocks[block_index] = types.PageBlockList(items=items)
                return rich
    raise ValueError("Provider detail status line was not found in its rich-message list")


def _parse_reset(value: Any) -> float | None:
    """Epoch seconds from a pool reset/hit stamp (epoch float or ISO string)."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def provider_cooldown_state(slug: str) -> dict[str, Any] | None:
    """Rate-limit state for a provider's whole credential pool, or None when usable.

    A provider is limited only when it holds at least one usable credential
    and EVERY usable credential is exhausted (``last_status == "exhausted"``)
    with its cooldown still binding. Dead credentials never route, so they
    do not mask the limit (the detail heading shows both badges). One
    healthy credential means the pool still routes, so the
    provider is not limited. A credential whose cooldown has elapsed is ready
    to retry and counts as healthy. Per-model cooldowns do not limit a
    provider: the other models on the same credential still serve.

    "Still binding" is the pool's own cooldown decision
    (``_exhausted_until``): the provider-supplied absolute reset when
    present, else ``last_status_at`` + the pool's TTL for the failure. So a
    cooldown with no reset time still expires on its own instead of showing
    "limited" forever. The DISPLAYED reset stays provider-supplied only:
    ``reset_at`` is the earliest known absolute reset among the exhausted
    credentials — the moment the first credential frees up — or None when
    the provider gave no reset time, so an unknown reset is never guessed.

    Returns ``{"reset_at": <epoch|None>, "hit_at": <epoch|None>}`` when limited:
    ``hit_at`` is the earliest exhaustion stamp.

    Any failure reading the pool fails open to None (no badge, never a crash).
    """
    from agent.credential_pool import (
        STATUS_DEAD, STATUS_EXHAUSTED, _exhausted_until, load_pool,
    )

    slug = (slug or "").strip().lower()
    if not slug:
        return None
    try:
        entries = load_pool(slug).entries()
    except Exception:
        return None
    if not entries:
        return None
    now = time.time()
    sole_credential = (
        sum(1 for e in entries if str(getattr(e, "last_status", "") or "") != STATUS_DEAD) <= 1
    )
    usable = [
        entry for entry in entries
        if str(getattr(entry, "last_status", "") or "") != STATUS_DEAD
    ]
    if not usable:
        return None
    resets: list[float] = []
    hits: list[float] = []
    for entry in usable:
        if str(getattr(entry, "last_status", "") or "") != STATUS_EXHAUSTED:
            return None
        try:
            until = _exhausted_until(entry, sole_credential=sole_credential)
        except Exception:
            logger.debug("cooldown expiry unreadable; treating as binding",
                         exc_info=True)
            until = None
        if until is not None and until <= now:
            return None
        reset_at = _parse_reset(getattr(entry, "last_error_reset_at", None))
        if reset_at is not None:
            resets.append(reset_at)
        hit_at = _parse_reset(getattr(entry, "last_status_at", None))
        if hit_at is not None:
            hits.append(hit_at)
    return {"reset_at": min(resets) if resets else None,
            "hit_at": min(hits) if hits else None}


def _short_wait(seconds: float) -> str:
    """Ceilinged short wait: 300 -> '5m', 3600 -> '1h', 3720 -> '1h 2m'."""
    total_minutes = max(0, -(-int(seconds) // 60))
    if total_minutes < 60:
        return f"{total_minutes}m"
    hours, minutes = divmod(total_minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if hours else f"{days}d"


def _short_ago(seconds: float) -> str:
    """Floored elapsed time: 30 -> 'just now', 3600 -> '1h ago', 3660 -> '1h 1m ago'."""
    total_minutes = max(0, int(seconds) // 60)
    if total_minutes == 0:
        return "just now"
    if total_minutes < 60:
        return f"{total_minutes}m ago"
    hours, minutes = divmod(total_minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m ago" if minutes else f"{hours}h ago"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h ago" if hours else f"{days}d ago"


def _limited_badge(slug: str) -> tuple[str, str, str] | None:
    """The small red 'limited' badge for a rate-limited provider, or None.

    Label carries the remaining wait when the reset is known ('limited · 5m');
    otherwise just 'limited'. The callback value carries the slug so the tap
    can answer a fresh toast; a slug too long for Telegram's 64-byte callback
    limit falls back to the bare kind (static toast).
    """
    state = provider_cooldown_state(slug)
    if state is None:
        return None
    label = "limited"
    reset_at = state.get("reset_at")
    if reset_at:
        label = f"limited · {_short_wait(float(reset_at) - time.time())}"
    callback = f"badge:limited:{slug}"
    if len(callback.encode("utf-8")) > 64:
        callback = "badge:limited"
    return (label, callback, "danger")


def limited_provider_toast(slug: str) -> str | None:
    """Fresh toast for a limited-provider badge tap, or None for the static one.

    Computed on tap so the reset wait never goes stale: names when the limit
    was hit and when it lifts, both as relative durations (no timezone).
    None when the provider is no longer limited or its state cannot be read.
    """
    state = provider_cooldown_state(slug)
    if state is None:
        return None
    now = time.time()
    hit_at = state.get("hit_at")
    reset_at = state.get("reset_at")
    if hit_at and reset_at:
        return (f"Rate limit hit {_short_ago(now - float(hit_at))} · "
                f"resets in {_short_wait(float(reset_at) - now)}.")
    if reset_at:
        return f"Rate-limited · resets in {_short_wait(float(reset_at) - now)}."
    if hit_at:
        return f"Rate limit hit {_short_ago(now - float(hit_at))} · reset time unknown."
    return None
def _provider_button_label(item: dict, selected: bool = False) -> str:
    marker = "Current · " if item.get("is_current") else ("Selected · " if selected else "")
    status = _credential_status(item)
    # No Added/Missing emoji glyphs (owner: later, not now).
    return (f"{marker}{item['name'][:20]} · {item['total_models'] or len(item['models'])}"
            f" · {status}")


def _model_capabilities_text(provider: str, model: str) -> str:
    """One compact line for a model: capabilities + context window, or "".

    Cached models.dev data only (``allow_network=False``) — never a live
    fetch for a card render. An unknown model yields "" so the line is
    simply omitted instead of showing a placeholder.
    """
    from agent.models_dev import get_model_info

    try:
        info = get_model_info(str(provider or ""), str(model or ""), allow_network=False)
    except Exception:
        # A broken registry must never break the card render: log it and
        # omit the line instead of showing a placeholder.
        logger.exception("Could not read model capabilities for %s/%s", provider, model)
        return ""
    if info is None:
        return ""
    parts = [info.format_capabilities()]
    context = info.format_context_window()
    if context:
        parts.append(f"{context} context")
    return " · ".join(parts)


def _current_route_buttons(
    short: Callable[[Any, int], str], state: dict,
) -> tuple[str, str]:
    """Current-route values as rich copy buttons: the provider (full slug)
    and the model — copying text has no regular-button equivalent."""
    provider = short(state["current_provider"], 48) or "unknown"
    model = short(state["current_model"], 72) or "unknown"
    full_provider = str(state["current_provider"] or "unknown")
    if full_provider and len(full_provider) <= 256:
        provider_button = rich_button(provider, kind="copy", value=full_provider, style="success")
    else:
        provider_button = f"<b>{escape(provider)}</b>"
    full_model = str(state["current_model"] or "unknown")
    if full_model and len(full_model) <= 256:
        model_button = rich_button(model, kind="copy", value=full_model, style="success")
    else:
        model_button = f"<b>{escape(model)}</b>"
    return provider_button, model_button


def _setup_recipe(
    supports_oauth: Callable[[dict], bool],
    supports_api_key: Callable[[dict], bool],
    provider: dict,
) -> tuple[str, list[str]]:
    """Provider-specific setup description, paired with concrete buttons in the UI."""
    slug = str(provider.get("slug") or "").strip()
    auth_type = str(provider.get("auth_type") or "api_key").casefold()
    if slug == "custom":
        return "Custom OpenAI-compatible endpoint", [
            "Create a named endpoint by entering its URL and optional key; Hermes fetches the live model list for selection.",
            "API keys are saved to Hermes' credential pool, not config.yaml.",
        ]
    if auth_type == "virtual" or slug == "moa":
        return "Virtual routing mode", [
            "No credential is required. Select a configured provider and model first.",
        ]
    if slug == "lmstudio":
        return "Local LM Studio server", [
            "Start the LM Studio local server; Hermes uses its local model catalog.",
            "An API key is optional and the endpoint URL belongs in provider configuration.",
        ]
    if slug == "actual":
        return "Actual hosted relay or local daemon", [
            "Hosted relay uses ACTUAL_API_KEY; local daemons may not require a key.",
            "Use the secure key button here; endpoint settings remain profile configuration.",
        ]
    if auth_type == "aws_sdk":
        return "AWS Bedrock credential chain", [
            "Hermes uses the host's AWS profile, environment credentials or attached role; no key is pasted here.",
            "This card can show local presence but does not run a billable model request.",
        ]
    if auth_type == "vertex":
        return "Google Vertex AI / ADC", [
            "Hermes uses Application Default Credentials and the project/region configured on the host.",
            "This card does not request or expose a service-account key.",
        ]
    if auth_type == "external_process":
        return "Local ACP process", [
            "Hermes launches the provider's local ACP process; this card reports setup state without exposing its credentials.",
        ]
    if slug == "copilot":
        return "GitHub Copilot sign-in or token", [
            "Use an existing GitHub CLI/Copilot login on the Hermes host or add a token using the secure key prompt.",
        ]
    if slug == "qwen-oauth":
        return "Import Qwen Code login", [
            "Hermes can import a Qwen Code login already present on this host; it does not implement a separate Qwen browser flow.",
        ]
    if supports_oauth(provider):
        text = "Start the provider's existing Hermes OAuth/device flow here; approval returns directly to this private chat."
        if supports_api_key(provider):
            text += " An API key may also be added as a separate credential."
        return "Hermes OAuth / device sign-in", [text]
    if supports_api_key(provider):
        instructions = ["Add or rotate an API key here; Hermes stores it in the profile's secure auth credential pool."]
        if provider.get("base_url_env_var"):
            instructions.append(f"Optional endpoint override: `{provider['base_url_env_var']}` is profile configuration, not a secret.")
        return "API key", instructions
    return "Host-native credentials", [
        "This provider uses the host's configured credential chain. Hermes does not expose a safe manual token-add route for it.",
    ]


def _catalog_freshness_text(provider: dict) -> str | None:
    """Freshness line for a provider detail page, or None when nothing is known.

    The refresh is what makes the list fresh: show when the cached list was
    last written ("Updated 2h ago"), and no line at all when no timestamp is
    known — never an unverifiable freshness claim.
    """
    if provider.get("catalog_refreshed"):
        return "Live refresh completed"
    if provider.get("catalog_status") == "unavailable":
        return "No local catalog available; live refresh may be needed"
    if provider.get("catalog_status") == "not_configured":
        return "Provider not configured"
    updated_at = provider.get("catalog_updated_at")
    if isinstance(updated_at, (int, float)) and not isinstance(updated_at, bool):
        return f"Updated {_short_ago(time.time() - float(updated_at))}"
    return None


def _route_text(model: Any, provider_slug: Any) -> str:
    """``model ● provider``; the ``custom:`` prefix shows only for customs."""
    slug = str(provider_slug or "").strip()
    return f"{model} ● {slug}"


def _models_catalog_lines(
    short: Callable[[Any, int], str],
    profile_default_route: Callable[[dict], str],
    state: dict, provider: dict, models: list,
    filtered_indices: list, query: str, live_search: bool, no_models: str,
    model_filter_label: str = "",
) -> list[str]:
    """Catalog text for the per-provider models card.

    Total only (no entries/matching), a Free bullet count, no freshness and
    no green-marks line. Current setup reads ``model ● provider``; a small
    divider sits above the catalog facts and a big divider below them.
    """
    free_count = sum(1 for index in filtered_indices if _is_free_model(models[index]))
    total = len(models) if live_search else max(
        int(provider.get('total_models') or 0),
        int(provider.get('endpoint_total') or 0), len(models))
    content_lines = [
        f"# Models · {short(provider['name'], 64)}",
        "Tap a model to make it the default route.",
        "---",
        f"- **Total:** **{total}**"
        + (f" ({len(models)} chat)" if total > len(models) else ""),
        f"- **Free:** **{free_count}**",
        *( [f"- Search: {short(query, 60)}"] if query else [] ),
        *( [f"- Filter: {model_filter_label}"] if model_filter_label else [] ),
        *( ["- Source: Live pool"] if live_search else [] ),
        "## Current setup",
        "- **Current route:** "
        f"**`{short(state['current_model'] or 'unknown', 160)}`**"
        f" ● **`{short(state['current_provider'], 64)}`**",
        "- **Profile-wide default:** "
        + " ● ".join(f"**`{part.strip()}`**"
                     for part in profile_default_route(state).split("●")),
    ]
    capabilities = _model_capabilities_text(
        str(state.get("current_provider") or ""),
        str(state.get("current_model") or ""),
    )
    if capabilities:
        content_lines.append(f"- Capabilities: {capabilities}")
    content_lines.append("---")  # big divider below catalog
    if no_models:
        content_lines.append(no_models)
    return content_lines

def _custom_steps_html(short: Callable[[Any, int], str], data: dict,
                       step: str) -> str:
    """Three step dropdowns: current open with waiting badge, rest closed."""
    steps = [
        ("name", "Step 1 of 3 — name", data.get("name"),
         "Send the provider name in your next direct message."),
        ("url", "Step 2 of 3 — base URL", data.get("base_url"),
         "Send the base URL in your next direct message."),
        ("key", "Step 3 of 3 — API key", None,
         "Send the API key in your next direct message."),
    ]
    parts = []
    for key, label, value, detail in steps:
        current = key == step
        summary = escape(label, quote=False)
        if value and not current:
            summary += f" · {escape(short(value, 64), quote=False)}"
        if current:
            summary += " " + rich_button("waiting", kind="disabled")
        open_attr = " open" if current else ""
        parts.append(
            f"<details{open_attr}><summary>{summary}</summary>"
            f"<p>{escape(detail, quote=False)}</p></details>")
    return "\n".join(parts)


def _custom_form_card(short: Callable[[Any, int], str], state: dict,
                      state_id: int) -> tuple[str, list]:
    """Custom-endpoint form card: dropdown steps, existing-provider offer."""
    data = state.get("custom_form") or {}
    step = str(state.get("custom_step") or "name")
    if step not in {"name", "url", "key"}:
        step = "key"
    existing = state.get("custom_existing") or {}
    lines = ["<h1>Custom endpoint</h1>"]
    if existing.get("name"):
        step_label = {"name": "Step 1 of 3 — name",
                      "url": "Step 2 of 3 — base URL",
                      "key": "Step 3 of 3 — API key"}[step]
        lines.append(f"<p><b>{escape(step_label, quote=False)}</b></p>")
        lines.append(
            f"<p><b>{escape(short(existing['name'], 64), quote=False)} "
            "already exists.</b></p>")
        lines.append(
            "<p>Press Proceed with key to add a key to it, or send the "
            "next step to keep creating a custom endpoint.</p>")
    else:
        lines.append(_custom_steps_html(short, data, step))
    rows = []
    if existing.get("slug"):
        rows.append([("Proceed with key",
                      f"pv:{state_id}:custom-existing-key", "success")])
    rows.append([("Cancel", f"pv:{state_id}:cancel-input", "danger")])
    return "\n".join(lines), rows


def _collect_custom_key_card(short: Callable[[Any, int], str], state: dict,
                             state_id: int) -> tuple[str, list]:
    """Collect-custom-key card: same dropdown design inside the add flow."""
    existing = state.get("custom_existing") or {}
    step = str(state.get("custom_step") or "")
    if step == "existing-key" and existing.get("name"):
        name = escape(short(existing["name"], 64), quote=False)
        return (
            f"<h1>Add key · {name}</h1>"
            f"<p>{name} already exists. Send the API key in your next "
            "direct message; it will be added to that provider.</p>"
        ), [[("Cancel", f"pv:{state_id}:cancel-input", "danger")]]
    if state.get("custom_flow"):
        return _custom_form_card(short, state, state_id)
    name = escape(short((state.get("custom_form") or {}).get("name"), 64),
                  quote=False)
    lines = [f"<h1>Add key · {name}</h1>"]
    if existing.get("name"):
        lines.append(
            f"<p><b>{escape(short(existing['name'], 64), quote=False)} "
            "already exists.</b></p>")
        lines.append(
            "<p>Press Proceed with key to add a key to it, or send the "
            "API key to keep creating a custom endpoint.</p>")
    lines.append("<p>Send the API key in your next direct message.</p>")
    rows = []
    if existing.get("slug"):
        rows.append([("Proceed with key",
                      f"pv:{state_id}:custom-existing-key", "success")])
    rows.append([("Cancel", f"pv:{state_id}:cancel-input", "danger")])
    return "\n".join(lines), rows


def _switch_key_rows(state_id: int, is_owner: bool, credentials: list) -> list:
    """Manual-rotation row (promote the next key to primary): owner with 2+ keys."""
    if is_owner and len(credentials) > 1:
        return [[("Switch key", f"pv:{state_id}:switch-key", "primary")]]
    return []
