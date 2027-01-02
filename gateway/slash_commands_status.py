"""Read-only gateway introspection commands: /status, /context, /usage, /agents, /insights, /topup.
Bound onto ``GatewayRunner`` through ``GatewaySlashCommandsMixin``."""

from __future__ import annotations

import logging
import asyncio
import enum
import hashlib
import html
import os
import re
import time
from typing import TYPE_CHECKING, Any

from agent.account_usage import fetch_account_usage, render_account_usage_lines
from agent.i18n import t
from gateway.agents_listing import agents_reply
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session_info_reads import (
    current_pinned_session_entry, read_session_entry, read_session_key, transcript_estimate as _transcript_estimate,
)
from gateway.slash_access import is_private_chat, policy_for_runner_source
from gateway.session_transcript import TranscriptReadError
from hermes_cli.status_report import STATUS_STAMP, build_status_fields
from persistence.core.errors import FenceStale

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from gateway.session import SessionSource

# Log-record parity with gateway/run.py and the origin module.
logger = logging.getLogger("gateway.run")

_LIST_CAP = 12  # /agents shows at most this many rows per section

# Pictographic emoji (same ranges ``lines_to_rich_html`` strips at render time, plus
# the U+2139 info mark) at the START of a line the reformat turns into a list item or heading:
# the bot's own icon prefix goes, text after the label keeps its characters
# (user-supplied text included).
_LEADING_EMOJI_RE = re.compile(
    r"^(?:[\U0001F000-\U0001FAFF\u2300-\u23FF\u2B00-\u2BFF\u26A0\u274C\u2705\u2139\uFE0F\u200D]+ ?)+"
)


def _strip_leading_emoji(line: str) -> str:
    """Drop a bot icon prefix (compress, chart, warning icons) from one reply line."""
    return _LEADING_EMOJI_RE.sub("", str(line).strip(), count=1)


def _as_items(lines) -> list[str]:
    """``- `` list items from translated reply lines, without their icon prefixes."""
    items = []
    for line in lines:
        text = _strip_leading_emoji(line)
        if text:
            items.append(f"- {text}")
    return items


def _plain_heading(line: str, level: int = 2) -> str:
    """``# ``/``## `` heading from a translated bold title line (``**Session Token Usage**``)."""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", _strip_leading_emoji(line))
    text = re.sub(r"_([^_]+)_", r"\1", text).strip()
    return f"{'#' * level} {text}" if text else line


def _recorded_wait(admissions, session_id: str):
    """The first recorded network wait among the conversation's started or unknown admissions, else ``None``."""
    for record in admissions.list(session_id=session_id):
        if record.status in ("started", "unknown"):
            wait = admissions.wait(admission_id=record.admission_id)
            if wait is not None:
                return wait
    return None


def _clean_str(value: Any) -> str:
    """Strip and return a non-empty string value, or empty string."""
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _telegram_status_tables(lines: list[str], platforms: list[str]) -> str:
    """Render real HTML tables, which Telegram Rich Messages can display."""
    header = lines[0] if lines else "Hermes Gateway Status"
    details: list[tuple[str, str]] = []
    notes: list[str] = []
    for line in lines[2:]:
        if not line.strip():
            continue
        if line.startswith("**") and ":**" in line:
            label, value = line[2:].split(":**", 1)
            if label.strip().casefold() != "connected platforms":
                value = value.strip()
                if " _(" in value and value.endswith("_"):
                    value, note = value.rsplit(" _(", 1)
                    if note.endswith(")_"):
                        notes.append(note[:-2])
                details.append((label.strip(), value))
        else:
            notes.append(line.strip())
    def inline_markup(value: Any) -> str:
        safe = html.escape(str(value).replace("\n", " "), quote=False)
        safe = re.sub(r"`([^`]+)`", r"<code>\1</code>", safe)
        return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", safe)

    result = [f"<h3>{inline_markup(header)}</h3>", "<h4>Session details</h4>",
              "<table><thead><tr><th>Detail</th><th>Value</th></tr></thead><tbody>"]
    result.extend(f"<tr><td>{inline_markup(label)}</td><td>{inline_markup(value)}</td></tr>"
                  for label, value in details)
    result.extend(["</tbody></table>", "<h4>Connected Platforms</h4>",
                   "<table><thead><tr><th>Platform</th><th>State</th></tr></thead><tbody>"])
    result.extend(f"<tr><td>{inline_markup(platform)}</td><td>Connected</td></tr>"
                  for platform in sorted(set(platforms)))
    result.append("</tbody></table>")
    if notes:
        result.extend(f"<p>{inline_markup(note)}</p>" for note in notes)
    return "\n".join(result)


def _int_value(value: Any) -> int:
    """Safely coerce to int."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _n(obj, attr: str):
    return getattr(obj, attr, 0) or 0


def _fmt(n) -> str:
    return f"{n:,}"


def _pct(used, total) -> float:  # clamped occupancy percentage; 0 for an unknown window
    return min(100, used / total * 100) if total else 0


def _lookup_failure_reply(result) -> str | None:
    """The one /billing verdict for a billing lookup (credits view or subscription state): an outage →
    retry, a refused/missing credential → sign in again, else None (render the result). ``None`` is a
    crash inside the lookup, which is not a logout."""
    from hermes_cli.nous_billing import BillingLookupFailure
    if result is None or result.failure is BillingLookupFailure.RETRYABLE:
        return t("gateway.topup.billing_unreachable")
    return None if result.logged_in else t("gateway.credits.not_logged_in")


async def _quiet(call, default=None):
    """Await ``call()`` fail-open: any exception (sync or in the awaitable) yields *default*."""
    try:
        return await call()
    except Exception:
        return default


# English source for the transcript-read-failure reply; callers render ``history_unreadable()``
# (``gateway.shared.history_unreadable``) so the active language applies.
HISTORY_UNREADABLE = ("I can't read this conversation's history right now (your earlier messages "
                      "exist but cannot be loaded). Run `hermes doctor --fix` on the host, or use /new "
                      "to start fresh.")


def history_unreadable() -> str:
    return t("gateway.shared.history_unreadable")


def _quiet_sync(call, default=None):
    """Sync twin of ``_quiet``."""
    try:
        return call()
    except Exception:
        return default


class _AccountView(enum.Enum):
    """How much account detail a reply may carry under ``privacy.private_account_usage``."""

    OPEN = "open"            # setting off: everything, as before
    OWNER = "owner"          # setting on, owner's private chat: everything, missing data said so
    WITHHELD = "withheld"    # setting on, anywhere else: session stats only plus a DM invite


# The session-row fields /status reads: the route fallback (whose endpoint names the entry), the token
# total and the title.
_STATUS_ROW_FIELDS = ("model", "billing_provider", "billing_base_url", "title", "input_tokens", "output_tokens",
                      "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")


def _live_snapshot(agent):
    """The resident agent's ``ContextSnapshot`` (``None`` without an engine, or for a starting run's
    sentinel). Fail-open: a read that raises leaves the command on its stored/resolver fallbacks."""
    from gateway.run import _AGENT_PENDING_SENTINEL
    if agent is None or agent is _AGENT_PENDING_SENTINEL:
        return None
    from agent.compaction.ui.display import context_snapshot
    return _quiet_sync(lambda: context_snapshot(agent))


def _snapshot_used(snapshot, session_entry) -> int:
    """The occupancy a context line shows: the live snapshot's reading, else the SessionStore's last
    prompt size. A snapshot awaiting the first reading after a compaction answers 0 outright: the stored
    figure priced the same pre-compaction prompt, so falling back to it would show the stale size."""
    if snapshot is not None and (snapshot.prompt_tokens > 0 or snapshot.awaiting_real_usage):
        return snapshot.used_tokens
    return max(0, _int_value(getattr(session_entry, "last_prompt_tokens", 0)))


def _snapshot_mark(snapshot) -> str:
    """``~`` when the figure is a local estimate rather than the provider's reading."""
    return "~" if snapshot is not None and snapshot.prompt_tokens > 0 and snapshot.estimated else ""


def _route_usage_row(usage) -> dict:
    """A ``RouteUsage`` as the persisted-route dict /status and /usage read."""
    return {"model": usage.route.model, "billing_provider": usage.route.billing_provider,
            "billing_base_url": usage.route.billing_base_url, "billing_mode": usage.route.billing_mode,
            "api_call_count": usage.api_call_count}


def _route_identity(provider, requested, base_url, model: str) -> str:
    """A route's configured identity, not its billing class: a bare ``custom`` names the
    ``custom:<name>`` entry serving this endpoint/model, exactly as ``/model`` reports it (#179686).
    Any other provider already is its own identity. Fail-open: a lookup error keeps *provider*."""
    name = _clean_str(provider)
    if name.lower() != "custom":
        return name
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.runtime_provider_custom import routed_custom_identity, session_provider_identity
    try:
        identity = session_provider_identity(name, requested, base_url, model) or name
        if _clean_str(base_url) and model and identity != _clean_str(requested):
            # Several named entries can share one relay URL: the model names the one serving it.
            return routed_custom_identity(base_url, model) or identity
        return identity
    except ConfigBackendUnavailable:  # a SystemExit: a config backend outage must not stop /status
        return name
    except Exception:  # health: allow BLE001 -- /status is fail-open; the raw provider stays
        return name


