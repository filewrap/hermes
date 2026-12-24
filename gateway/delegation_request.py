"""One authenticated Telegram request can narrow delegation for its own turn only.

The marker exists only on the in-process inbound event. Serialized metadata is
not authority: restored, replayed, or manually constructed turns must ask again.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextlib import contextmanager
from threading import Lock

KEY = "owner_delegation_request"
_PREFIX = "delegate this run:"
_USAGE = (
    "Use one line: Delegate this run: use audit,check; depth 2; up to 50 workers; "
    "free only\nThen write the task on the next line. For a named paid route, "
    "replace ‘free only’ with ‘configured rates’."
)


class GrantRefused(ValueError):
    """Safe to show to the user; never contains tool or transport secrets."""


class _OwnerRequest(dict):
    # JSON-compatible for event persistence, but JSON round trips intentionally
    # lose the type. Validation at consume time is independent of this marker.
    pass


_claim_lock = Lock()


def _origin(source, message_id):
    return tuple(
        str(value or "")
        for value in (
            getattr(source, "profile", None),
            getattr(source, "chat_id", None),
            getattr(source, "user_id", None),
            getattr(source, "thread_id", None),
            message_id,
        )
    )


def _owner(adapter, source):
    actor = str(getattr(source, "user_id", "") or "")
    platform = getattr(source, "platform", None)
    if (
        getattr(platform, "value", platform) != "telegram"
        or getattr(source, "chat_type", "") not in {"dm", "private", "direct"}
        or not actor
        or actor != str(getattr(source, "chat_id", "") or "")
        or getattr(source, "is_bot", False)
    ):
        return False
    try:
        return adapter._is_owner_user(actor, source=source) is True
    except Exception:
        return False


def mark_inbound(metadata, *, adapter, source, message, messages, edit_revision):
    # Never parse the model-facing message (it may contain documents, quotes,
    # transcription, forwarded content, injected context or webpage text).
    raw = getattr(message, "message", None)
    if not isinstance(raw, str) or not raw.casefold().startswith(_PREFIX):
        return
    # Mark all explicit requests as such so an unreadable/lost request cannot
    # accidentally fall back to ordinary delegation.
    metadata[KEY] = None
    if (
        len(messages) != 1
        or edit_revision is not None
        or getattr(message, "fwd_from", None)
        or getattr(message, "via_bot_id", None)
        or getattr(message, "out", False)
        or getattr(message, "media", None)
        or not getattr(message, "id", None)
        or not _owner(adapter, source)
    ):
        return
    if str(getattr(message, "sender_id", "") or "") != str(source.user_id):
        return
    header, _, task = raw.partition("\n")
    metadata[KEY] = _OwnerRequest(
        origin=_origin(source, message.id), header=header, has_task=bool(task.strip())
    )


def _parse(header):
    pattern = (
        r"delegate this run:\s*use\s+([A-Za-z0-9._-]+(?:\s*,\s*[A-Za-z0-9._-]+)*)"
        r"\s*;\s*depth\s+([1-9][0-9]*)\s*;\s*up to\s+([1-9][0-9]*)\s+workers?"
        r"\s*;\s*(free only|configured rates)\s*[.]?\s*"
    )
    m = re.fullmatch(pattern, header, flags=re.IGNORECASE | re.ASCII)
    if not m:
        raise GrantRefused(_USAGE)
    aliases = tuple(s.strip() for s in m.group(1).split(","))
    if len(aliases) != len(set(aliases)):
        raise GrantRefused("Name each route only once.")
    try:
        return (
            aliases,
            int(m.group(2)),
            int(m.group(3)),
            m.group(4).lower() == "free only",
        )
    except ValueError:
        raise GrantRefused(_USAGE) from None


def _route(config, alias, *, free):
    from agent import strict_free_policy
    from agent.subagents.run_grants import Route

    try:
        entries = config["delegation"]["backends"]["model_map"]["options"]
    except (KeyError, TypeError):
        entries = None
    if not isinstance(entries, list):
        raise GrantRefused("This profile has no configured model-map routes.")
    rows = [
        row for row in entries if isinstance(row, Mapping) and row.get("name") == alias
    ]
    if len(rows) != 1:
        raise GrantRefused(
            "Each requested alias must name exactly one configured model-map route."
        )
    row = rows[0]
    # Do not flatten/remove a configured restrictive persona, toolset, provider
    # policy, fallback, custom credential or access-program opt-in to fit this mode.
    core = {"name", "description", "provider", "model", "base_url", "api_mode"}
    if any(k not in core and v not in (None, "", False, []) for k, v in row.items()):
        raise GrantRefused(
            "This route has additional settings that scoped delegation cannot preserve."
        )
    p, m, u = (row.get(k) for k in ("provider", "model", "base_url"))
    if not all(isinstance(v, str) and v and v == v.strip() for v in (p, m)):
        raise GrantRefused("The route must name its provider and model explicitly.")
    if free and not strict_free_policy.enabled():
        raise GrantRefused(
            "Free-only pricing is not enforced on this host; no worker was started."
        )
    if (
        not u
        and p == "openrouter"
        and m == strict_free_policy.OPENROUTER_MODEL
        and strict_free_policy.enabled()
    ):
        u = strict_free_policy.OPENROUTER_BASE_URL
    if not u:
        root = config.get("model")
        if isinstance(root, Mapping) and root.get("provider") == p:
            u = root.get("base_url")
    if not isinstance(u, str) or not u or u != u.strip():
        raise GrantRefused(
            "Set an explicit base URL on the named model-map route before using it here."
        )
    if row.get("api_mode", "chat_completions") != "chat_completions":
        raise GrantRefused(
            "This configured route is not a supported direct chat-completions endpoint."
        )
    if not isinstance(row.get("description"), str) or not row["description"].strip():
        raise GrantRefused("The model-map option needs a description.")
    try:
        strict_free_policy.validate_route(p, m, u)
    except strict_free_policy.StrictFreeOnlyError:
        raise GrantRefused(
            "This route is outside the host’s enforced free-only policy."
        ) from None
    return Route(alias, p, m, u)


def _claim(turn, mark):
    ctx, source = turn._ctx, turn._ctx.source
    if (
        not isinstance(mark, _OwnerRequest)
        or not getattr(ctx, "inbound_message_id", None)
        or tuple(mark.get("origin", ())) != _origin(source, ctx.inbound_message_id)
        or getattr(ctx, "scheduled_heartbeat", False)
        or getattr(ctx, "persist_user_display_kind", None)
    ):
        raise GrantRefused(
            "This request is not an original owner message. Send it as a new Telegram DM."
        )
    try:
        adapter = turn._runner._delivery_adapter_for(source)
    except Exception:
        adapter = None
    if not _owner(adapter, source):
        raise GrantRefused("Only the current owner can grant delegation for this turn.")
    with _claim_lock:
        if mark.get("claimed"):
            raise GrantRefused(
                "This delegation request was already consumed. Send a new request."
            )
        mark["claimed"] = True
    if not mark.get("has_task"):
        raise GrantRefused(_USAGE)
    aliases, depth, count, free = _parse(mark["header"])
    from agent.subagents.run_grants import RunGrant

    routes = tuple(_route(ctx.user_config, name, free=free) for name in aliases)

    def authorized(route):
        try:
            return (
                route in routes
                and _owner(adapter, source)
                and _route(ctx.user_config, route.alias, free=free) == route
            )
        except (GrantRefused, TypeError, ValueError):
            return False

    try:
        return RunGrant(
            routes,
            max_depth=depth,
            max_tasks=count,
            expires_in=None,
            authorize_route=authorized,
        )
    except (TypeError, ValueError):
        raise GrantRefused(
            "The requested delegation settings are not supported; no worker was started."
        ) from None


@contextmanager
def for_turn(turn, agent):
    data = turn._ctx.event_metadata
    if not isinstance(data, dict) or KEY not in data:
        yield None
        return
    from agent.subagents.run_grants import bind_run

    grant = _claim(turn, data[KEY])
    with bind_run(agent, grant) as scope:
        yield scope.prompt()


def run_scoped_conversation(turn, agent, api_message, kwargs):
    """On ordinary messages, preserve call arguments and errors exactly as before."""
    metadata = getattr(turn._ctx, "event_metadata", None)
    if not isinstance(metadata, dict) or KEY not in metadata:
        return agent.run_conversation(api_message, **kwargs)
    from contextlib import ExitStack
    from agent.subagents.run_grants import GrantError

    with ExitStack() as cleanup:
        try:
            if not isinstance(api_message, str):
                raise GrantRefused("Send this request as a new, text-only Telegram DM.")
            prompt = cleanup.enter_context(for_turn(turn, agent))
        except (GrantRefused, GrantError) as exc:
            return {
                "final_response": str(exc),
                "failed": True,
                "completed": False,
                "failure_reason": "delegation_grant_refused",
                "error": str(exc),
                "messages": kwargs.get("conversation_history", []),
            }
        # Keep the original user message in history, not the host's per-turn instructions.
        options = dict(kwargs)
        options.setdefault(
            "persist_user_message", turn._ctx.title_user_message or api_message
        )
        return agent.run_conversation(
            f"{api_message}\n\n[Delegation for this turn]\n{prompt}", **options
        )
