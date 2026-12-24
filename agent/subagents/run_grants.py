"""Owner-issued single-turn grants for delegated audit workers. Never deserialize one from tool input."""
from __future__ import annotations

import re
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Condition, RLock
from types import MappingProxyType
from typing import Callable, Mapping
from urllib.parse import urlsplit

_ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")
_COND = Condition(RLock())
_LIVE = Counter()  # process-wide for simultaneous scoped turns
_BIND_LOCK = RLock()


class GrantError(ValueError):
    """A refused task never silently falls through to inherited routing."""


def _positive(value, name):
    if type(value) is not int or value < 1:
        raise GrantError(f"{name} must be a positive integer")
    return value


def _endpoint(value):
    # Do not log a URL or normalize away a distinct path/origin.
    raw = str(value or "").rstrip("/")
    if not raw or any(c.isspace() or ord(c) < 32 for c in raw):
        raise GrantError("A configured HTTPS endpoint is required")
    try:
        p = urlsplit(raw)
        _port = p.port  # malformed port must not escape with an endpoint-bearing message
    except ValueError:
        raise GrantError("Invalid configured endpoint") from None
    if (p.scheme != "https" or not p.hostname or p.username or p.password or p.query or p.fragment
            or "\\" in raw):
        raise GrantError("Unsupported configured endpoint")
    return raw


@dataclass(frozen=True)
class Route:
    alias: str
    provider: str
    model: str
    base_url: str = field(repr=False)

    def __post_init__(self):
        if not isinstance(self.alias, str) or not _ALIAS.fullmatch(self.alias):
            raise GrantError("Invalid delegation route alias")
        if (not isinstance(self.provider, str) or not _ALIAS.fullmatch(self.provider)
                or self.provider.lower() in {"auto", "custom", "moa", "acp", "openai-codex", "bedrock"}):
            raise GrantError("Invalid configured provider")
        if (not isinstance(self.model, str) or not self.model or len(self.model) > 200
                or any(c.isspace() or ord(c) < 32 for c in self.model)):
            raise GrantError("Invalid configured model")
        object.__setattr__(self, "base_url", _endpoint(self.base_url))

    def check(self, provider, model, url, mode):
        if ((provider, model) != (self.provider, self.model) or _endpoint(url) != self.base_url
                or mode != "chat_completions"):
            raise GrantError("Worker provider, model, endpoint or transport no longer matches its grant")


class RunGrant:
    def __init__(self, routes, *, max_depth: int, max_tasks: int, expires_in: int | None,
                 authorize_route: Callable[[Route], bool], provider_limits: Mapping[str, int] | None = None):
        routes = tuple(routes)
        if not routes or not all(isinstance(r, Route) for r in routes):
            raise GrantError("Supply at least one explicitly authorized route")
        self.routes = MappingProxyType({r.alias: r for r in routes})
        if len(self.routes) != len(routes) or not callable(authorize_route):
            raise GrantError("Duplicate routes or absent authorization")
        limits = {} if provider_limits is None else dict(provider_limits)
        if any(k not in {r.provider for r in routes} for k in limits):
            raise GrantError("A provider capacity must belong to an explicitly granted route")
        self.provider_limits = MappingProxyType({k: _positive(v, "provider capacity") for k, v in limits.items()})
        self.max_depth = _positive(max_depth, "max_depth")
        self.max_tasks = _positive(max_tasks, "max_tasks")
        self.expires = None if expires_in is None else time.monotonic() + _positive(expires_in, "expires_in")
        self.run_id = uuid.uuid4().hex
        self._authorize = authorize_route
        self._claimed = self._active = False
        self._used = 0

    def _live(self):
        if not self._active or (self.expires is not None and time.monotonic() >= self.expires):
            raise GrantError("Delegation grant expired or was revoked")

    def authorize(self, route):
        self._live()
        try:
            ok = self._authorize(route) is True
        except Exception:
            ok = False
        if not ok:
            raise GrantError("Configured route is unavailable or no longer authorized")

    def charge(self, count):
        with _COND:
            self._live()
            if self._used + count > self.max_tasks:
                raise GrantError("Delegation tree task budget exhausted")
            self._used += count