def _status_model_route(
    status_agent, active_override: dict, persisted_route: dict, session_row: dict, session_entry, snapshot=None
):
    """``(model, provider, context_used, context_total, route)`` for /status.

    Order: live/cached agent route -> active session override -> persisted recent route ->
    SessionDB row -> gateway config (only loaded when something is still missing). ``route`` carries
    the ``provider`` / ``base_url`` / ``api_key`` of the winning source only, so a later context-window
    lookup queries the endpoint that serves the displayed model (never a losing route's endpoint);
    a winner without a ``base_url`` leaves the lookup on the default runtime route. The context
    figures come from *snapshot* (the agent's ``ContextSnapshot``), else the SessionStore entry.
    The displayed provider is the route's identity (``custom:<name>``), resolved once for the winner;
    ``route`` keeps the raw provider the runtime reported, which the context-window lookup compares
    against config.
    """
    from gateway.run import _AGENT_PENDING_SENTINEL, _load_gateway_config, _resolve_gateway_model
    routes: list[tuple[str, str, dict, tuple[str, str, str]]] = []
    if status_agent is not None and status_agent is not _AGENT_PENDING_SENTINEL:
        agent_model = _clean_str(getattr(status_agent, "model", ""))
        routes.append((agent_model, _clean_str(getattr(status_agent, "provider", "")),
                       {"base_url": _clean_str(getattr(status_agent, "base_url", "")),
                        "api_key": _clean_str(getattr(status_agent, "api_key", ""))},
                       (_clean_str(getattr(status_agent, "requested_provider", "")),
                        _clean_str(getattr(status_agent, "base_url", "")), agent_model)))
    context_total = snapshot.context_window if snapshot is not None else 0
    override_model = _clean_str(active_override.get("model"))
    routes.append((override_model, _clean_str(active_override.get("provider")),
                   {"base_url": _clean_str(active_override.get("base_url")),
                    "api_key": _clean_str(active_override.get("api_key"))},
                   (_clean_str(active_override.get("requested_provider")),
                    _clean_str(active_override.get("base_url")), override_model)))
    persisted_model = _clean_str(persisted_route.get("model"))
    routes.append((persisted_model, _clean_str(persisted_route.get("billing_provider")), {},
                   ("", _clean_str(persisted_route.get("billing_base_url")), persisted_model)))
    row_model = _clean_str(session_row.get("model"))
    row_route = (row_model, _clean_str(session_row.get("billing_provider")), {},
                 ("", _clean_str(session_row.get("billing_base_url")), row_model))
    # First fully-resolved (model AND provider) route wins; the SessionDB row is used even if partial.
    model_name, raw_provider, route, identity = next((r for r in routes if r[0] and r[1]), row_route)
    provider_name = _route_identity(raw_provider, *identity)
    context_used = _snapshot_used(snapshot, session_entry)
    user_config: dict[str, Any] = {}
    if not model_name or not provider_name:
        user_config = _quiet_sync(_load_gateway_config, {})
    model_cfg = user_config.get("model", {}) if isinstance(user_config, dict) else {}
    model_cfg = model_cfg if isinstance(model_cfg, dict) else {}
    model_name = model_name or _resolve_gateway_model(user_config)
    if not provider_name:
        raw_provider = _clean_str(model_cfg.get("provider"))
        provider_name = _route_identity(raw_provider, "", model_cfg.get("base_url"), model_name)
    # No raw ``model.context_length`` pin here: the resolver applies it only while the displayed
    # route still matches the configured one (a session /model switch must not inherit it).
    return model_name, provider_name, context_used, context_total, {"provider": raw_provider, **route}


def _routes_for_default(default_route: tuple[str, str, str], persisted_route: dict, session_row: dict):
    """``(persisted_route, session_row)`` with any recorded route that disagrees with the chat's
    default ``(model, provider, base_url)`` replaced by that default (#130572). A recorded route
    agrees when the model matches and so does the provider (when the default names one) — and, for a
    bare ``custom``, the endpoint too: every unnamed endpoint reports that same provider string, so
    only the URL tells two of them apart."""
    model, provider, base_url = default_route
    if not model:
        return persisted_route, session_row
    from hermes_cli.route_identity import normalize_route_base_url
    endpoint = normalize_route_base_url(base_url)

    def _agrees(row_model, row_provider, row_base_url) -> bool:
        if _clean_str(row_model) != model or (provider and _clean_str(row_provider) != provider):
            return False
        return provider != "custom" or normalize_route_base_url(row_base_url) == endpoint

    if not _agrees(persisted_route.get("model"), persisted_route.get("billing_provider"),
                   persisted_route.get("billing_base_url")):
        persisted_route = {}
    if not _agrees(session_row.get("model"), session_row.get("billing_provider"),
                   session_row.get("billing_base_url")):
        # The endpoint moves with the provider: a replaced row must not hand the old entry's URL on.
        session_row = {**session_row, "model": model, "billing_provider": provider, "billing_base_url": base_url}
    return persisted_route, session_row


def _fallback_suffix(agent, shown_model: str) -> str:
    """`` — fallback for `primary` `` when *agent* runs *shown_model* on a provider fallback (#133993).

    ``/model`` reports the configured/session route, so without the label a turn-scoped fallback
    makes /status and /usage name a model the user never picked. ``_provider_fallback_active``, not
    ``_fallback_activated``: a planned route change (a voice-note turn) sets the latter too. A
    same-model fallback on another provider names the primary's provider."""
    if getattr(agent, "_provider_fallback_active", False) is not True:
        return ""
    if _clean_str(getattr(agent, "model", "")) != shown_model:
        return ""
    rt = getattr(agent, "_primary_runtime", None) or {}
    primary, primary_provider = _clean_str(rt.get("model")), _clean_str(rt.get("provider"))
    if primary == shown_model and primary_provider:
        primary = f"{primary} ({primary_provider})"
    return t("gateway.shared.fallback_model_suffix", primary=primary) if primary else ""


def _context_compressor_lines(agent, snapshot, used: int) -> list[str]:
    """/context full view: auto-compression threshold/headroom, compression count + last savings,
    and cumulative throughput (labelled as throughput, NOT context size). Every compaction figure is
    the agent's ``ContextSnapshot``; *used* is what the gauge above showed (the snapshot's reading, or
    the SessionStore's figure while the agent has none)."""
    lines: list[str] = ["## Automatic compression"]
    mark = _snapshot_mark(snapshot)
    threshold = snapshot.threshold_tokens
    threshold_pct = f"{snapshot.threshold_percent * 100:.0f}"
    # Awaiting the first reading after a compaction, 0 used would read as full headroom: no threshold line.
    if threshold > 0 and not snapshot.awaiting_real_usage:
        # The snapshot's own headroom when the gauge showed its reading; else the stored figure's.
        to_go = snapshot.headroom_tokens if used == snapshot.used_tokens else max(0, threshold - used)
        if used >= threshold:
            lines.extend(_as_items([t("gateway.context.over_threshold", threshold=_fmt(threshold),
                                     threshold_pct=threshold_pct)]))
        else:
            lines.extend(_as_items([t("gateway.context.threshold", threshold=_fmt(threshold),
                                     threshold_pct=threshold_pct, to_go=mark + _fmt(to_go))]))
    compressions = snapshot.compression_count
    lines.extend(_as_items([t("gateway.context.compressions", count=compressions)]))
    savings = snapshot.last_savings_pct if compressions else None
    if savings is not None:
        lines.extend(_as_items([t("gateway.context.last_savings", savings=f"{savings:.0f}")]))
    lines += [
        "",
        "## Session throughput",
        t("gateway.context.totals_header", calls=_n(agent, "session_api_calls")),
    ]
    lines.extend(_as_items([
        t("gateway.context.totals_line",
          input=_fmt(_n(agent, "session_input_tokens")),
          output=_fmt(_n(agent, "session_output_tokens")),
          reasoning=_fmt(_n(agent, "session_reasoning_tokens"))),
        t("gateway.context.total_billed", total=_fmt(_n(agent, "session_total_tokens"))),
    ]))
    lines.append(t("gateway.context.throughput_note"))
    return lines


