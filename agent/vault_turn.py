"""Turn-local tool dispatch: never persisted as a prompt, tool registry, or authority."""

import asyncio
import json
import re
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from uuid import uuid4

NAME = "vault"
KEY = "vault_owner_intent"
_scope = ContextVar("vault_owner_turn", default=None)
_lock = Lock()
_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}\Z")
_VERBS = {
    "open": r"\b(open|launch|show|view)\b|खोल",
    "fill": r"\b(add|store|save|fill|enter|paste)\b|डाल|जोड़|सेव",
    "use": r"\b(use|check|verify)\b|इस्तेमाल|यूज़",
    "rotate": r"\b(rotate|replace|regenerate|change)\b|बदल|रोटेट",
    "list": r"\b(list)\b|लिस्ट",
    "audit": r"\b(audit|history)\b|ऑडिट",
    "consumers": r"\b(consumer|consumers|destinations)\b",
}


class Marker(dict):
    """Typed in-memory marker; JSON restore degrades to an ordinary dict."""


def intent(raw):
    if (
        not isinstance(raw, str)
        or not 1 <= len(raw) <= 420
        or any(q in raw for q in ("\n", "\r", "\x00", "\x60"))
    ):
        return None
    s = raw.strip().casefold()
    if (
        s.startswith(("/", "'", '"', ">"))
        or not re.search(r"\bvault\b|वॉल्ट|वाल्ट", s)
        or re.search(
            r"\b(don't|do not|never|not|if|example|explain|describe|about)\b|मत |नहीं", s
        )
    ):
        return None
    # A conservative raw-message authorization predicate, not an LLM or parser
    # of URLs/aliases. Ambiguous verbs get the read-only Mini App home only.
    verbs = [op for op, v in _VERBS.items() if re.search(v, s)]
    return verbs[0] if len(verbs) == 1 else ("open" if verbs else None)


def origin(source, message_id):
    return tuple(
        str(x or "")
        for x in (
            source.chat_id,
            source.user_id,
            getattr(source, "profile", None),
            getattr(source, "thread_id", None),
            message_id,
        )
    )


def mark_inbound(metadata, adapter, source, message, messages, edit_revision):
    from plugins.platforms.telegram.vault_ui import configuration

    op = intent(getattr(message, "message", None))
    if (
        not op
        or len(messages) != 1
        or edit_revision is not None
        or not getattr(message, "id", None)
        or any(
            getattr(message, k, None)
            for k in ("fwd_from", "via_bot_id", "media", "out", "edit_date", "reply_to")
        )
        or str(getattr(message, "sender_id", "") or "") != str(source.user_id)
    ):
        return
    if configuration(adapter, source):
        metadata[KEY] = Marker(origin=origin(source, message.id), op=op, claimed=False)


class Scope:
    def __init__(self, agent, op, loop, adapter, source, config, message_id):
        self.agent, self.op, self.loop, self.adapter, self.source = (
            agent,
            op,
            loop,
            adapter,
            source,
        )
        self.config, self.message_id = config, message_id
        self.active = True
        self.used = False
        self.registered = False
        self.slot = "/hermes-vault-turn/" + uuid4().hex
        self.lock = Lock()

    async def perform(self, action):
        from plugins.platforms.telegram.vault_ui import configuration, call, deliver

        if not self.active or configuration(self.adapter, self.source) != self.config:
            return {"status": "unavailable"}
        result = await call(self.config, str(self.source.user_id), action, self.op)
        selector = result.get("mini_app")
        if selector:
            if not self.active:
                return {"status": "unavailable"}
            return {
                "status": await deliver(
                    self.adapter, self.source, self.config, selector, self.message_id
                )
            }
        # Only the service's explicit metadata operations may provide rows to the
        # provider. Even if service fields change, do not project raw response fields.
        if self.op == "list" and isinstance(result.get("items"), list):
            return {
                "items": [
                    {
                        k: r[k]
                        for k in ("name", "kind", "last_used", "uses", "allowed_sites")
                    }
                    for r in result["items"][:40]
                ]
            }
        if self.op == "audit" and isinstance(result.get("uses"), list):
            return {
                "uses": [
                    {k: r[k] for k in ("at", "name", "origin", "outcome")}
                    for r in result["uses"][:20]
                ]
            }
        if self.op == "consumers" and isinstance(result.get("consumers"), list):
            return {
                "consumers": [
                    {k: r[k] for k in ("name", "site", "purpose")}
                    for r in result["consumers"][:40]
                ]
            }
        return {"status": "unavailable"}