@dataclass(frozen=True)
class RunScope:
    grant: RunGrant
    aliases: frozenset[str]
    depth: int
    route: Route | None = None

    @property
    def run_id(self):
        return self.grant.run_id

    def prompt(self):
        aliases = ", ".join(sorted(self.aliases)) or "none (leaf)"
        return (f"Delegated workers for this run: {aliases}. Use delegate_task tasks[].run_route "
                f"with the exact alias; child_routes may grant a subset to that worker, otherwise it is a leaf. "
                f"The entire tree is limited to {self.grant.max_tasks} tasks, depth {self.grant.max_depth}. "
                "Do not change provider configuration. Results are joined before returning.")

    def child(self, task):
        self.grant._live()
        if self.depth >= self.grant.max_depth:
            raise GrantError("Delegation grant depth exhausted")
        if set(task) - {"goal", "context", "output_schema", "run_route", "child_routes"}:
            raise GrantError("Unsupported scoped task field; only goal, context, output_schema, run_route and child_routes are allowed")
        alias, narrow = task.get("run_route"), task.get("child_routes", [])
        if not isinstance(alias, str) or alias not in self.aliases:
            raise GrantError("Choose a run_route explicitly authorized for this worker")
        if (not isinstance(narrow, list) or len(narrow) > len(self.aliases)
                or not all(isinstance(a, str) and a in self.aliases for a in narrow)):
            raise GrantError("Child route scope must be a subset of the parent grant")
        if narrow and self.depth + 1 >= self.grant.max_depth:
            raise GrantError("Leaf cannot receive further delegation authority")
        route = self.grant.routes[alias]
        self.grant.authorize(route)
        return RunScope(self.grant, frozenset(narrow), self.depth + 1, route)


def scope_of(agent):
    scope = getattr(agent, "_delegate_run_scope", None)
    return scope if isinstance(scope, RunScope) else None


@contextmanager
def bind_run(agent, grant):
    """Trusted host entry only, while holding the session's exclusive turn lease."""
    if getattr(agent, "_delegate_depth", 0) or not isinstance(grant, RunGrant):
        raise GrantError("Only the trusted root turn may bind a grant")
    with _BIND_LOCK:
        if grant._claimed or scope_of(agent) is not None:
            raise GrantError("Delegation grant or parent is already bound")
        grant._claimed = grant._active = True
        scope = RunScope(grant, frozenset(grant.routes), 0)
        agent._delegate_run_scope = scope
    try:
        grant._live()
        yield scope
    finally:
        with _BIND_LOCK, _COND:
            grant._active = False
            if scope_of(agent) is scope:
                del agent._delegate_run_scope
            _COND.notify_all()


def resolve_scoped(scope, tasks, parent):
    """Build the same native TaskRoute as the default backend, never consult global fallback/pool policy."""
    from agent.subagents.config import _resolve_delegation_credentials
    from agent.subagents.routes import TaskRoute

    subs = [scope.child(t) for t in tasks]
    cache, routes = {}, []
    for sub in subs:
        r = sub.route
        if r not in cache:
            cfg = {"provider": r.provider, "model": r.model, "base_url": r.base_url,
                   "api_mode": "chat_completions", "fallback_providers": []}
            try:
                creds = _resolve_delegation_credentials(cfg, parent)
            except Exception:
                # Resolver messages can contain sensitive endpoint or credential details.
                raise GrantError("Could not resolve configured delegation route") from None
            r.check(creds.get("provider"), creds.get("model"), creds.get("base_url"), creds.get("api_mode"))
            if not creds.get("api_key") or creds.get("command") or creds.get("args"):
                raise GrantError("Scoped workers require direct, configured HTTP credentials")
            cache[r] = (creds, cfg)
        creds, cfg = cache[r]
        routes.append(TaskRoute(creds, dict(cfg, _run_scope=sub), label=r.alias, backend="run_grant"))
    return routes