def _telegram_context_html(
    *, agent, ctx, used: int, context_length: int, model_name: str, estimated: bool,
    payload: dict | None = None, details: dict | None = None, files: list[dict] | None = None,
    expanded: bool = False, transcript_estimate: tuple[int, int] | None = None,
    breakdown_error: str | None = None, persisted_usage: dict | None = None,
    files_available: bool = False, window_suffix: str = "",
) -> str:
    """Render the complete /context hierarchy using Telegram's native HTML format.

    Persisted occupancy and SessionDB throughput survive a gateway restart; compressor
    internals and prompt/tool inventories do not. Keep every explanatory section visible
    and label unavailable live-only facts instead of silently dropping them.
    """
    def esc(value: Any, limit: int = 160) -> str:
        text = str(value if value is not None else "")
        if len(text) > limit:
            text = text[: limit - 1] + "…"
        return html.escape(text, quote=True)

    def row(*cells: str, header: bool = False) -> str:
        tag = "th" if header else "td"
        return "<tr>" + "".join(f"<{tag}>{cell}</{tag}>" for cell in cells) + "</tr>"

    parts = ["<h1>Context window</h1>",
             f"<p><strong>Model</strong>　<code>{esc(model_name or 'Unknown')}</code></p>",
             "<p>The context window is what the model can consider in one request: instructions, tool definitions, skill information, and this conversation. Tokens are chunks of text, not messages.</p>",
             "<h2>Current model window</h2>",
             "<p>Current prompt occupancy, not the sum of tokens used over the session.</p>",
             "<table><thead>" + row("Measure", "Tokens", "Window", header=True) + "</thead><tbody>"]
    mark = "~" if estimated else ""
    if context_length > 0:
        parts.append(row("In use", f"{mark}{_fmt(max(0, used))}" if used > 0 else "Unavailable",
                         f"{mark}{used / context_length * 100:.0f}%" if used > 0 else "Unavailable"))
        parts.append(row("Capacity", _fmt(context_length) + window_suffix, "100%"))
        headroom = max(0, context_length - used) if used > 0 else None
        parts.append(row("Headroom", f"{mark}{_fmt(headroom)}" if headroom is not None else "Unavailable",
                         f"{headroom / context_length * 100:.0f}%" if headroom is not None else "Unavailable"))
    else:
        parts.extend([row("In use", "Unavailable", "Unavailable"),
                      row("Capacity", "Unavailable", "Unavailable"),
                      row("Headroom", "Unavailable", "Unavailable")])
    parts.append("</tbody></table>")
    parts.append("<p><code>Usage % = in-use tokens ÷ capacity × 100</code><br>"
                 "<code>Headroom = capacity − in-use tokens</code><br>Displayed window percentages are rounded.</p>")
    if transcript_estimate is not None:
        estimate, message_count = transcript_estimate
        parts.append(
            f"<blockquote><strong>Transcript estimate</strong><br>~{_fmt(estimate)} tokens across "
            f"{_fmt(message_count)} messages. This is a rough transcript-only estimate, not provider "
            "usage or the current prompt size.</blockquote>"
        )

    parts.extend(["<h2>Automatic compression</h2>"])
    if ctx is not None and _n(ctx, "threshold_tokens") > 0:
        threshold = _n(ctx, "threshold_tokens")
        threshold_pct = _n(ctx, "threshold_percent") * 100
        if used > 0:
            remaining = max(0, threshold - used)
            state = (f"Auto-compression threshold reached at {_fmt(threshold)} tokens ({threshold_pct:.0f}%); "
                     "compression eligibility depends on the active compressor.") if used >= threshold else (
                     f"Auto-compression at {_fmt(threshold)} tokens ({threshold_pct:.0f}%); "
                     f"{mark}{_fmt(remaining)} tokens to go.")
        else:
            state = f"Threshold: {_fmt(threshold)} tokens ({threshold_pct:.0f}%); current distance unavailable."
        parts.append(f"<p>{esc(state)}</p>")
    else:
        parts.append("<p>Threshold and remaining tokens unavailable: no live compressor state is persisted across restart.</p>")
    if ctx is not None and hasattr(ctx, "compression_count"):
        compressions = max(0, _int_value(getattr(ctx, "compression_count", 0)))
        text = f"<strong>Compression count</strong>　{_fmt(compressions)}"
        savings = getattr(ctx, "_last_compression_savings_pct", None) if compressions else None
        if savings is not None:
            text += f"　·　<strong>Last savings</strong>　{esc(f'{savings:.0f}%')}"
        parts.append(f"<p>{text}</p>")
    else:
        parts.append("<p><strong>Compression count</strong>　Unavailable after restart (not persisted).</p>")

    # SessionDB is durable across restarts. Prefer the resident agent's live counters
    # when present; otherwise use the persisted session row, never fabricated zeroes.
    row_data = persisted_usage if isinstance(persisted_usage, dict) else {}
    usage_fields = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                    "reasoning_tokens", "api_call_count")
    has_usage = agent is not None or any(field in row_data for field in usage_fields)
    def metric(agent_name: str, db_name: str) -> int:
        if agent is not None and hasattr(agent, agent_name):
            return max(0, _int_value(getattr(agent, agent_name)))
        return max(0, _int_value(row_data.get(db_name)))
    parts.extend(["<h2>Session throughput</h2>",
                  "<p>Cumulative session totals; these are not the current model window.</p>",
                  "<p>Each model call sends its context again, so cumulative tokens can exceed the window capacity. They measure work across calls, not how much context is currently occupied.</p>",
                  "<p>Reasoning is reported separately and is part of output; the total avoids double-counting it.</p>",
                  "<table><thead>" + row("Measure", "Tokens / count", header=True) + "</thead><tbody>"])
    if has_usage:
        input_tokens = metric("session_input_tokens", "input_tokens")
        output_tokens = metric("session_output_tokens", "output_tokens")
        reasoning = metric("session_reasoning_tokens", "reasoning_tokens")
        total = (max(0, _int_value(getattr(agent, "session_total_tokens", 0))) if agent is not None and
                 hasattr(agent, "session_total_tokens") else sum(metric("", field) for field in (
                     "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")))
        parts.append(row("API calls", _fmt(metric("session_api_calls", "api_call_count"))))
        parts.append(row("Input", _fmt(input_tokens)))
        parts.append(row("Output", _fmt(output_tokens)))
        parts.append(row("Reasoning", _fmt(reasoning)))
        parts.append(row("Cache read", _fmt(metric("session_cache_read_tokens", "cache_read_tokens"))))
        parts.append(row("Cache write", _fmt(metric("session_cache_write_tokens", "cache_write_tokens"))))
        parts.append(row("Total input + output + cache", _fmt(total)))
    else:
        parts.append(row("Usage totals", "Unavailable: no resident agent or persisted usage record"))
    parts.append("</tbody></table>")

    parts.append("<h2>Estimated usage by category</h2>")
    parts.append("<p>Local estimates; category tokenization is approximate. Shares use the model-window capacity.</p>")
    parts.append("<p>System prompt: instructions and memory. Tool definitions: callable-tool schemas. Skills: the skill index and any loaded skill text. Conversation: messages and tool results. These local estimates may differ from provider-reported usage.</p>")
    if agent is None:
        parts.append("<p>After restart, only persisted conversation text can be estimated here; system-prompt, tool, and skill inventories require the resident agent.</p>")
    categories = list((payload or {}).get("categories") or [])
    if categories:
        parts.append("<table><thead>" + row("Category", "Estimate", "Share of window", header=True) + "</thead><tbody>")
        for category in categories:
            count = max(0, _int_value(category.get("tokens")))
            label = esc(category.get("label") or category.get("id") or "Other")
            share = f"~{count / context_length * 100:.1f}%" if context_length else "Unavailable"
            parts.append(row(label, f"~{_fmt(count)} tokens", share))
        parts.append("</tbody></table>")
    else:
        parts.append("<p>Category estimates unavailable: reconstructing system prompt, tools, and skills requires the "
                     "session's resident agent, which is not persisted across restart.</p>")
    if breakdown_error:
        parts.append(f"<p>{esc(breakdown_error)}</p>")

    file_rows = list(files or [])
    parts.append("<h2>Context files and sizes</h2>")
    if file_rows:
        labels = {
            "loaded": "Loaded", "truncated": "Truncated — over context_file_max_chars",
            "shadowed": "Not loaded — higher-priority context type wins",
            "blocked": "Not loaded — blocked by the prompt-injection scan",
            "flagged": "Loaded — matched prompt-injection pattern(s); review the file",
            "empty": "Not loaded — empty file", "unreadable": "Not loaded — could not be read",
            "suppressed": "Not loaded — cwd fell back to the Hermes install tree",
        }
        shown = file_rows[:20]
        parts.append(f"<table><thead>{row('File', 'Size', 'Estimate', 'Status', header=True)}</thead><tbody>")
        for item in shown:
            label = esc(item.get("label") or "Context file", 64)
            count = _fmt(max(0, _int_value(item.get("est_tokens"))))
            chars = max(0, _int_value(item.get("chars")))
            status = labels.get(str(item.get("status") or ""), "Unknown")
            parts.append(row(label, f"{_fmt(chars)} chars", f"~{count} tokens", esc(status)))
        parts.append("</tbody></table>")
        if len(shown) < len(file_rows):
            parts.append(f"<p>Showing {len(shown)} of {len(file_rows)} context files.</p>")
    elif files_available:
        parts.append("<p>No context files were found for the resident agent's routed profile.</p>")
    else:
        parts.append("<p>Inventory unavailable without the resident agent's routed profile and working directory; "
                     "no file list is inferred after restart.</p>")

    if expanded:
        toolsets = list((details or {}).get("toolsets") or [])
        skills = list((details or {}).get("skills") or [])
        parts.extend(["<h2>Toolsets and skills (/context all)</h2>",
                      "<p>Schema/index costs are local estimates; skill-file cost applies only when that skill is loaded.</p>"])
        if toolsets:
            shown = toolsets[:15]
            parts.append(f"<details><summary>Toolsets by schema cost ({len(toolsets)})</summary>")
            parts.append("<table><thead>" + row("Toolset", "Tools", "Schema estimate", header=True) + "</thead><tbody>")
            for item in shown:
                parts.append(row(esc(item.get("toolset") or "Unknown", 64), _fmt(_int_value(item.get("tool_count"))),
                                 f"~{_fmt(_int_value(item.get('schema_tokens')))} tokens"))
            parts.append("</tbody></table></details>")
            if len(shown) < len(toolsets):
                parts.append(f"<p>Showing {len(shown)} of {len(toolsets)} toolsets.</p>")
        elif details is not None:
            parts.append("<p>No active toolsets were reported for this session.</p>")
        else:
            parts.append("<p>Toolset breakdown unavailable without the resident agent's active tool schema.</p>")
        if skills:
            shown = skills[:15]
            parts.append(f"<details><summary>Skills by cost ({len(skills)})</summary>")
            parts.append("<table><thead>" + row("Skill", "Index", "SKILL.md", header=True) + "</thead><tbody>")
            for item in shown:
                md = item.get("skill_md_tokens")
                md_text = "n/a" if md is None else f"~{_fmt(_int_value(md))} tokens"
                parts.append(row(esc(item.get("name") or "Unnamed skill", 64),
                                 f"~{_fmt(_int_value(item.get('index_tokens')))} tokens", esc(md_text)))
            parts.append("</tbody></table></details>")
            if len(shown) < len(skills):
                parts.append(f"<p>Showing {len(shown)} of {len(skills)} skills.</p>")
        elif details is not None:
            parts.append("<p>No skill-index entries were reported for this session.</p>")
        else:
            parts.append("<p>Skill breakdown unavailable without the resident agent's resolved skill index.</p>")
    else:
        parts.append("<p>Send <code>/context all</code> for per-skill and per-toolset token estimates.</p>")

    rendered = "\n".join(parts)
    return rendered


def _agents_delegation_lines(d: dict) -> list[str]:
    """/agents rows for one background delegation. Live per-child activity comes from the
    registry's progress sampler: api calls, current tool, seconds since last activity."""
    goal = _clip(" ".join(str(d.get("goal") or "").split()), 70)
    status = d.get("status", "?")
    row = f"- `{d.get('delegation_id', '?')}` · {status}"
    quiet = d.get("stalled_after_quiet_seconds")
    if status == "stalling" and quiet is not None:
        row += t("gateway.agents.no_progress", seconds=f"{quiet:.0f}")
    elif status != "stalling" and d.get("seconds_since_progress", 0) >= 60:
        row += t("gateway.agents.quiet_for", seconds=f"{d['seconds_since_progress']:.0f}")
    if goal:
        row += f" · {goal}"
    lines = [row]
    for i, child in enumerate(d.get("children_activity") or []):
        if not isinstance(child, dict):
            continue
        tool = child.get("current_tool")
        doing = f"`{tool}`" if tool else t("gateway.agents.between_turns")
        index = child["task_index"] + 1 if isinstance(child.get("task_index"), int) else i + 1
        part = t("gateway.agents.child_row", index=index, calls=child.get("api_calls", "?"), doing=doing)
        idle = child.get("seconds_since_activity")
        lines.append(part + (t("gateway.agents.active_ago", seconds=f"{idle:.0f}") if idle is not None else ""))
    return lines