@contextmanager
def bind(turn, agent):
    # Do not import the platform plugin or inspect credentials on ordinary turns.
    ctx = turn._ctx
    meta = getattr(ctx, "event_metadata", None)
    mark = meta.get(KEY) if isinstance(meta, dict) else None
    if (
        not isinstance(mark, Marker)
        or not getattr(ctx, "inbound_message_id", None)
        or getattr(ctx, "scheduled_heartbeat", False)
        or getattr(ctx, "persist_user_display_kind", None)
        or origin(ctx.source, ctx.inbound_message_id) != tuple(mark["origin"])
        or getattr(agent, "_delegate_role", None) in {"leaf", "orchestrator"}
        or mark["op"] not in _VERBS
    ):
        yield
        return
    from plugins.platforms.telegram.vault_ui import configuration

    adapter = turn._runner._delivery_adapter_for(ctx.source)
    cfg = configuration(adapter, ctx.source)
    loop = getattr(ctx, "_loop_for_step", None)
    with _lock:
        grant = cfg and loop and not mark["claimed"]
        if grant:
            mark["claimed"] = True
    if not grant:
        yield
        return
    scope = Scope(
        agent, mark["op"], loop, adapter, ctx.source, cfg, ctx.inbound_message_id
    )
    from tools.registry import registry, session_tool_scope

    # A preexisting operator plugin must not be shadowed.
    if registry.get_entry(NAME) is not None or NAME in (
        getattr(agent, "valid_tool_names", None) or ()
    ):
        yield
        return
    tok = _scope.set(scope)
    try:
        with session_tool_scope(scope.slot):
            yield
    finally:
        scope.active = False
        try:
            if scope.registered:
                # Do not restore stale whole bundles: a legitimate tool refresh may
                # have updated unrelated names during this authorized turn.
                valid = getattr(agent, "valid_tool_names", None)
                if valid is not None and NAME in valid:
                    agent.valid_tool_names = set(valid) - {NAME}
                registry.deregister(NAME, scope=scope.slot)
        finally:
            _scope.reset(tok)


def get(agent):
    scope = _scope.get()
    return scope if scope and scope.active and scope.agent is agent else None


def offer(agent, defs):
    scope = get(agent)

    def reserved(row):
        return (
            isinstance(row, dict)
            and isinstance(row.get("function"), dict)
            and row["function"].get("name") == NAME
        )

    # A retry can feed the previous provider tool array back through this seam.
    clean = (
        [row for row in defs if not reserved(row)]
        if defs and any(map(reserved, defs))
        else defs
    )
    if scope is None:
        return clean
    props = {"action": {"type": "string", "enum": [scope.op]}}
    required = ["action"]
    if scope.op in {"fill", "use", "rotate"}:
        props["name"] = {
            "type": "string",
            "description": "Non-secret item alias, never a credential.",
        }
        required += ["name"]
    if scope.op == "fill":
        props["kind"] = {"type": "string", "enum": ["login", "token"]}
        required += ["kind"]
    if scope.op == "use":
        props["consumer"] = {
            "type": "string",
            "description": "Configured consumer alias, never a URL.",
        }
        required += ["consumer"]
    base = (
        [row for row in agent.tools or () if not reserved(row)]
        if clean is None
        else clean
    )
    schema = {
        "name": NAME,
        "description": "Perform the owner's explicit private Vault request. Never ask for any secret in chat. Vault opens privately in Telegram for entry or confirmation.",
        "parameters": {
            "type": "object",
            "properties": props,
            "required": required,
            "additionalProperties": False,
        },
    }
    from tools.registry import registry

    def dispatch(args, *, parent_agent=None):
        # Hermes sequential dispatch passes parent_agent; CLI, embedded direct
        # calls, bridges without an agent, and child agents may not borrow it.
        if get(parent_agent) is not scope:
            return {"status": "not authorized"}
        return execute(parent_agent, args)

    with scope.lock:
        if not scope.active:
            return clean
        if not scope.registered:
            registry.register(
                NAME,
                "hermes-vault-private",
                schema,
                dispatch,
                check_fn=lambda: False,
                scope=scope.slot,
            )
            entry = registry.get_entry(NAME, scope=scope.slot)
            if entry is None or entry.handler is not dispatch:
                return clean
            scope.registered = True
        # Stage at request build, after the normal tool snapshot is constructed.
        # Never set agent.tools, pinned schemas, or the system prompt.
        agent.valid_tool_names = set(getattr(agent, "valid_tool_names", None) or ()) | {
            NAME
        }
    return list(base or ()) + [{"type": "function", "function": schema}]


def execute(agent, args):
    scope = get(agent)
    if scope is None or not isinstance(args, dict) or args.get("action") != scope.op:
        return json.dumps({"status": "not authorized"})
    keys = {"action"}
    if scope.op in {"fill", "rotate", "use"}:
        keys.add("name")
    if scope.op == "use":
        keys.add("consumer")
    if scope.op == "fill":
        keys.add("kind")
    if (
        set(args) != keys
        or any(
            not isinstance(args[k], str) or not _ALIAS.fullmatch(args[k])
            for k in keys - {"action"}
        )
        or (scope.op == "fill" and args["kind"] not in {"login", "token"})
    ):
        return json.dumps({"status": "Vault needs non-secret names only"})
    with scope.lock:
        if not scope.active or scope.used:
            return json.dumps({"status": "already requested"})
        scope.used = True
    action = {"op": scope.op} | {k: args[k] for k in keys - {"action"}}
    pending = scope.perform(action)
    try:
        future = asyncio.run_coroutine_threadsafe(pending, scope.loop)
    except RuntimeError:
        pending.close()
        return json.dumps({"status": "unavailable; do not retry automatically"})
    try:
        return json.dumps(future.result(timeout=16))
    except FutureTimeout:
        # Stop any pending local work. A send already handed to Telegram may
        # still land, so report uncertainty rather than suggesting a retry.
        future.cancel()
        return json.dumps({
            "status": "delivery uncertain; check the original DM before asking again"
        })
    except Exception:
        return json.dumps({"status": "unavailable; do not retry automatically"})