def guard_request(agent, payload, client=None):
    """Recheck the worker, payload and actual SDK endpoint after all request transformations."""
    scope = scope_of(agent)
    if scope is None or scope.route is None:
        return
    r = scope.route
    scope.grant.authorize(r)
    r.check(agent.provider, agent.model, agent.base_url, agent.api_mode)
    if client is not None:
        r.check(agent.provider, agent.model, getattr(client, "base_url", None), agent.api_mode)
    if (payload.get("model", r.model) != r.model or getattr(agent, "_fallback_chain", None)
            or getattr(agent, "acp_command", None)):
        raise GrantError("Delegated request route or fallback differs from its grant")
    extra = payload.get("extra_body") or {}
    if not isinstance(extra, dict) or any(k not in {
            "provider", "reasoning", "include_reasoning", "top_k", "min_p", "repetition_penalty",
            "usage", "session_id", "response_format"} for k in extra):
        raise GrantError("Scoped request has unsupported provider body controls")
    if ("provider" in extra and (not isinstance(extra["provider"], dict)
            or set(extra["provider"]) - {"allow_fallbacks", "max_price"}
            or extra["provider"].get("allow_fallbacks") is not False
            or not isinstance(extra["provider"].get("max_price"), dict)
            or any(v != 0 for v in extra["provider"]["max_price"].values()))):
        raise GrantError("Unapproved provider routing override")
    if (any(k in payload for k in ("base_url", "provider", "models", "route", "plugins", "fallbacks",
            "fallback", "fallback_providers", "web_search", "web_search_options", "preset", "audio"))
            or payload.get("extra_query") or payload.get("modalities", ["text"]) != ["text"]
            or any(not isinstance(t, dict) or t.get("type") != "function" for t in payload.get("tools") or [])):
        raise GrantError("Delegated request contains an unapproved route or server tool")


def _progress(agent, event):
    cb = getattr(agent, "tool_progress_callback", None)
    if callable(cb):
        try:
            cb(event)
        except Exception:
            pass  # display never grants or denies capacity


@contextmanager
def provider_slot(agent, kwargs):
    scope = scope_of(agent)
    if scope is None or scope.route is None:
        yield
        return
    from agent.subagents.config import _get_max_concurrent_children, _get_max_concurrent_per_model
    from tools.delegate_tool_lanes import try_acquire_lane, release_lane

    guard_request(agent, kwargs)
    host_cap, lane_cap = _get_max_concurrent_children(), _get_max_concurrent_per_model()
    r, grant = scope.route, scope.grant
    key, provider_key = (r.provider, r.model), ("provider", r.provider)
    provider_cap = grant.provider_limits.get(r.provider)
    waited = False
    while True:
        with _COND:
            grant._live()
            if getattr(agent, "_interrupt_requested", False) is True:
                raise GrantError("Scoped worker interrupted before provider dispatch")
            if (_LIVE["all"] < host_cap and (provider_cap is None or _LIVE[provider_key] < provider_cap)
                    and try_acquire_lane(key, lane_cap)):
                _LIVE["all"] += 1
                _LIVE[provider_key] += 1
                break
            if waited:
                # Native lane releases outside a scoped request do not signal this condition.
                _COND.wait(timeout=0.2)
                continue
        _progress(agent, "subagent.waiting")  # external callbacks must not execute under a quota lock
        waited = True
    try:
        if waited:
            _progress(agent, "subagent.start")
        guard_request(agent, kwargs)
        yield
    finally:
        with _COND:
            release_lane(key)
            for k in ("all", provider_key):
                _LIVE[k] -= 1
                if not _LIVE[k]:
                    del _LIVE[k]
            _COND.notify_all()


def granted_tool_schema(agent, definitions):
    """Project run-only fields into the outbound definitions, including older pinned sessions; never persist."""
    scope = scope_of(agent)
    if scope is None or not isinstance(definitions, list):
        return definitions
    out = []
    for tool in definitions:
        f = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(f, dict) or f.get("name") != "delegate_task":
            out.append(tool)
            continue
        fn = dict(f)
        params = dict(fn.get("parameters") or {})
        props = dict(params.get("properties") or {})
        tasks = dict(props.get("tasks") or {})
        items = dict(tasks.get("items") or {})
        fields = {k: v for k, v in (items.get("properties") or {}).items()
                  if k in {"goal", "context", "output_schema"}}
        fields.update(run_route={"type": "string", "enum": sorted(scope.aliases)},
                      child_routes={"type": "array", "items": {"type": "string", "enum": sorted(scope.aliases)}})
        tasks.update(description="One entry per scoped audit worker; executor limits apply independently.",
                     items={**items, "properties": fields, "required": ["goal", "run_route"]})
        fn.update(description=scope.prompt(), parameters={**params, "properties": {"tasks": tasks},
                                                         "required": ["tasks"]})
        if scope.aliases:
            out.append({**tool, "function": fn})
    return out