def _last_activity_rich_lines(block: str) -> list[str]:
    """``/last`` tool block as list items: the meta line (age · duration · outcome) joins the
    tool row, arguments and result become their own rows."""
    rows = [line.strip() for line in str(block or "").split("\n") if line.strip()]
    if not rows:
        return []
    first = rows[0]
    rest = rows[1:]
    # ``format_last_tool_activity`` puts the meta line second; it belongs on the tool row.
    if rest and not rest[0].startswith(("Arguments:", "Result")):
        first = f"{first} · {rest[0]}"
        rest = rest[1:]
    return ["- " + _strip_leading_emoji(first)] + _as_items(rest)


def _usage_agent_stats_lines(agent, *, include_rate_limits: bool = True) -> list[str]:
    """/usage session block for a live agent: rate limits, token breakdown (matches the CLI),
    context window and compression count. *include_rate_limits* False drops the provider's cached
    account rate-limit line (account detail ``privacy.private_account_usage`` withholds)."""
    lines: list[str] = []
    rl_state = agent.get_rate_limit_state() if include_rate_limits else None
    if rl_state and rl_state.has_data:
        from agent.rate_limit_tracker import format_rate_limit_compact
        lines += [t("gateway.usage.rate_limits", state=format_rate_limit_compact(rl_state)), ""]
    lines.append(_plain_heading(t("gateway.usage.header_session")))
    lines.extend(_as_items([
        t("gateway.usage.label_model", model=agent.model) + _fallback_suffix(agent, _clean_str(agent.model)),
        t("gateway.usage.label_input_tokens", count=_fmt(_n(agent, "session_input_tokens"))),
        t("gateway.usage.label_output_tokens", count=_fmt(_n(agent, "session_output_tokens"))),
        t("gateway.usage.label_total", count=_fmt(agent.session_total_tokens)),
        t("gateway.usage.label_api_calls", count=agent.session_api_calls),
    ]))
    from agent.compaction.ui.display import context_snapshot
    snapshot = _quiet_sync(lambda: context_snapshot(agent))
    if snapshot is not None and snapshot.prompt_tokens > 0:
        from agent.compaction.context_accounting import agent_context_suffix
        mark = _snapshot_mark(snapshot)
        lines.extend(_as_items([t("gateway.usage.label_context", used=mark + _fmt(snapshot.used_tokens),
                                 total=_fmt(snapshot.context_window), pct=f"{mark}{snapshot.percent}")
                              + agent_context_suffix(agent)]))
    if snapshot is not None and snapshot.compression_count:
        lines.extend(_as_items([t("gateway.usage.label_compressions", count=snapshot.compression_count)]))
    from agent.prompt_cache_clock import render_prompt_cache_state
    from gateway.session_usage import safe_warm_until
    if state := render_prompt_cache_state(safe_warm_until(agent)):
        lines.append(t("gateway.usage.label_prompt_cache", state=state))

    return lines


def _capped_rows(items: list, render, *, blank_between: bool = False) -> list[str]:
    """Render up to ``_LIST_CAP`` items via *render* (list of lines each) plus an overflow line.

    ``blank_between`` separates multi-line groups (delegations) with a blank line so one
    group's child rows don't glue onto the next group's header row."""
    lines: list[str] = []
    for item in items[:_LIST_CAP]:
        if blank_between and lines:
            lines.append("")
        lines.extend(render(item))
    if len(items) > _LIST_CAP:
        lines.append(t("gateway.agents.more", count=len(items) - _LIST_CAP))
    return lines


def _insights_rich_lines(text: str) -> str:
    """Structure an insights report for the card: ``**Section:**`` headers become ``## ``
    headings, indented rows become ``- `` items, and `` | ``-joined overview rows split into
    one item per labelled figure. Text without any section header is returned unchanged."""
    lines = str(text or "").split("\n")
    if not any(re.fullmatch(r"\*\*.+:\*\*", line.strip()) for line in lines):
        return text
    out: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line:
            if out and out[-1] != "":
                out.append("")
            continue
        section = re.fullmatch(r"\*\*(.+):\*\*", line)
        if section:
            out.append("## " + _strip_leading_emoji(section.group(1)))
            continue
        if raw.startswith("  "):
            out.append("- " + line)
            continue
        if line.startswith("**") and " | " in line:
            parts = [part.strip() for part in line.split(" | ")]
            if len(parts) > 1 and all(part.startswith("**") for part in parts):
                out.extend("- " + part for part in parts)
                continue
        out.append(line)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)


def _format_uptime(seconds: float) -> str:
    """Compact uptime: ``3d 4h``, ``4h 12m``, ``12m 30s`` or ``30s``."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _disk_status_value() -> str:
    """``3.2 GB free of 20 GB (84% used)`` from the /api/status disk rollup, else ``unknown``."""
    from gateway.disk_status import collect_disk_status

    disk = collect_disk_status()
    free_mb, total_mb = disk.get("free_mb"), disk.get("total_mb")
    if not isinstance(free_mb, int) or not isinstance(total_mb, int) or total_mb <= 0:
        return "unknown"
    return (f"{free_mb / 1024:.1f} GB free of {total_mb / 1024:.1f} GB "
            f"({disk.get('used_percent')}% used)")


def _commit_status_value() -> str:
    """Host commit vs main: ``abc12345 (main def67890, 3 behind, 0 ahead)``.

    Compares HEAD with the local ``refs/remotes/origin/main`` ref as last
    fetched — /status never fetches. Packaged installs without git report
    the stamped commit alone; unknown stays unknown."""
    from hermes_cli.version_info import _resolve_repo_dir, _run_git, get_code_identity

    host_sha = _clean_str(get_code_identity().get("sha"))
    repo_dir = _resolve_repo_dir()
    if repo_dir is None:
        return host_sha[:10] if host_sha else "unknown"
    host_sha = host_sha or _clean_str(_run_git(repo_dir, "rev-parse", "HEAD"))
    main_sha = _clean_str(_run_git(repo_dir, "rev-parse", "-q", "--verify",
                                   "refs/remotes/origin/main^{commit}"))
    if not host_sha:
        return "unknown"
    if not main_sha:
        return f"{host_sha[:10]} (main unknown)"
    if host_sha == main_sha:
        return f"{host_sha[:10]} (main, up to date)"
    behind = _run_git(repo_dir, "rev-list", "--count", "HEAD..refs/remotes/origin/main")
    ahead = _run_git(repo_dir, "rev-list", "--count", "refs/remotes/origin/main..HEAD")
    if behind is None or ahead is None:
        return f"{host_sha[:10]} (main {main_sha[:10]})"
    return f"{host_sha[:10]} (main {main_sha[:10]}, {behind} behind, {ahead} ahead)"


class GatewayStatusCommandsMixin:
    """Read-only gateway introspection commands: /status, /context, /usage, /agents, /insights, /topup."""

    if TYPE_CHECKING:
        async_session_store: Any
        def _adapters_for_profile(self, profile: str | None) -> dict: ...
        def _delivery_adapter_for(self, source: SessionSource | None) -> Any: ...
        def _profile_scope_for_source(self, source: SessionSource) -> AbstractContextManager: ...

    async def _handle_status_command(self, event: MessageEvent) -> str:
        """Handle /status command. A caller granted ``status-egress`` without ``status`` gets only the
        egress proxy status (what /egress showed), never the session's status."""
        from gateway.run import _AGENT_PENDING_SENTINEL
        source = event.source
        if self._check_slash_access(source, "status") and not self._check_slash_access(source, "status-egress"):
            return await asyncio.to_thread(self._egress_status_text, source)
        session_entry = await read_session_entry(self.async_session_store, source)
        session_key = session_entry.session_key
        # Keep the sentinel distinct: a starting/pending run is not a usable agent for
        # model/context display, but it still occupies the session slot.
        agent = self._running_agents.get(session_key)
        is_running = agent is not None and agent is not _AGENT_PENDING_SENTINEL
        # Pending /queue follow-ups (slot + overflow) live on the adapter answering this source.
        adapter = self._delivery_adapter_for(source) if source else None
        queue_depth = self._queue_depth(session_key, adapter=adapter)
        title, session_row, db_total_tokens, persisted_route = await self._status_session_db_facts(
            session_entry.session_id
        )
        # Prefer the live or cached agent (actual runtime route + context compressor); fall back
        # to an active /model override, then SessionDB metadata + last_prompt_tokens so /status
        # stays useful between turns. Rehydrate first so this precedence survives gateway restarts.
        status_agent = agent if is_running else self._cached_agent_for(session_key)
        self._rehydrate_session_model_override(session_key)
        active_override = self._session_model_override(session_key) or {}
        if (status_agent is None or status_agent is _AGENT_PENDING_SENTINEL) and not active_override.get("model"):
            # Nothing resident and no /model pin: the next turn runs the channel/config default, so a
            # SessionDB route recorded under an older default is history, not the current model.
            default_route = await asyncio.to_thread(self._status_next_turn_route, source, session_key)
            persisted_route, session_row = _routes_for_default(default_route, persisted_route, session_row)
        snapshot = _live_snapshot(status_agent)
        model_name, provider_name, context_used, context_total, route = await asyncio.to_thread(
            self._status_model_route_scoped, source, status_agent, active_override, persisted_route,
            session_row, session_entry, snapshot
        )
        if not context_total and model_name:
            # Same resolver /context uses (off-loop: it can probe /models). A window the resolver only
            # invented (unknown model → DEFAULT_FALLBACK_CONTEXT) stays hidden rather than being shown
            # as a real limit; the occupancy-only line below is honest for that case.
            resolved = await self._resolve_route_context(source, model_name, route)
            if resolved is not None and resolved.context_source != "default":
                context_total = _int_value(resolved.context_length)

        fields = build_status_fields(
            session_entry.session_id, None, session_row, title=title, model=model_name, provider=provider_name,
            created=session_entry.created_at, last_activity=session_entry.updated_at,
            tokens=db_total_tokens, agent_running=is_running,
        )
        lines = [t("gateway.status.header"), "",
                 t("gateway.status.session_id", session_id=fields["session_id"])]
        if fields["title"]:
            lines.append(t("gateway.status.title", title=fields["title"]))
        lines += [t("gateway.status.created", timestamp=fields["created"]),
                  t("gateway.status.last_activity", timestamp=fields["last_activity"])]
        fallback = _fallback_suffix(status_agent, fields["model"])
        if fields["model"] and fields["provider"]:
            lines.append(t("gateway.status.model_provider", model=fields["model"], provider=fields["provider"]) + fallback)
        elif fields["model"]:
            lines.append(t("gateway.status.model", model=fields["model"]) + fallback)
        mark = _snapshot_mark(snapshot)
        if context_total:
            from agent.compaction.context_accounting import agent_context_suffix  # (pinned) / (fallback) for the agent's own window
            from_snapshot = snapshot is not None and snapshot.context_window == context_total
            # The snapshot's percent when both figures are its own; a stored or resolved figure is priced here.
            pct = (snapshot.percent if from_snapshot and context_used == snapshot.used_tokens
                   else min(100, round((context_used / context_total) * 100)))
            suffix = agent_context_suffix(status_agent) if from_snapshot else ""
            lines.append(t("gateway.status.context", used=mark + _fmt(context_used), total=_fmt(context_total),
                           pct=f"{mark}{pct}") + suffix)
        elif context_used:
            lines.append(t("gateway.status.context_used", used=mark + _fmt(context_used)))
        state = t("gateway.status.state_yes") if fields["agent_running"] else t("gateway.status.state_no")
        lines += [t("gateway.status.tokens", tokens=fields["tokens"]),
                  t("gateway.status.agent_running", state=state)]
        if queue_depth:
            lines.append(t("gateway.status.queued", count=queue_depth))
        lines += await asyncio.to_thread(self._status_host_lines)
        if source.platform == Platform.TELEGRAM:  # the only platform whose turns record a network wait
            lines += await asyncio.to_thread(self._status_wait_lines, session_entry.session_id)
        if source.platform == Platform.MATRIX:
            scope = getattr(self._delivery_adapter_for(source), "_matrix_session_scope",
                            os.getenv("MATRIX_SESSION_SCOPE", "auto"))
            lines += [
                "",
                t("gateway.status.matrix_scope_header"),
                t("gateway.status.matrix_scope_room", room=source.chat_name or source.chat_id),
                t("gateway.status.matrix_scope_room_id", room_id=source.chat_id),
                t("gateway.status.matrix_scope_thread", thread_id=source.thread_id or t("gateway.shared.none_value")),
                t("gateway.status.matrix_scope_mode", scope=scope),
                t("gateway.status.matrix_scope_key",
                  session_key=self._redact_matrix_session_key(session_key)),
            ]
        lines += ["", t("gateway.status.platforms", platforms=', '.join(
            p.value for p in self._adapters_for_profile(source.profile)))]
        lines += await asyncio.to_thread(self._status_account_usage_lines, source, fields["provider"])
        if source.platform == Platform.TELEGRAM:
            platform_names = [getattr(platform, "value", str(platform)) for platform in self.adapters]
            html = _telegram_status_tables(lines, platform_names)
            copies: list[tuple[str, str]] = []
            if fields["session_id"]:
                copies.append(("Copy session id", fields["session_id"]))
            if fields["model"]:
                copies.append(("Copy model", fields["model"]))
            if await self._send_telegram_command_card(
                event, title="Status", html=html, copies=tuple(copies),
            ):
                return None
            return html
        lines += await asyncio.to_thread(self._status_egress_lines, source)
        return "\n".join(lines)

    def _status_host_lines(self) -> list[str]:
        """Disk, uptime, active sessions and host-vs-main commit for /status.

        Exactly these four; each fail-open to ``unknown`` rather than breaking
        the reply. Active sessions are the gateway's routed session entries."""
        started = getattr(self, "_gateway_started_at", 0.0) or 0.0
        uptime = _format_uptime(time.time() - started) if started else "unknown"
        try:
            active_sessions = str(len(self.session_store.list_sessions()))
        except Exception:  # health: allow BLE001 -- /status is fail-open
            logger.debug("status active sessions unreadable", exc_info=True)
            active_sessions = "unknown"
        return [
            t("gateway.status.disk", value=_quiet_sync(_disk_status_value, "unknown")),
            t("gateway.status.uptime", value=uptime),
            t("gateway.status.active_sessions", count=active_sessions),
            t("gateway.status.commit", value=_quiet_sync(_commit_status_value, "unknown")),
        ]

    def _status_wait_lines(self, session_id) -> list[str]:
        """A recorded wait is historical evidence, not a live connectivity check."""
        from gateway.session_authorities import active_authority
        from gateway.session_persistence import authority_persistence
        authority = active_authority(self)
        if authority is None or not session_id:
            return []
        try:
            wait = _recorded_wait(authority_persistence(authority).admissions, authority.logical_owner(session_id))
        except Exception as exc:  # health: allow BLE001 -- /status is fail-open; the log is the only sign the read failed
            level = logging.DEBUG if isinstance(exc, FenceStale) else logging.WARNING
            logger.log(level, "status: network wait evidence unreadable", exc_info=True)
            return []
        if wait is None:
            return []
        def stamp(value):
            try:
                return time.strftime(STATUS_STAMP, time.localtime(value))
            except (OSError, OverflowError, ValueError):  # a finite deadline can still be past localtime's range
                return "?"
        since = stamp(wait.first_observed_at)
        if wait.claim_status == "started":
            return [t("gateway.status.network_wait", since=since, deadline=stamp(wait.deadline_at))]
        return [t("gateway.status.network_wait_interrupted", since=since)]

    def _declares_usage_policy(self, source, provider: str) -> bool:
        """Whether *provider*'s profile, as the owning profile resolves it, declares an
        ``account_usage_policy()``. Fail-open: False keeps the built-in /usage path."""
        from agent.account_usage import declared_account_usage_policy
        try:
            with self._profile_scope_for_source(source):
                return declared_account_usage_policy(provider) is not None
        except Exception:  # health: allow BLE001 -- an unresolvable profile keeps the built-in /usage path
            logger.debug("usage policy lookup failed", exc_info=True)
            return False

    def _status_account_usage_lines(self, source, provider: str) -> list[str]:
        """The provider's account usage when its ``account_usage_policy()`` sets ``show_in_status``,
        read under the owning profile (its plugins and login). Fail-open: never breaks /status."""
        if not provider or self._account_usage_view(source) is _AccountView.WITHHELD:
            return []
        from hermes_cli.status_report import account_usage_status_lines
        try:
            with self._profile_scope_for_source(source):
                return account_usage_status_lines(provider)
        except Exception:  # health: allow BLE001 -- optional /status section; a provider failure stays out of /status
            logger.debug("status account usage section failed", exc_info=True)
            return []

    def _status_egress_lines(self, source) -> list[str]:
        """What /egress shows, under the owning profile (slash dispatch does not bind it on a
        multiplexed runner); empty when that profile never set the egress proxy up or the caller
        lacks the ``status-egress`` permission."""
        from hermes_cli.status_report import egress_status_lines
        if self._check_slash_access(source, "status-egress"):
            return []
        try:
            with self._profile_scope_for_source(source):
                return egress_status_lines()
        except Exception:
            logger.debug("/status egress section failed", exc_info=True)
            return []

    def _egress_status_text(self, source) -> str:
        """The egress proxy status under the owning profile: /status's answer to a caller admitted by
        ``status-egress`` alone (what /egress showed)."""
        from hermes_cli.proxy_cli import format_status_text
        with self._profile_scope_for_source(source):
            return format_status_text()

    def _status_model_route_scoped(self, source, *args):
        """``_status_model_route`` inside the owning profile's scope, on a worker thread: a secondary
        profile's ``custom:<name>`` entries come from ITS config, and the read never blocks the loop."""
        with self._profile_scope_for_source(source):
            return _status_model_route(*args)

    def _status_next_turn_route(self, source, session_key) -> tuple[str, str, str]:
        """``(model, provider, base_url)`` the next turn resolves for this session, from the turn's own
        resolver (``_resolve_session_agent_runtime``: a LOCAL session's frozen launch policy,
        channel_overrides incl. provider-only ones, then the profile's config) inside the owning
        profile's scope, which slash dispatch does not bind on a multiplexed runner. ``("", "", "")``
        when it cannot resolve: the recorded route is then left as is rather than replaced by a guess."""
        try:
            with self._profile_scope_for_source(source):
                # record_notice=False: the runner's fallback notice is another turn's one-shot slot.
                model, runtime = self._resolve_session_agent_runtime(
                    source=source, session_key=session_key, fallback=False, record_notice=False)
                # Under the profile's own config: a secondary profile names its own ``custom:<name>``
                # entry, never the ambient default profile's (#179686).
                provider = _route_identity(runtime.get("provider"), runtime.get("requested_provider"),
                                           runtime.get("base_url"), _clean_str(model))
        except Exception:  # health: allow BLE001 -- /status is fail-open; the turn reports the error
            logger.debug("/status could not resolve the next turn's route", exc_info=True)
            return "", "", ""
        return _clean_str(model), provider, _clean_str(runtime.get("base_url"))

    async def _status_session_db_facts(self, session_id: str):
        """``(title, session_row, db_total_tokens, persisted_route)`` for /status; each fail-open.

        Token totals come from the SQLite session DB, not SessionStore: run_agent.py persists per-turn
        token deltas into sessions_db, never into SessionEntry (its total_tokens is always 0).
        """
        store = self.persistence
        if store is None:
            return None, {}, 0, {}
        title = await _quiet(lambda: store.aio.sessions.get_title(session_id))
        row = await _quiet(lambda: store.aio.sessions.get(session_id))
        session_row = {field: getattr(row, field) for field in _STATUS_ROW_FIELDS} if row is not None else {}
        db_total_tokens = sum(
            _int_value(session_row.get(k))
            for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")
        )
        route = await _quiet(lambda: store.aio.usage.recent_route(session_id))
        return title, session_row, db_total_tokens, _route_usage_row(route) if route is not None else {}

    @staticmethod
    def _redact_matrix_session_key(session_key: str) -> str:
        """Return a stable Matrix session-key fingerprint for shared room status."""
        digest = hashlib.sha256(str(session_key or "").encode("utf-8")).hexdigest()[:12]
        return f"sha256:{digest}"

    async def _handle_last_command(self, event: MessageEvent) -> str | None:
        """Handle /last — show the last thing the agent did in this session.

        The last completed tool call + its response (v1 shows internal content
        as recorded; secrets are redacted at record time). Works mid-turn too:
        a running tool is shown first, then the last completed call.
        """
        from agent.session_activity import format_last_tool_activity
        from gateway.run import _AGENT_PENDING_SENTINEL

        source = event.source
        session_entry = await self.async_session_store.get_or_create_session(source)
        session_key = session_entry.session_key
        agent = self._running_agents.get(session_key)
        is_running = agent is not None and agent is not _AGENT_PENDING_SENTINEL
        status_agent = agent if is_running else self._cached_agent_for(session_key)
        summary: dict = {}
        if status_agent is not None and hasattr(status_agent, "get_activity_summary"):
            try:
                summary = status_agent.get_activity_summary() or {}
            except Exception:
                summary = {}
        current = summary.get("current_tool")
        block = format_last_tool_activity(summary.get("last_tool_activity"))
        lines: list[str] = []
        if current:
            lines.append(f"Currently running: `{current}`")
        if block is not None:
            if lines:
                lines.append("")
            lines.extend(_last_activity_rich_lines(block))
        elif not lines:
            desc = str(summary.get("last_activity_desc") or "").strip()
            if desc:
                text = f"No tool calls yet in this session.\n\n- Last activity: {desc}"
            else:
                text = "No activity recorded yet in this session — the agent hasn't run a tool call here."
            if await self._send_telegram_command_card(
                event, title="Last activity", text=text,
            ):
                return None
            return text
        text = "\n".join(lines)
        if await self._send_telegram_command_card(
            event, title="Last activity", text=text,
        ):
            return None
        return text

    async def _send_telegram_context_card(self, event: MessageEvent, **kwargs) -> str | None:
        """Send /context HTML as a native Telegram rich card; plain HTML otherwise."""
        html = _telegram_context_html(**kwargs)
        if await self._send_telegram_command_card(
            event, title="Context window", html=html,
        ):
            return None
        return html

    async def _handle_context_command(self, event: MessageEvent) -> str | None:
        """Handle /context — the deep context-window view (/status has the one-line summary).

        Gauge, auto-compression threshold/headroom, compression count + last savings, and cumulative
        throughput (labelled as throughput, NOT context size). Resolution: running agent -> cached
        agent -> SessionStore/SessionDB metadata -> transcript estimate. ``all`` adds listings.
        """
        source = event.source
        session_entry = await read_session_entry(self.async_session_store, source)
        expanded = event.get_command_args().strip().lower() in {"all", "full", "details"}
        # Running agent first (mid-turn), then cached agent (between turns).
        agent = self._resident_agent_for(read_session_key(self, source)) or None
        snapshot = _live_snapshot(agent)
        used, context_length, model_name, window_suffix = await self._resolve_context_figures(
            agent, snapshot, session_entry, source
        )
        mark = _snapshot_mark(snapshot)
        ctx = getattr(agent, "context_compressor", None) if agent is not None else None
        is_telegram = getattr(getattr(source, "platform", None), "value", getattr(source, "platform", None)) == "telegram"
        persisted_usage = None
        if is_telegram and self._session_db:
            record = await _quiet(
                lambda: self._session_db.aio.sessions.get(session_entry.session_id))
            row = record.as_session_row() if record is not None else None
            persisted_usage = row if isinstance(row, dict) else None
        # Right after a compaction the live agent has no reading yet: keep its details, never a gauge from the
        # pre-compaction figure (the snapshot carries none).
        if snapshot is not None and snapshot.awaiting_real_usage and context_length > 0:
            lines = [t("gateway.context.header"), "", t("gateway.context.model", model=model_name or "?"),
                     t("gateway.context.window", total=_fmt(context_length)) + window_suffix, ""]
            lines += _context_compressor_lines(agent, snapshot, used)
            breakdown = await asyncio.to_thread(self._context_breakdown_block, agent, source, expanded) if agent else []
            text = "\n".join(lines + (["", *breakdown] if breakdown else []))
            if is_telegram and await self._send_telegram_command_card(
                    event, title="Context window", text=text):
                return None
            return text
        # Gauge path: preserve the provenance of the selected occupancy figure.
        if used > 0 and context_length > 0:
            # The snapshot's percent when the gauge shows its own reading; a stored or resolved figure is priced here.
            own = snapshot is not None and (snapshot.context_window, snapshot.used_tokens) == (context_length, used)
            pct = snapshot.percent if own else _pct(used, context_length)
            filled = round(pct / 100 * 24)
            lines = [
                _plain_heading(t("gateway.context.header"), level=1),
                "",
                "## Current model window",
            ]
            lines.extend(_as_items([
                t("gateway.context.model", model=model_name or "?"),
                t("gateway.context.window", total=_fmt(context_length)) + window_suffix,
                t("gateway.context.in_use", used=mark + _fmt(used), total=_fmt(context_length), pct=f"{mark}{pct:.0f}"),
            ]))
            lines.append(t("gateway.context.bar", bar="█" * max(0, filled) + "░" * max(0, 24 - filled)))
            lines.extend(_as_items([
                t("gateway.context.headroom", headroom=mark + _fmt(max(0, context_length - used))),
            ]))
            lines.append("")
            # Full view — compression / throughput need the live agent.
            lines += _context_compressor_lines(agent, snapshot, used) if snapshot is not None else [
                t("gateway.context.detail_after_first")]
            # Per-category estimated breakdown (+ optional expanded listings). Same chars/4 engine
            # the desktop popover and /usage use; plain text (monospace isn't guaranteed on
            # messaging platforms). Fail-open: rendering errors never break /context.
            if is_telegram:
                breakdown_data = await asyncio.to_thread(self._context_breakdown_data, agent, source, expanded)
                return await self._send_telegram_context_card(event,
                    agent=agent, ctx=ctx, used=used, context_length=context_length,
                    model_name=model_name, estimated=bool(mark),
                    window_suffix=window_suffix,
                    payload=breakdown_data.get("payload"), details=breakdown_data.get("details"),
                    files=breakdown_data.get("files"), expanded=expanded,
                    breakdown_error=breakdown_data.get("error"),
                    transcript_estimate=breakdown_data.get("transcript_estimate"),
                    persisted_usage=persisted_usage,
                    files_available=breakdown_data.get("files_available", False),
                )
            breakdown = await asyncio.to_thread(self._context_breakdown_block, agent, source, expanded) if agent else []
            return "\n".join(lines + ([""] + breakdown if breakdown else []))
        # Last resort: rough estimate from transcript
        try:
            history = await self.async_session_store.load_transcript(session_entry.session_id)
        except TranscriptReadError:
            if is_telegram:
                return await self._send_telegram_context_card(event,
                    agent=agent, ctx=ctx, used=used, context_length=context_length,
                    model_name=model_name, estimated=True, persisted_usage=persisted_usage,
                    window_suffix=window_suffix,
                    breakdown_error="Transcript history is unavailable; a transcript-only estimate cannot be calculated.",
                )
            return history_unreadable()
        if not history:
            no_data = t("gateway.context.no_data")
            if is_telegram:
                return await self._send_telegram_context_card(event,
                    agent=agent, ctx=ctx, used=used, context_length=context_length,
                    model_name=model_name, estimated=True, persisted_usage=persisted_usage,
                    window_suffix=window_suffix,
                )
            return no_data
        approx, count = _transcript_estimate(history)
        if is_telegram:
            return await self._send_telegram_context_card(event,
                agent=agent, ctx=ctx, used=used, context_length=context_length, model_name=model_name,
                estimated=True, transcript_estimate=(approx, count), persisted_usage=persisted_usage,
                window_suffix=window_suffix,
                payload={"categories": [{"id": "conversation", "label": "Conversation transcript (rough)",
                                          "tokens": approx}]},
            )
        return "\n".join([
            _plain_heading(t("gateway.context.header"), level=1),
            "",
            "- " + t("gateway.context.estimated", count=_fmt(approx), messages=count),
            t("gateway.context.detail_after_first"),
        ])

    async def _resolve_context_figures(self, agent, snapshot, session_entry, source):
        """``(used, context_length, model_name, window_suffix)`` for /context: used = the agent's
        ``ContextSnapshot`` -> SessionStore; model = agent -> SessionDB row; window = snapshot -> gateway
        model route -> model metadata. The suffix is `` (pinned)`` / `` (fallback)`` from whichever
        source supplied the window."""
        from agent.compaction.context_accounting import agent_context_suffix, context_window_suffix
        used = _snapshot_used(snapshot, session_entry)
        context_length = snapshot.context_window if snapshot is not None else 0
        suffix = agent_context_suffix(agent) if context_length else ""
        model_name = _clean_str(getattr(agent, "model", "")) if agent is not None else ""
        if not model_name and (store := self.persistence) is not None:
            row = await _quiet(lambda: store.aio.sessions.get(session_entry.session_id))
            model_name = _clean_str(row.model or "") if row is not None else ""
        if not context_length:
            resolved = await self._resolve_route_context(source, model_name)
            if resolved is not None:
                model_name = model_name or resolved.model
                context_length = _int_value(resolved.context_length)
                suffix = {"config": " (pinned)", "default": " (fallback)"}.get(resolved.context_source, "")
        if not context_length and model_name:
            from agent.model_metadata import get_model_context_length
            context_length = _int_value(
                await _quiet(lambda: asyncio.to_thread(get_model_context_length, model_name))
            )
            suffix = context_window_suffix(context_length, None, model=model_name)
        return used, context_length, model_name, suffix

    async def _resolve_route_context(self, source, model_name: str, route: dict | None = None):
        """``_resolve_gateway_model_context`` for a non-resident session, run off the event loop inside
        the profile serving ``source`` (multiplex). Fail-open: None on any error."""
        from gateway.run import _profile_runtime_scope, _resolve_gateway_model_context

        def _resolve():
            if getattr(getattr(self, "config", None), "multiplex_profiles", False):
                with _profile_runtime_scope(self._resolve_profile_home_for_source(source)):
                    return _resolve_gateway_model_context(model_name or None, route)
            return _resolve_gateway_model_context(model_name or None, route)
        return await _quiet(lambda: asyncio.to_thread(_resolve))

    async def _handle_agents_command(self, event: MessageEvent) -> str | None:
        """Handle /agents [--all] - list active agents and running tasks
        (``gateway/agents_listing.py`` scopes the listing to this chat;
        the fork card presents it on Telegram)."""
        text = agents_reply(self, event)
        if await self._send_telegram_command_card(
            event, title="Agents", text=text,
        ):
            return None
        return text

    async def _handle_topup_command(self, event: MessageEvent) -> str | None:
        """Handle /topup -- show the Nous balance and hand off to the portal. Does NOT charge, confirm,
        or track payment (that happens in the browser; the next /topup shows the new balance)."""
        if (withheld := await self._billing_withheld_reply(event, "/topup")) is not None:
            return withheld
        from agent.account_usage_nous import build_credits_view
        view = await _quiet(lambda: asyncio.to_thread(build_credits_view, markdown=True))
        if (reply := _lookup_failure_reply(view)) is not None:
            if await self._send_telegram_command_card(
                event, title="Top up", text=reply,
            ):
                return None
            return reply
        # Drop the helper's 📈 header; we print our own. The portal URL leaves the
        # text entirely: on Telegram it becomes a URL button, never a bare link.
        lines = [_plain_heading(t("gateway.topup.header"))] + _as_items(
            [ln for ln in view.balance_lines if not ln.lstrip().startswith("\U0001F4C8")])
        if view.identity_line:
            lines += ["", view.identity_line]
        links: list[tuple[str, str]] = []
        if view.topup_url:
            links.append(("Open billing portal", view.topup_url))
            lines += ["", t("gateway.topup.hint")]
        text = "\n".join(lines)
        if await self._send_telegram_command_card(
            event, title="Top up", text=text, links=tuple(links),
        ):
            return None
        if view.topup_url:
            lines.insert(-1, t("gateway.topup.portal_link", url=view.topup_url))
            text = "\n".join(lines)
        return text

    async def _handle_billing_command(self, event: MessageEvent) -> str:
        """Handle /billing: bare and ``topup`` are /topup; ``upgrade`` links the plan page (a chat has no plan screen)."""
        sub = (event.get_command_args() or "").strip().lower()
        routes = {"": self._handle_topup_command, "topup": self._handle_topup_command,
                  "upgrade": self._billing_upgrade_reply}
        route = routes.get(sub)
        return t("gateway.topup.billing_usage") if route is None else await route(event)

    async def _billing_withheld_reply(self, event: MessageEvent, command: str) -> str | None:
        """The private-chat pointer to *command* when ``privacy.private_account_usage`` withholds the
        Nous balance and plan from this chat (shared, or a non-owner DM); None to show them. Fetches nothing."""
        view = await asyncio.to_thread(self._account_usage_view, getattr(event, "source", None))
        return t("gateway.usage.private_only", command=command) if view is _AccountView.WITHHELD else None

    async def _billing_upgrade_reply(self, event: MessageEvent) -> str:
        if (withheld := await self._billing_withheld_reply(event, "/billing upgrade")) is not None:
            return withheld
        from agent.subscription_view import build_subscription_state, subscription_manage_url
        state = await _quiet(lambda: asyncio.to_thread(build_subscription_state))
        if (reply := _lookup_failure_reply(state)) is not None:
            return reply
        if state.context == "team":  # team plans belong to the org; there is no personal plan to change
            org = state.org_name or t("cli.subscription.a_team_org")
            return "\n".join((t("cli.subscription.team_header"), t("gateway.topup.team_account", org=org),
                              t("cli.subscription.personal_note")))
        url = subscription_manage_url(state)
        return t("gateway.topup.upgrade_link", url=url) if url else t("gateway.credits.not_logged_in")

    def _context_breakdown_block(self, agent, source, expanded: bool) -> list[str]:
        """/context per-category block (plain text, chars/4 estimate, same engine as /usage).
        Runs in a thread; returns [] and never raises."""
        try:
            from agent.compaction.ui.display import compute_context_details, render_context_breakdown_lines
            try:
                payload = self._session_context_breakdown(agent, source)
            except TranscriptReadError:
                return [history_unreadable()]  # a read failure is not an empty transcript
            if not (payload.get("categories") or []):
                return []
            details = _quiet_sync(lambda: compute_context_details(agent), {"skills": [], "toolsets": []}) if expanded else None
            from agent.context_file_sources import context_file_sources_for_agent, render_context_file_lines
            file_lines = _quiet_sync(lambda: render_context_file_lines(context_file_sources_for_agent(agent)), [])
            return render_context_breakdown_lines(payload, details=details, grid=False) + ([""] + file_lines if file_lines else [])
        except Exception:
            return []

    def _context_breakdown_data(self, agent, source, expanded: bool) -> dict:
        """Return structured category, expanded detail, and file data.

        After a restart, only the conversation transcript is available for a local estimate;
        reconstruct no prompt, tool schema, skill list, or profile-specific file inventory.
        """
        try:
            from agent.compaction.ui.display import compute_context_details
            if agent is None:
                try:
                    session_id = self.session_store.get_or_create_session(source).session_id
                    history = self.session_store.load_transcript(session_id) or []
                except TranscriptReadError:
                    return {"error": "Transcript history is unavailable; a transcript-only estimate cannot be calculated."}
                except Exception:
                    history = []
                if not history:
                    return {"payload": None, "transcript_estimate": None, "files": [],
                            "files_available": False}
                estimate, count = _transcript_estimate(history)
                return {
                    "payload": {"categories": [{
                        "id": "conversation", "label": "Conversation transcript (rough)", "tokens": estimate,
                    }], "estimated_total": estimate},
                    "transcript_estimate": (estimate, count), "files": [], "files_available": False,
                }
            try:
                payload = self._session_context_breakdown(agent, source)
            except TranscriptReadError:
                return {"error": "Transcript history is unavailable; local category estimates are incomplete."}
            details = _quiet_sync(lambda: compute_context_details(agent), None) if expanded else None
            from agent.context_file_sources import context_file_sources_for_agent
            files = _quiet_sync(lambda: context_file_sources_for_agent(agent), None)
            return {"payload": payload, "details": details, "files": files or [],
                    "files_available": files is not None}
        except Exception:
            return {"error": "Local context estimates could not be calculated from the available session data."}

    def _session_context_breakdown(self, agent, source) -> dict:
        """Per-category context estimate (chars/4) for *agent* over the session transcript (sync).
        Raises ``TranscriptReadError`` (unreadable rows must not pass as an empty transcript)."""
        from agent.compaction.ui.display import compute_session_context_breakdown
        store = self.session_store
        try:
            entry = current_pinned_session_entry() or store.get_or_create_session(source)
            history = store.load_transcript(entry.session_id) or []
        except TranscriptReadError:
            raise
        except Exception:
            history = []
        return compute_session_context_breakdown(agent, history)

    def _context_breakdown_lines(self, agent, source) -> list[str]:
        """/usage per-category context breakdown (chars/4 estimate). Returns [] and never raises."""
        from hermes_cli.config_backend import ConfigBackendUnavailable

        try:
            try:
                payload = self._session_context_breakdown(agent, source)
            except TranscriptReadError:
                return [history_unreadable()]
            categories = payload.get("categories") or []
            if not categories:
                return []
            total = payload.get("estimated_total") or 0
            out = [_plain_heading(t("gateway.usage.breakdown_header"))]
            for cat in categories:
                tokens = int(cat.get("tokens") or 0)
                if tokens <= 0:
                    continue
                cat_id = str(cat.get("id") or "")
                label = t(f"gateway.usage.breakdown_cat_{cat_id}")
                if label.endswith(f"breakdown_cat_{cat_id}"):  # missing key: t() echoes it back
                    label = str(cat.get("label") or cat_id)
                pct = round(tokens / total * 100) if total else 0
                row = t("gateway.usage.breakdown_line", label=label, count=_fmt(tokens), pct=f"~{pct}")
                out.append("- " + row.removeprefix("• "))
            return out if len(out) > 1 else []
        except (ConfigBackendUnavailable, Exception):  # health: allow BLE001 -- breakdown is optional, never raises
            # ConfigBackendUnavailable is a SystemExit on purpose (config readers
            # must not fail open to defaults), and building the breakdown reads
            # config through the system prompt's timestamp line. The breakdown is
            # an optional estimate, so it gives way here instead of escaping
            # /usage — the account blocks above already failed closed.
            return []

    async def _handle_usage_command(self, event: MessageEvent) -> str | None:
        """Handle /usage -- token usage for the current session (live or cached agent) plus
        account/credit blocks; ``/usage reset [--force]`` redeems a banked Codex reset credit."""
        source = event.source

        async def _reply(text: str) -> str | None:
            if await self._send_telegram_command_card(event, title="Usage", text=text):
                return None
            return text

        session_key = read_session_key(self, source)
        raw_args = event.get_command_args().strip()
        args = [a.lower() for a in raw_args.split()] if raw_args else []
        wants_reset = bool(args) and args[0] == "reset"
        if args and not wants_reset:
            return await _reply(t("gateway.usage.unknown_subcommand", args=raw_args))

        # Running agent first (mid-turn), then cached agent (between turns).
        agent = self._resident_agent_for(session_key)

        # Opt-in (privacy.private_account_usage): plan, spend and resets go only to the owner in a
        # private chat; elsewhere nothing account-side is fetched and the owner is invited to a DM.
        view = await asyncio.to_thread(self._account_usage_view, source)
        withheld = view is _AccountView.WITHHELD
        if withheld:
            if wants_reset:
                return await _reply(t("gateway.usage.private_only", command="/usage"))
            account_lines, credits_lines = [], [t("gateway.usage.private_only", command="/usage")]
        else:
            blocks = await self._usage_account_blocks(source, session_key, agent, args if wants_reset else None,
                                                      mark_unknown=view is _AccountView.OWNER)
            if isinstance(blocks, str):
                return await _reply(blocks)
            account_lines, credits_lines = blocks

        def _with_account_blocks(lines: list[str]) -> str:
            # Each block is preceded by a blank divider only when something precedes it.
            for block in (account_lines, credits_lines):
                if block:
                    if lines:
                        lines.append("")
                    lines.extend(block)
            return "\n".join(lines)
        if agent and hasattr(agent, "session_total_tokens") and agent.session_api_calls > 0:
            lines = _usage_agent_stats_lines(agent, include_rate_limits=not withheld)
            # Per-category breakdown (chars/4 estimate, same engine as the desktop popover): prompt
            # / tools / skills / memory off the live agent, conversation from the transcript.
            breakdown_lines = await asyncio.to_thread(self._context_breakdown_lines, agent, source)
            if breakdown_lines:
                lines += [""] + breakdown_lines
            return await _reply(_with_account_blocks(lines))

        # No agent at all -- rough count from session history
        session_entry = await read_session_entry(self.async_session_store, source)
        try:
            history = await self.async_session_store.load_transcript(session_entry.session_id)
        except TranscriptReadError:
            return await _reply(history_unreadable())
        if history:
            approx, count = _transcript_estimate(history)
            return await _reply(_with_account_blocks([
                _plain_heading(t("gateway.usage.header_session_info")),
                *_as_items([
                    t("gateway.usage.label_messages", count=count),
                    t("gateway.usage.label_estimated_context", count=_fmt(approx)),
                ]),
                "",
                t("gateway.usage.detailed_after_first"),
            ]))
        if account_lines or credits_lines:
            return await _reply(_with_account_blocks([]))
        return await _reply(t("gateway.usage.no_data"))

    async def _usage_account_blocks(self, source, session_key, agent, reset_args, *, mark_unknown=False):
        """The /usage account blocks ``(account_lines, credits_lines)``, or the ``/usage reset`` reply
        (a str) when *reset_args* is given. *mark_unknown*: say so when the provider reports nothing."""
        # Provider/base_url/api_key for the account-usage fetch: live agent first, else persisted
        # billing data on the SessionDB row so `/usage` still returns account info between turns.
        provider, base_url, api_key = (
            getattr(agent, k, None) if agent else None for k in ("provider", "base_url", "api_key")
        )
        if not provider and getattr(self, "persistence", None) is not None:
            provider, base_url = await self._persisted_billing_route(source)
        if not provider:
            # Fresh or evicted session with no persisted route (e.g. /usage right after login): the
            # route its first turn resolves (``provider: auto`` is the saved login), so account limits
            # such as Codex subscription windows render from on-disk credentials (#15167).
            # The runner composes this from run_turn_prepare's mixin, which ty cannot see from here.
            _model, route = await _quiet(lambda: asyncio.to_thread(
                self._resolve_session_agent_runtime,  # ty: ignore[missing-attribute]
                source=source, session_key=session_key, fallback=False,
            ), (None, {}))
            provider, base_url, api_key = (route.get(k) or None for k in ("provider", "base_url", "api_key"))
        if reset_args is not None:
            if str(provider or "").strip().lower() != "openai-codex":
                return t("gateway.usage.reset_wrong_provider")
            from agent.account_usage import redeem_codex_reset_credit
            result = await asyncio.to_thread(
                redeem_codex_reset_credit, base_url=base_url, api_key=api_key, force="--force" in reset_args[1:],
            )
            return result.message

        # Account usage off the event loop so slow provider APIs don't block the gateway;
        # failures are non-fatal (account_lines stays []).
        if provider and await asyncio.to_thread(self._declares_usage_policy, source, provider):
            # A provider that declares account_usage_policy() is read under its owning profile
            # (its plugin and login), bound inside the worker thread.
            # Rendering reads the same declared policy, so it runs in that scope too.
            def plugin_usage_lines() -> list[str]:
                with self._profile_scope_for_source(source):
                    snapshot = fetch_account_usage(provider, base_url=base_url, api_key=api_key)
                    return render_account_usage_lines(snapshot, markdown=True) if snapshot else []

            account_lines = await _quiet(lambda: asyncio.to_thread(plugin_usage_lines), [])
        else:
            account_snapshot = provider and await _quiet(
                lambda: asyncio.to_thread(fetch_account_usage, provider, base_url=base_url, api_key=api_key)
            )
            account_lines = (
                render_account_usage_lines(account_snapshot, markdown=True) if account_snapshot else []
            )

        # The Nous section (shared with CLI/TUI) after the provider's block, whenever Nous is signed in;
        # its top-up lines only on a Nous route. Fail-open: never break /usage.
        from agent.account_usage_nous import nous_usage_lines
        from agent.billing_links import is_nous_inference_route
        credits_state = getattr(agent, "_credits_state", None) if agent else None
        nous_route = is_nous_inference_route(provider or "", base_url or "")
        credits_lines = await _quiet(lambda: asyncio.to_thread(
            nous_usage_lines, nous_route=nous_route, markdown=True, credits_state=credits_state), [])
        # Window plans: a chat's /topup has no Keep going control, so point the setting at the Portal.
        from agent.plan_limits import portal_wording
        credits_lines = [portal_wording(line) for line in credits_lines]

        if mark_unknown and not account_lines:
            account_lines = [t("gateway.usage.account_unknown", provider=provider or "?")]
        return account_lines, credits_lines

    def _account_usage_view(self, source) -> _AccountView:
        """How much account detail (plan, spend, resets, rate limits) a reply to *source* may carry."""
        if not self._private_account_usage_on(source):
            return _AccountView.OPEN
        return _AccountView.OWNER if self._is_private_owner_chat(source) else _AccountView.WITHHELD

    def _private_account_usage_on(self, source) -> bool:
        """``privacy.private_account_usage`` of the profile that owns *source*. An absent file or key is
        off; a config that cannot be read (user file, managed overlay or config backend) or a
        non-boolean value fails closed (on), so a broken config never exposes account detail in a
        shared chat."""
        from gateway.run import _gateway_config_home
        from hermes_cli import managed_scope
        from hermes_cli.config_backend import ConfigBackendUnavailable
        from hermes_cli.config_effective import load_user_config_effective

        try:
            with self._profile_scope_for_source(source):
                # The effective loader drops a malformed managed overlay silently; an administrator's
                # pinned setting must not vanish with it, so the managed file is read strictly first.
                managed_scope.load_managed_config(strict=True)
                config = load_user_config_effective(_gateway_config_home() / "config.yaml",
                                                    fail_closed=True, backup=False)
            privacy = config.get("privacy")
            value = privacy.get("private_account_usage") if isinstance(privacy, dict) else None
        # ConfigBackendUnavailable is a SystemExit, which ``except Exception`` would let escape.
        except (ConfigBackendUnavailable, Exception):  # health: allow BLE001 -- any unreadable config withholds
            logger.warning("privacy.private_account_usage unreadable; withholding account usage", exc_info=True)
            return True
        if value is None or isinstance(value, bool):
            return value is True
        logger.warning("privacy.private_account_usage is not a boolean (%r); withholding account usage", value)
        return True

    def _is_private_owner_chat(self, source) -> bool:
        """A one-to-one chat with the bot's owner: admin when slash gating is on, any allowed user otherwise."""
        return is_private_chat(source) and policy_for_runner_source(self, source).is_admin(
            getattr(source, "user_id", None))

    async def _persisted_billing_route(self, source):
        """``(provider, base_url)`` from the SessionDB row / most recent route when no agent is resident."""
        async def _rows():
            entry = await read_session_entry(self.async_session_store, source)
            store = self.persistence
            return await store.aio.sessions.get(entry.session_id), await store.aio.usage.recent_route(entry.session_id)
        persisted, recent = await _quiet(_rows, (None, None))
        if recent is not None and recent.route.billing_provider:
            return recent.route.billing_provider, recent.route.billing_base_url
        return (persisted.billing_provider, persisted.billing_base_url) if persisted is not None else (None, None)

    async def _handle_insights_command(self, event: MessageEvent) -> str | None:
        """Handle /insights [N | --days N] [--source S] -- usage insights and analytics."""
        # Normalize Unicode dashes (Telegram/iOS auto-converts -- to em/en dash)
        args = re.sub(r'[\u2012\u2013\u2014\u2015](days|source)', r'--\1', event.get_command_args().strip())
        days, source = 30, None
        parts = args.split()
        i = 0
        while i < len(parts):
            flag, value = parts[i], parts[i + 1] if i + 1 < len(parts) else None
            if flag == "--days" and value is not None:
                try:
                    days = int(value)
                except ValueError:
                    text = t("gateway.insights.invalid_days", value=value)
                    if await self._send_telegram_command_card(
                        event, title="Insights", text=text,
                    ):
                        return None
                    return text
                i += 2
            elif flag == "--source" and value is not None:
                source, i = value, i + 2
            else:
                days = int(flag) if flag.isdigit() else days
                i += 1
        try:
            from agent.insights import InsightsEngine

            def _run_insights():
                from hermes_state_registry import acquire
                db = acquire()
                try:
                    engine = InsightsEngine(db)
                    report = engine.generate(days=days, source=source)
                    text = engine.format_gateway(report)
                    # Rich card + copy pills when the engine offers them; a
                    # duck-typed engine without them still gets the plain text.
                    rich = getattr(engine, "format_gateway_rich", None)
                    summary = getattr(engine, "share_summary", None)
                    html = rich(report) if callable(rich) else None
                    copies: list[tuple[str, str]] = []
                    if callable(summary):
                        copies.append(("Copy share summary", summary(report)))
                    overview = report.get("overview") or {}
                    if overview:
                        copies.append(("Copy exact tokens",
                                       f"{overview.get('total_tokens') or 0:,} tokens"))
                    return text, html, tuple(copies)
                finally:
                    from hermes_state_registry import release_or_close
                    release_or_close(db)

            # Not a bare hop: ``SessionDB()`` resolves ``get_hermes_home()`` at call time, a
            # contextvar set by ``_profile_runtime_scope``; a default-executor hop starts with an
            # EMPTY context and would read the DEFAULT profile's state.db.
            text, html, copies = await self._run_in_executor_with_context(_run_insights)
        except Exception as e:
            logger.error("Insights command error: %s", e, exc_info=True)
            text = t("gateway.insights.error", error=e)
            html, copies = None, ()
        if html is not None and await self._send_telegram_command_card(
            event, title="Insights", html=html, copies=copies,
        ):
            return None
        if await self._send_telegram_command_card(
            event, title="Insights", text=_insights_rich_lines(text),
        ):
            return None
        return text
