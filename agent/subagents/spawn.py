#!/usr/bin/env python3
"""
Delegate Tool -- Subagent Architecture

Spawns child AIAgent instances with a fresh conversation, their own task_id
(terminal session, file-ops cache), the parent's toolsets minus child-blocked
tools, and a focused system prompt (goal and context are the first user turn). Single-task and
batch (parallel) modes; top-level model calls run in the background while
orchestrator children wait for their own workers. The parent only ever sees
the delegation call and the summary result, never the child's intermediate
tool calls or reasoning.
"""

import logging
import time
import weakref
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional

from tools.terminal_tool import set_approval_callback as _set_subagent_approval_cb
from utils import is_truthy_value

logger = logging.getLogger(__name__)

# The delegate_tool_* siblings hold the pieces split out of this module; the names this module's code uses, and the
# ones callers reach as ``agent.subagents.spawn.<name>``, are imported here. Config readers are patched in their owner,
# ``agent.subagents.config``. Mutable flag globals live only in their owning module.
from agent.child_identity import ChildIdentity
from agent.prompt_cache_lifecycle.miss import bind_child_root
from agent.prompt_cache_scope import conversation_id, sibling_cache_scope
from agent.subagents import config as delegate_tool_config
from agent.subagents.auto_resume import refuse_waiting_duplicates
from agent.subagents.dispatch_receipts import admit
from agent.subagents import live_log  # called through its owner so a rebinding of live_log.create_live_transcripts applies
from agent.subagents.child_run import (
    _ChildRun, _attach_child, _build_child_goal_message, _close_child, _detach_child, _build_result_entry, _dump_subagent_timeout_diagnostic, _fabricated_entry,
    _lease_child_credential, _merge_late_steer, _register_child, _reserve_child_transcript, _Heartbeat, _validate_child_output_schema,
)
from agent.subagents.config import (
    _DEFAULT_MAX_CONCURRENT_CHILDREN, _get_child_timeout, _get_max_async_children, _get_max_concurrent_children,
    _get_max_concurrent_per_model, _get_max_spawn_depth, _get_oneshot_max_children, _get_orchestrator_enabled,
    _get_rate_limit_max_retries, _get_subagent_approval_callback, _get_worker_model_fallback, _get_worker_models,
    _get_worktree_isolation,
    _inherit_parent_capabilities, _load_config, _merge_request_overrides, _resolve_child_credential_pool,
    _resolve_child_runtime, _resolve_delegation_credentials,
    _subagent_auto_approve, _subagent_auto_deny,
)
from agent.subagents.batch import (
    _Batch, _announce_batch, _capture_origin, _release_unstarted_child, _run_batch, _settle_refused_transcripts,
)
from agent.subagents.progress import (
    SUBAGENT_FAILURE_STATUSES, _build_child_progress_callback,
    _build_child_system_prompt, _clean_error_text, _emit_parent_console, _quiet, _resolve_workspace_hint,
    _safe_progress, format_batch_tag, format_subagent_failure_line,
)
from agent.subagents.registry import (
    _CONTROL_ACTIONS, StoppedBeforeStart, _active_subagents, _active_subagents_lock, _capture_gateway_steer_authority,
    _claim_queued_start, _forget_queued_subagent, _handle_control_action, _is_descendant_of, _owns_subagent_record, _register_subagent,
    _unregister_subagent, get_subagent_attribution, interrupt_subagent, is_spawn_paused, list_active_subagents, set_spawn_paused,
    steer_subagent,
)
from tools.delegate_tool_tasks import (
    _MAX_TASK_IMAGES, _coerce_task_images, _coerce_task_schemas, _normalize_task_images, _normalize_task_list,
    continue_route_refusal,
)
from agent.inline_tool_executors import share_preview_bridge
from agent.subagents.resumable import refused_start
from agent.subagents.tuning import pin_child_service_tier
from agent.subagents.toolsets import (
    DELEGATE_BLOCKED_TOOLS, _expand_parent_toolsets, _resolve_child_toolsets, _strip_blocked_tools, child_role,
    profile_tool_limits,
)
from agent.subagents.results import (
    _apply_summary_budget, _build_child_preserving_parent_tools, _run_child_lifecycle, _summarize_tool_arguments,
    session_reset_epoch,
)
from tools.registry import tool_error
from agent.subagents.run_grants import GrantError, RunScope, resolve_scoped, scope_of

_ROLES = frozenset({"leaf", "orchestrator"})


def _parent_live_home(parent_agent: Any) -> Optional[Path]:
    """Resolve the live transcripts' profile home from parent-owned state.

    The parent's storage handle is bound to its profile, so the handle's
    profile directory IS the home. Returns None when the parent exposes no
    usable handle — the caller then falls back to the ambient resolve, which
    is exactly the #91996 failure mode, so the skip is logged rather than
    silent.
    """
    persistence = getattr(parent_agent, "persistence", None)
    parent_home = getattr(getattr(persistence, "scope", None), "profile_dir", None)
    # Concrete str/Path only — NOT the os.PathLike protocol: MagicMock (and any
    # duck-typed test double) registers __fspath__ and so IS PathLike, which is
    # how a Mock "home" slipped through and transcripts landed at
    # str(<MagicMock>) paths (PR #131931 side-effect screen).
    if isinstance(parent_home, (str, Path)):
        return Path(parent_home)
    if persistence is not None:
        logger.debug(
            "delegate_task: parent persistence.scope.profile_dir is %r (not a str/Path); "
            "live-transcript home pinning skipped, falling back to ambient "
            "HERMES_HOME resolve (transcripts may land in a different profile, #91996)",
            parent_home,
        )
        return None
    logger.warning(
        "delegate_task: parent agent exposes no persistence handle; live-transcript "
        "home pinning skipped, falling back to ambient HERMES_HOME resolve "
        "(transcripts may land in a different profile, #91996)"
    )
    return None


# Nested delegation is granted by depth/role in _build_child_agent, never by the
# model naming toolsets (there is no model-facing toolsets argument).
def _normalize_role(r: Optional[str]) -> str:
    """'leaf' | 'orchestrator'; None/empty/unknown -> 'leaf' (unknown warns)."""
    r_norm = str(r).strip().lower() if r else "leaf"
    if r_norm not in _ROLES:
        logger.warning("Unknown delegate_task role=%r, coercing to 'leaf'", r)
        return "leaf"
    return r_norm


def _get_allow_model_selection() -> bool:
    """Whether delegate_task tasks may carry a per-task ``model`` field.

    Config key: delegation.allow_model_selection (bool, default False).
    Off by default — subagents inherit the parent model unless the user opts
    in, since per-task model routing can send work to a more expensive model
    than expected.
    """
    cfg = _load_config()
    return is_truthy_value(cfg.get("allow_model_selection"), default=False)


def _resolve_task_model_creds(model_name: str, parent_agent, base_creds: dict) -> dict:
    """Resolve a per-task model NAME to a full credential bundle.

    Ported (adapted) from Kilo-Org/kilocode#11786: the agent names a model
    ("opus", "gpt-5", "glm") and we resolve it leniently — provider is
    *resolved, not dictated*. Reuses the existing aggregator-aware
    ``model_switch.switch_model()`` pipeline (the same resolution chain the
    ``/model`` command uses) so name matching, vendor/model slug conversion,
    fuzzy aliasing, and cross-provider fallback all come for free instead of
    being reinvented here.

    Resolution anchors on the parent agent's current provider/credentials, so
    a bare name like "opus" stays on the parent's aggregator when available.
    On failure, raises ValueError with the resolver's message so the caller can
    surface a clear per-task error rather than silently falling back to the
    default model (which would mask the agent's intent).

    Returns a creds dict shaped like ``_resolve_delegation_credentials`` output
    (model / provider / base_url / api_key / api_mode), starting from
    ``base_creds`` and overriding only the fields the switch resolves.
    """
    name = (model_name or "").strip()
    if not name:
        return base_creds

    from hermes_cli.model_switch import switch_model

    parent_provider = getattr(parent_agent, "provider", "") or ""
    parent_model = getattr(parent_agent, "model", "") or ""
    parent_base_url = getattr(parent_agent, "base_url", "") or ""
    parent_api_key = getattr(parent_agent, "api_key", "") or ""

    # Pull user/custom provider config so user-defined endpoints resolve too.
    user_providers = {}
    custom_providers = None
    try:
        from cli import CLI_CONFIG

        user_providers = CLI_CONFIG.get("providers") or {}
        custom_providers = CLI_CONFIG.get("custom_providers")
    except Exception:
        logger.debug("CLI_CONFIG unavailable for delegation providers", exc_info=True)
        try:
            from hermes_cli.config import load_config

            _full = load_config()
            user_providers = _full.get("providers") or {}
            custom_providers = _full.get("custom_providers")
        except Exception:
            logger.debug("delegation provider config unreadable; using no user providers", exc_info=True)

    result = switch_model(
        raw_input=name,
        current_provider=parent_provider,
        current_model=parent_model,
        current_base_url=parent_base_url,
        current_api_key=parent_api_key,
        is_global=False,
        user_providers=user_providers,
        custom_providers=custom_providers,
    )

    if not result.success:
        raise ValueError(
            result.error_message
            or f"Could not resolve model '{name}' for this subagent."
        )

    # Fork adaptation: the fork's switch pipeline soft-accepts unknown bare
    # names on aggregators (an unverifiable id passes through verbatim), so a
    # name it never resolved would otherwise reach the child and fail at API
    # time with an opaque provider error. Treat a verbatim passthrough of a
    # bare name as unresolvable — but only when the parent's own model id is
    # slash-namespaced (aggregators route `vendor/model`; native providers and
    # flat-namespace resellers take bare ids, so their verbatim names stand).
    # A name the switch actually resolved (alias, vendor slug, or a
    # transformation like "gpt-5" -> "openai/gpt-5") is never caught here.
    if (
        not result.resolved_via_alias
        and result.model_info is None
        and "/" not in name
        and ":" not in name
        and result.new_model == name
        and "/" in parent_model
    ):
        raise ValueError(f"Could not resolve model '{name}' for this subagent.")

    creds = dict(base_creds)
    creds["model"] = result.new_model or creds.get("model")
    # Only override provider/credentials when the resolved provider actually
    # differs from the parent — when it's the same aggregator, keep the
    # inherited credential bundle (None values) so _build_child_agent's parent
    # inheritance path handles auth, matching the no-override default.
    if result.target_provider and result.target_provider != parent_provider:
        creds["provider"] = result.target_provider
        creds["base_url"] = result.base_url or None
        creds["api_key"] = result.api_key or None
        creds["api_mode"] = result.api_mode or None
    return creds


def _open_child_session_db(parent_agent) -> Any:
    """DEDICATED store handle for the child, or None: the parent's handle can be closed by its own lifecycle while
    a background child still flushes (transcript silently dropped). It MUST open the same store as the parent's
    handle (non-launch profiles), else lineage / session_search break; released by the child's close() via
    _owns_session_db."""
    # Each child gets a DEDICATED reference on the store instead of the parent's live object. The parent's
    # handle is owned by the parent's lifecycle (cron run_job's finally block, gateway session end, /new)
    # and can be closed while a fire-and-forget background child is still flushing on a daemon thread —
    # every subsequent flush then hits the closed handle and the child's transcript is silently dropped
    # (#81267). It MUST open the parent's profile: parents can hold non-default per-profile stores
    # (tui_gateway opens one per non-launch profile), and the current home's store would take the child's
    # transcript into the launch profile's db, breaking parent_session_id lineage and session_search. A store
    # handle names its profile; a store object reached through a wrapper names its file by ``db_path``.
    from agent.runtime_session_store import RuntimeSessionStore, WorkerPersistenceError, is_worker_process
    parent_session_db = getattr(parent_agent, "_session_db", None)
    if is_worker_process() or isinstance(parent_session_db, RuntimeSessionStore):
        # Missing db_path on a scoped store is NOT permission to open the launch profile: the
        # owner reserves the child's row and execution under the parent's own (#141793).
        if not isinstance(parent_session_db, RuntimeSessionStore):
            raise WorkerPersistenceError('worker_child_registration_required')
        from agent.runtime_session_child import reserve_child_store
        return reserve_child_store(parent_session_db, persistence=getattr(parent_agent, "persistence", None))
    if parent_session_db is None:
        return None
    with _quiet("subagent: failed to open dedicated session store; child persistence disabled", exc_info=True):
        from persistence_assembly import Persistence, open_persistence, profile_scope
        parent_persistence = getattr(parent_agent, "persistence", None)
        if isinstance(parent_session_db, Persistence):
            scope = parent_session_db.scope
        elif isinstance(parent_persistence, Persistence):
            # A wrapper with no db_path (the hermes_state stand-in) beside the handle it forwards to.
            scope = parent_persistence.scope
        else:
            _parent_db_path = getattr(parent_session_db, "db_path", None)
            scope = profile_scope(home=Path(_parent_db_path).parent) if _parent_db_path is not None else profile_scope()
        return open_persistence(scope, eager=True)
    return None

def _open_child_persistence(child_session_db) -> Any:
    """The storage interface handle of a dedicated child store, which is the store itself; None beside a worker
    child's owner-reserved store, which has no store of its own."""
    from persistence_assembly import Persistence
    return child_session_db if isinstance(child_session_db, Persistence) else None


def _apply_child_cache_ttl(child) -> None:
    """A delegated child never uses the 1h cache tier. The tier is priced for a person who steps
    away between turns (2x write vs 1.25x for 5m, #14971); a subagent calls every few seconds for
    minutes and is gone, so it pays the 2x on every tool result and never collects the retention.
    Caching itself stays exactly as configured (disabled stays disabled)."""
    if getattr(child, "_cache_ttl", None) == "1h":
        child._cache_ttl = "5m"

_CHILD_CAP_MIN = 16_000  # below this a child compresses on every call; treat as a config error


def _child_compression_cap_tokens(raw) -> int | None:
    """Validated ``delegation.compression_threshold_tokens``: an int >= 16000, or None for "no cap".

    Unset / ``0`` / ``false`` / ``null`` mean no subagent-specific cap: the child compacts at the
    same ratio trigger as everyone else (0.50 x window). A bool ``true`` (YAML) would coerce to 1
    and make every call compress; a string like ``"200k"`` would silently read as no cap. Both are
    config errors: warn and treat as unset so a typo never changes compaction behaviour."""
    if raw is None or raw is False or raw == 0:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or int(raw) < _CHILD_CAP_MIN:
        logger.warning(
            "delegation.compression_threshold_tokens=%r is not a token count >= %d; ignoring it "
            "(children keep the ratio trigger).", raw, _CHILD_CAP_MIN,
        )
        return None
    return int(raw)


def _apply_child_compression_cap(child, delegation_cfg: dict) -> None:
    """Pin the child's brief through compaction, then the optional absolute cap on its compaction trigger, ``delegation.compression_threshold_tokens``
    (lower of it and any global ``compression.threshold_tokens``). Off by default: a 1M-window child
    compacts where its parent does. The compressor applies the cap on first window resolution, which
    happens after construction, so setting it here is exactly equivalent to config."""
    from agent.compaction.context_compressor import ContextCompressor

    cc = getattr(child, "context_compressor", None)
    if not isinstance(cc, ContextCompressor):
        return
    cc.pin_task_turn = True  # the brief (goal, context, output contract) is the first user turn
    cap = _child_compression_cap_tokens((delegation_cfg or {}).get("compression_threshold_tokens"))
    if cap is None:
        return
    existing = cc.threshold_tokens_cap
    cc.threshold_tokens_cap = min(cap, existing) if isinstance(existing, int) and existing > 0 else cap
    if cc._threshold_tokens is not None:  # already resolved: re-clamp now
        cc._apply_threshold_tokens_cap()


def _base_system_prompt(built: Optional[dict[tuple, str]], **inputs: Any) -> str:
    """``_build_child_system_prompt(**inputs)``, built once per distinct *inputs* in *built*, the caller's own
    fan-out. Each build re-reads the workspace's context files behind the read guard, once per sibling otherwise."""
    if built is None:
        return _build_child_system_prompt(**inputs)
    key = tuple(sorted(inputs.items()))
    if key not in built:
        built[key] = _build_child_system_prompt(**inputs)
    return built[key]


def _build_child_agent(
    task_index: int,
    goal: str,
    context: Optional[str],
    toolsets: Optional[list[str]],
    model: Optional[str],
    max_iterations: int,
    task_count: int,
    parent_agent,
    # Credential overrides from delegation config
    override_provider: Optional[str] = None,
    override_base_url: Optional[str] = None,
    override_api_key: Optional[str] = None,
    override_api_mode: Optional[str] = None,
    override_request_overrides: Optional[dict[str, Any]] = None,

    # ACP transport overrides from trusted delegation config.
    override_acp_command: Optional[str] = None,
    override_acp_args: Optional[list[str]] = None,
    # Configuration block that owns the selected provider/model route. Internal
    # callers such as /review pass auxiliary.review here so fallback policy is
    # not accidentally read from the general delegation block.
    routing_cfg: Optional[dict[str, Any]] = None,
    # Legacy; accepted for wire compat but ignored (capability is depth-derived).
    role: str = "leaf",
    # Per-task route from the delegation provider (agent/subagents/routes.py): a reasoning
    # effort that beats delegation.reasoning_effort, and the profile home the child runs as.
    override_reasoning_effort: Any = None,
    profile_home: Optional[Path] = None,
    override_service_tier: Optional[str] = None,  # a route's checked speed tier (agent/subagents/tuning.py)
    route_instructions: Optional[str] = None,  # a route's standing instructions (system prompt addendum)
    route_toolsets: Optional[list[str]] = None,  # a route's toolset cap, used when no explicit toolsets are given
    # action='continue' rebuilds a finished child under its own id and session (agent/subagents/continuation.py).
    subagent_id: Optional[str] = None,
    session_id: Optional[str] = None,
    expect_endpoint: Optional[tuple] = None,  # endpoint_identity it first ran on; a different one refuses
    base_prompts: Optional[dict[tuple, str]] = None,  # one fan-out's base prompts by exact input (_base_system_prompt)
    sender_id: Optional[str] = None,  # who asked, when the parent agent may be someone else's (/review)
    delegated_from: Optional[str] = None,  # the session a continued child was first delegated from
    exact_toolsets: bool = False,  # lifecycle exact narrowing: no inherited MCP toolsets
    blocked_tools: tuple[str, ...] = (),  # lifecycle per-tool block, enforced in child tool resolution
):
    """Build (don't run) a child AIAgent on the main thread. override_* (from delegation config) replace parent
    inheritance so children can run on a different provider:model pair. ``profile_home`` builds (and later runs,
    see ``_ChildRun.await_child``) the child inside that profile's scope; it never shares the parent's pool."""
    import uuid as _uuid
    from run_agent import AIAgent
    from agent.delegation_context import delegated_child_context
    from agent.subagents.resumable import endpoint_identity
    from agent.subagents.routes import delegated_profile_scope, leaves_profile  # health: allow PLC0415 -- lazy before this PR too: routes loads the delegation registry
    # Role is depth-derived: a child may delegate iff the kill switch is on and
    # depth budget remains below max_spawn_depth. The `role` arg is ignored.
    child_depth = getattr(parent_agent, "_delegate_depth", 0) + 1
    parent_scope = scope_of(parent_agent)
    child_scope = routing_cfg.get("_run_scope") if isinstance(routing_cfg, dict) else None
    if parent_scope is not None:
        if (not isinstance(child_scope, RunScope) or child_scope.grant is not parent_scope.grant
                or child_scope.depth != parent_scope.depth + 1 or profile_home is not None
                or subagent_id is not None or not child_scope.aliases.issubset(parent_scope.aliases)):
            raise GrantError("A scoped worker must be built from its admitted task")
        child_scope.grant.authorize(child_scope.route)
        # Passive, host-narrowed worker surface; no secondary agents, shell, or config writes.
        route_toolsets = ["nanobot_readonly_noweb"] + (["delegation"] if child_scope.aliases else [])
        toolsets = None
    max_spawn = parent_scope.grant.max_depth if parent_scope else _get_max_spawn_depth()
    # A route's toolset cap is the whole tool list its author wrote: it promotes to orchestrator only when it names
    # the delegation toolset itself. A continued child's saved toolsets (the only other explicit list) carry
    # delegation exactly when it was an orchestrator, so the same rule keeps a capped leaf a leaf on continue.
    # route_cap_error judges a cap with the same rule (agent/subagents/toolsets.py::child_role).
    effective_role = child_role(toolsets or route_toolsets, orchestrator_enabled=_get_orchestrator_enabled(),
                                child_depth=child_depth, max_spawn=max_spawn)
    # A profile route: the child gets only what both the parent and that profile have. Read at every build, so a
    # continued child follows the profile's current config.
    limits = None
    if profile_home is not None:
        with delegated_profile_scope(profile_home):
            limits = profile_tool_limits()
        if not limits.may_delegate:
            effective_role = "leaf"

    # One subagent_id shared by the progress callback, spawn_requested event and
    # the live registry; parent_id is set when THIS parent is itself a subagent.
    subagent_id = subagent_id or f"sa-{task_index}-{_uuid.uuid4().hex[:8]}"
    parent_subagent_id = getattr(parent_agent, "_subagent_id", None)

    # General delegation behavior (reasoning, compression, capabilities) stays
    # global. Only fallback policy follows the owner of a per-call route such
    # as auxiliary.review.
    delegation_cfg = delegate_tool_config._load_config()
    # A route's cap applies to a fresh spawn; a continued child keeps its own resolved toolsets. An empty cap was
    # already refused per task in resolve_task_routes (route_cap_error).
    child_toolsets, child_disabled_toolsets = _resolve_child_toolsets(
        parent_agent, toolsets or route_toolsets, effective_role, limits, exact=exact_toolsets,
        blocked_tools=tuple(blocked_tools))
    if child_scope is not None:
        # Never retain inherited MCP toolsets or re-add a disabled delegation toolset.
        child_toolsets = [name for name in child_toolsets if name in route_toolsets]
        if "delegation" in (getattr(parent_agent, "disabled_toolsets", None) or ()):
            raise GrantError("Parent has disabled delegation")
        if not child_toolsets:
            raise GrantError("Parent has no permitted audit worker tools")
    child_prompt = _base_system_prompt(
        base_prompts, workspace_path=_resolve_workspace_hint(parent_agent), role=effective_role,
        max_spawn_depth=max_spawn, child_depth=child_depth,
    )
    if child_scope is not None:
        child_prompt += "\n\n" + child_scope.prompt()
    if route_instructions:
        child_prompt += f"\n\nSTANDING INSTRUCTIONS FOR THIS SUBAGENT:\n{route_instructions}"
    parent_api_key = getattr(parent_agent, "api_key", None)
    if (not parent_api_key) and hasattr(parent_agent, "_client_kwargs"):
        parent_api_key = parent_agent._client_kwargs.get("api_key")

    # Shared ref: session_id once the child exists, delegation_id once
    # delegate_task stamps it — both ride on every relayed event.
    child_session_ref: dict[str, Any] = {}
    child_progress_cb = _build_child_progress_callback(
        task_index, goal, parent_agent, task_count, subagent_id=subagent_id, parent_id=parent_subagent_id,
        depth=max(0, child_depth - 1),  # 0 = first-level child for the UI
        model=model or getattr(parent_agent, "model", None), toolsets=child_toolsets, session_ref=child_session_ref,
    )
    from agent.turn_context import hook_sender_id  # health: allow PLC0415 -- the turn loop reaches this module through its tools
    parent_sid = getattr(parent_agent, "session_id", None)
    # Hooks name the messaging user who asked for this child, pinned here. The parent agent knows that only when
    # its own turn spawns; a caller reusing a parent outside a turn (/review) passes ``sender_id``. Attribution
    # only: ``_user_id`` stays unset, so routing, session rows and memory scope are unchanged.
    sender = hook_sender_id(parent_agent) if sender_id is None else sender_id
    try:
        # Ownership chain for action=list/steer/stop; weakref so a finished parent can be collected while a
        # detached child record lingers in the registry.
        parent_ref = weakref.ref(parent_agent)
    except TypeError:
        parent_ref = None  # non-weakref-able test doubles
    identity = ChildIdentity(
        depth=child_depth, role=effective_role,  # post-degrade role
        subagent_id=subagent_id, parent_subagent_id=parent_subagent_id,
        conversation_id=conversation_id(parent_agent),  # plugins see one conversation per delegation tree
        # Another profile's plugins never see this profile's user, nor do that child's own children.
        sender_id="" if leaves_profile(profile_home) else sender,
        cache_scope=sibling_cache_scope(parent_agent), parent_ref=parent_ref,
        # The parent session this child's spend belongs to: a reused parent agent that resets (/new) before a late
        # settlement must not take the old child's cost (``settle_child_cost``).
        parent_epoch=session_reset_epoch(parent_agent),
        # A continued child keeps the parent it was first delegated from (``continuation``).
        delegated_from=delegated_from or parent_sid,
    )
    with delegated_profile_scope(profile_home):
        rt = _resolve_child_runtime(
            parent_agent, delegation_cfg, parent_api_key, model=model, override_provider=override_provider,
            override_base_url=override_base_url, override_api_key=override_api_key, override_api_mode=override_api_mode,
            override_acp_command=override_acp_command,
            override_acp_args=override_acp_args,
            routing_cfg=routing_cfg, override_reasoning_effort=override_reasoning_effort,
        )
        # An inherited route re-resolves from the parent, which may have switched provider since: its transcript
        # must not continue on another backend (or send another provider's key to its endpoint).
        if expect_endpoint is not None and endpoint_identity(rt["provider"], rt["base_url"]) != tuple(expect_endpoint):
            raise ValueError(
                f"Subagent '{subagent_id}' ran on provider '{expect_endpoint[0]}', and its route now resolves to "
                f"provider '{rt['provider']}' or a different endpoint (the parent switched since), so its "
                "conversation cannot continue on the same backend. Spawn a new task instead."
            )
        if child_scope is not None:
            child_scope.route.check(rt["provider"], rt["model"], rt["base_url"], rt["api_mode"])
            if rt.get("fallback_model") or rt.get("acp_command"):
                raise GrantError("Unapproved fallback or process route")
        if override_service_tier:
            rt["service_tier"] = override_service_tier
        if override_request_overrides is not None:
            # honored whenever set, incl. the inherit branch where
            # _resolve_delegation_credentials already merged OVER the parent's
            request_overrides = dict(override_request_overrides)
        else:
            request_overrides = {} if override_provider else dict(getattr(parent_agent, "request_overrides", {}) or {})
        child_session_db = _open_child_session_db(parent_agent)
        # Children run provider-less. Under compression.checkpoint_required the child arms the same gate
        # (read inside the delegated profile scope, as the child reads it) and would die at its first
        # compaction, so it inherits the provider, scoped as a fork. Cost: one initialize() per spawn.
        from agent.compaction.persistence.store import checkpoint_required_from_config

        child_checkpoint_required = checkpoint_required_from_config()
        child_persistence = _open_child_persistence(child_session_db)
        with delegated_child_context():
            try:
                child = AIAgent(
                    **rt, max_iterations=max_iterations, prefill_messages=getattr(parent_agent, "prefill_messages", None),
                    enabled_toolsets=child_toolsets, disabled_toolsets=child_disabled_toolsets, quiet_mode=True,
                    ephemeral_system_prompt=child_prompt, log_prefix=f"[subagent-{task_index}]", platform="subagent",
                    side_agent=True,
                    skip_context_files=True, skip_memory=not child_checkpoint_required,
                    skip_memory_prompt=getattr(parent_agent, "skip_memory_prompt", False),
                    memory_agent_context="subagent", clarify_callback=None,
                    thinking_callback=(
                        (lambda text: _safe_progress(child_progress_cb, "_thinking", text) if text else None)
                        if child_progress_cb else None
                    ),
                    session_db=child_session_db, persistence=child_persistence, parent_session_id=parent_sid,
                    request_overrides=request_overrides,
                    session_id=session_id or getattr(child_session_db, "reserved_session_id", None),
                    tool_progress_callback=child_progress_cb,
                    iteration_budget=None,  # fresh budget per subagent
                    # A profile route carries that profile's identity (its SOUL.md under the bound home).
                    **({"load_soul_identity": True} if profile_home is not None else {}),
                    child_identity=identity,
                )
            except BaseException:
                # No child close() will ever run: release the dedicated handle here.
                if child_session_db is not None:
                    with _quiet(None):
                        child_session_db.close()
                if child_persistence is not None:
                    with _quiet(None):
                        child_persistence.close()
                raise
        # Shared pool lets children rotate credentials on rate limits. A profile child loads ITS profile's pool
        # (inside the scope) and never shares the launching parent's.
        child_pool = None if child_scope is not None else _resolve_child_credential_pool(
            rt["provider"], None if profile_home is not None else parent_agent, rt["base_url"],
            effective_requested_provider=rt.get("requested_provider"),
        )
    if child_scope is not None:
        child._delegate_run_scope = child_scope
        child_pool = None
        child._credential_pool = None
        # No delegated retry may borrow saved fallbacks, prepared compaction, or an auxiliary model.
        child._fallback_chain = None
        child.compression_enabled = False
        if getattr(child, "context_compressor", None) is not None:
            child.context_compressor.prepared_compaction = None
    child._print_fn = getattr(parent_agent, "_print_fn", None)
    # An inherited launch key stays the child's credential too (#142362); a different key never matches it.
    child._launch_api_key = None if child_scope is not None else getattr(parent_agent, "_launch_api_key", None)
    _apply_child_cache_ttl(child)
    _apply_worker_retry_policy(child)
    # Autonomous backbone (§3): stamp the run's budget context on the child so
    # it reports its own tokens and stops at its own / the run's cap.
    from tools.delegate_tool_budget import arm_worker_budget

    arm_worker_budget(child, parent_agent)
    if child_session_db is not None:
        child._owns_session_db = True  # released by the child's close(), never by the parent
    _reserve_child_transcript(child)
    # Ownership transfer for the dedicated handle: the child's close() must release it (nothing else holds a
    # reference), and no parent teardown can close it out from under a background child (#81267).
    child_session_ref["session_id"] = getattr(child, "session_id", "") or ""
    child_session_ref.update(provider=getattr(child, "provider", None) or rt.get("provider"),
                             model=getattr(child, "model", None) or rt.get("model"))
    child._telegram_worker_callback = getattr(parent_agent, "_telegram_worker_callback", None)
    child._progress_identity_ref = child_session_ref
    child._delegate_context = context  # rides the first user turn, not the system prompt
    _apply_child_compression_cap(child, delegation_cfg)
    # Ownership chain for action=list/steer/stop; weakref so a finished parent
    # can be collected while a detached child record lingers in the registry.
    # (The parent ref/epoch ride ChildIdentity, bound at construction above.)
    try:
        child_session_ref["_status_route_ref"] = weakref.ref(child)
    except TypeError:
        pass
    # A late background reply folds its cache miss into the chat it was spawned for, not a later session.
    bind_child_root(child, parent_agent)
    # A Desktop worker inherits the chat's preview tools, so it gets the chat's bridge to the in-app Browser too. The
    # bridge is bound to the session, not the turn: a background worker still reaches the pane after the turn ends.
    # Not in another profile: saved logins the chat filled are hidden from page reads per profile.
    if not leaves_profile(profile_home):
        share_preview_bridge(parent_agent, child)
    child._delegate_profile_home = profile_home  # _ChildRun.await_child runs the conversation in this scope
    child._delegate_resume = {  # for action='continue'
        "goal": goal, "context": context, "toolsets": list(child_toolsets), "sender_id": sender,
        "endpoint": endpoint_identity(rt["provider"], rt["base_url"]),  # a digest: the URL may carry a key
    }
    if child_scope is not None:
        # A finished scoped child cannot be resumed under tomorrow's unscoped default.
        child._delegate_resume = None
    if child_pool is not None:
        child._credential_pool = child_pool

    _attach_child(parent_agent, child)  # interrupt propagation
    # spawn_requested now — the child may queue for seconds when the pool is
    # saturated, so it is announced queued: only ``subagent.start`` makes it
    # running. Then the subagent_start lifecycle hook.
    _safe_progress(child_progress_cb, "subagent.spawn_requested", preview=goal, status="queued")
    with _quiet("subagent_start hook invocation failed", exc_info=True):
        from hermes_cli.lifecycle import invoke_hook as _invoke_hook
        _invoke_hook(
            "subagent_start", parent_session_id=parent_sid,
            parent_turn_id=getattr(parent_agent, "_current_turn_id", "") or "", parent_subagent_id=parent_subagent_id,
            child_session_id=getattr(child, "session_id", None), child_subagent_id=subagent_id,
            child_role=effective_role, child_goal=goal, sender_id=sender,
        )
    return child

def _settle_child_run(child: Any, entry: dict[str, Any]) -> dict[str, Any]:
    """F3: settle the child's run-registry record with its result entry (first wins; a stall settlement
    is not overwritten by a wedged worker's late return). Returns the entry unchanged; best-effort so a
    registry failure can never lose a child's result."""
    subagent_id = getattr(child, "_subagent_id", None)
    if isinstance(subagent_id, str) and subagent_id and isinstance(entry, dict):
        with _quiet("F3 run registry settlement failed for %s", subagent_id):
            from tools.subagent_run_registry import settle_run
            settle_run(subagent_id, entry)
    return entry

def _stopped_before_start(task_index: int, child: Any, parent_agent: Any,
                          why: str = "Stopped before it started.") -> dict[str, Any]:
    """A queued child stopped by id before it ran: it never starts (no workspace, no turn), and its card row and
    registration end like any other never-started child."""
    _release_unstarted_child(parent_agent, child, why)
    return {**_fabricated_entry(task_index, "cancelled", why, child), "not_started": True}


def _run_single_child(
    task_index: int, goal: str, child=None, parent_agent=None, *, owner_session_id: Optional[str] = None,
    owner_transport: Any = None, owner_session_record: Any = None, **_kwargs,
) -> dict[str, Any]:
    """Run a pre-built child agent (called from a worker thread) and return its result entry.

    Contract, derived from the child's structured completion fields:
      status      ∈ {completed, interrupted, failed} — a structured failure
                    (failed=True / non-empty error) or an invalid terminal state
                    is "failed" even when a summary exists.
      exit_reason ∈ {completed, max_iterations, incomplete, budget, interrupted, error} —
                    "max_iterations" only for genuine budget exhaustion, never
                    for errors; "incomplete" for any other unfinished turn
                    (e.g. a restart limit), with its ``failure_reason``;
                    "budget" when the worker stopped on its own or the run's
                    token budget (autonomous backbone §3).
      truncated   == (exit_reason == "max_iterations").

    * ``"completed"``       — normal finish. See #97655.
    """
    child_progress_cb = getattr(child, "tool_progress_callback", None)
    # Queued -> starting is linearized against stop by id BEFORE any acquisition: a stop that already landed keeps
    # this run from starting; one landing after this claim is no longer promised "never starts".
    if not _claim_queued_start(getattr(child, "_subagent_id", None), child):
        return _stopped_before_start(task_index, child, parent_agent)
    child_pool = leased_cred_id = None
    try:
        child_pool, leased_cred_id = _lease_child_credential(child)
        # Heartbeat keeps the parent's _last_activity_ts moving so the gateway inactivity timeout doesn't fire while
        # the child works; once the child looks stale (see _HEARTBEAT_STALE_CYCLES_*) it also ends await_child's wait.
        heartbeat = _Heartbeat(child, parent_agent, task_index)
        # TUI/RPC registry entry (kill/pause/status by subagent_id); None for test
        # doubles without a stable id. Unregistered in the finally block. Refused (StoppedBeforeStart) when a stop
        # landed while it was starting (a slow credential lease): it then ends unstarted instead of running.
        _subagent_id = _register_child(
            child, parent_agent, goal, owner_session_id=owner_session_id, owner_transport=owner_transport,
            owner_session_record=owner_session_record, task_index=task_index,
        )
    except BaseException as exc:
        # Nothing below runs, so a continued child's durable claim is handed back here.
        from agent.subagents.resumable import release_unstarted
        if child_pool is not None and leased_cred_id is not None:
            with _quiet("Failed to release credential lease: %s"):
                child_pool.release_lease(leased_cred_id)
        if isinstance(exc, StoppedBeforeStart):
            return _stopped_before_start(task_index, child, parent_agent, "Stopped while it was starting, before "
                                         "its first turn.")
        release_unstarted(child)
        _forget_queued_subagent(getattr(child, "_subagent_id", None), child)
        _detach_child(parent_agent, child)
        _close_child(child, "Failed to close a child after startup failed")
        raise
    run = _ChildRun(child, parent_agent, task_index, goal, _subagent_id, child_progress_cb, heartbeat=heartbeat)
    # Set when a timed-out Future still owns the child: closing it from this
    # thread before the worker settles races the conversation's finally path.
    _child_close_deferred = False
    try:
        heartbeat.start()
        _safe_progress(child_progress_cb, "subagent.start", preview=goal)
        run.seed_workspace()
        if (refused := refused_start(child)) is not None:  # the parent's stop won, or it could not be checked
            status, cancelled = refused
            run.worktree_info = None  # still the parent's to keep or release; finalizing it here could prune it
            # An automatic run that never ran is not a terminal outcome: a cancel reports nothing; a failed start
            # stays owed (next attempt or its give-up is the one report). ``unstarted_auto`` keeps that completion
            # silent, ledger included. The parent's own continue was promised one result: interrupted or error.
            entry = _fabricated_entry(task_index, status, cancelled, child)
            if getattr(child, "_delegate_run_origin", None) == "auto":
                entry["unstarted_auto"] = True
            return run.settle(run.finish_failed(entry, run.close_steering(), preview=cancelled, summary=cancelled))
        result, failure_entry, _child_close_deferred = run.await_child()
        if failure_entry is not None:
            return _settle_child_run(child, run.settle(failure_entry))
        run.turn_exit_reason = result.get("turn_exit_reason") if isinstance(result, dict) else None

        schema = _validate_child_output_schema(child, result, task_index, run.child_task_id, run.relay_text)
        _merge_late_steer(result, _subagent_id, child)
        # Flush any remaining batched progress to gateway
        if child_progress_cb and hasattr(child_progress_cb, "_flush"):
            with _quiet("Progress callback flush failed: %s"):
                child_progress_cb._flush()

        duration = run.elapsed()
        entry = _build_result_entry(child, result, task_index, duration, schema)
        run.append_sibling_write_reminder(entry)
        run.account_background_processes(entry)
        run.emit_complete(result, entry, duration)
        return _settle_child_run(child, run.settle(run.attach_worktree(entry)))
    except Exception as exc:
        # Close steer acceptance before any completion callback (see _merge_late_steer).
        _late_pending_steer = run.close_steering()
        logging.exception(f"[subagent-{task_index}] failed")
        # Entry status "error" (contract), progress event status "failed" (UI vocabulary).
        return _settle_child_run(child, run.settle(run.finish_failed(
            _fabricated_entry(task_index, "error", str(exc), child, run.elapsed()), _late_pending_steer,
            preview=str(exc), summary=str(exc), status="failed",
        )))
    finally:
        run.cleanup(heartbeat=heartbeat, child_pool=child_pool, leased_cred_id=leased_cred_id, close_deferred=_child_close_deferred)


def _credential_overrides(creds: dict[str, Any], routing_cfg: dict[str, Any]) -> dict[str, Any]:
    """``_build_child_agent`` override kwargs for a resolved credential bundle (delegate_task and the lifecycle API)."""
    return {
        "override_provider": creds["provider"], "override_base_url": creds["base_url"],
        "override_api_key": creds["api_key"], "override_api_mode": creds["api_mode"],
        "override_request_overrides": creds.get("request_overrides"),
        "override_acp_command": creds.get("command"),
        "override_acp_args": creds.get("args"),
        "override_service_tier": creds.get("service_tier"),
        "routing_cfg": routing_cfg,
    }


def _route_overrides(route: Any) -> dict[str, Any]:
    """``_build_child_agent`` kwargs for one task route (``agent.subagents.routes.TaskRoute``)."""
    return {
        **_credential_overrides(route.creds, route.routing_cfg),
        "override_reasoning_effort": route.reasoning_effort, "profile_home": route.profile_home,
        "route_instructions": getattr(route, "instructions", None), "route_toolsets": getattr(route, "toolsets", None),
    }


def _discard_built_children(children: list[tuple], parent_agent) -> None:
    """A child built before a failed sibling is never handed to a runner: detach it and release
    whatever it reserved (timers, transcripts, model clients) instead of leaking it."""
    for _, _, built in children:
        _safe_progress(getattr(built, "tool_progress_callback", None), "subagent.settled", status="not_started")
        _detach_child(parent_agent, built)
        _close_child(built, "Failed to close child after a failed sibling")


def _build_children(
    task_list: list[dict[str, Any]], task_schemas: list[Optional[dict[str, Any]]], routes: list[Any], *,
    top_role: str, max_iterations: int, parent_agent,
    live_deleg_id: Optional[str], live_writers: list, task_images: Optional[list[Optional[list[str]]]] = None,
    rebuild: Optional[list[dict[str, Any]]] = None, sender_id: Optional[str] = None,
) -> tuple[list[tuple], Optional[str]]:
    """Build every child on the main thread (construction is not thread-safe), each on its task's route;
    ``(children, None)`` or ``([], error)`` on an explicit-pin preflight failure. ``rebuild`` (action='continue')
    gives per-task builder kwargs (toolsets, model, subagent_id, session_id) that replace the spawn defaults."""
    from agent.subagents.live_log import wrap_progress_callback
    from agent.subagents.output_schema import append_output_contract
    children = []
    base_prompts: dict[tuple, str] = {}  # this fan-out only: the next one reads the context files afresh
    for i, t in enumerate(task_list):
        route = routes[i]
        if route.error:
            continue  # refused by its backend: no child; its result entry is the refusal
        _task_schema = task_schemas[i] if i < len(task_schemas) else None
        _child_context = t.get("context")
        try:
            if _task_schema is not None:
                _child_context = append_output_contract(_child_context, _task_schema)
            child = _build_child_preserving_parent_tools(
                task_index=i, goal=t["goal"], context=_child_context, max_iterations=max_iterations,
                task_count=len(task_list), parent_agent=parent_agent, role=_normalize_role(t.get("role") or top_role),
                base_prompts=base_prompts, sender_id=sender_id,
                **_route_overrides(route),
                # A spawn inherits the parent's toolsets (narrowed by a route cap); a continued child keeps its own.
                **{"toolsets": None, "model": route.creds["model"], **(rebuild[i] if rebuild else {})},
            )
            # Registered before any post-build setup: a failure below (a route report, a progress
            # tee, a resumed child's route write) must release child ``i`` too, not only 0..i-1.
            children.append((i, t, child))
            pin_child_service_tier(child, route.creds)
            if isinstance(getattr(child, "_delegate_resume", None), dict):
                child._delegate_resume["route"] = route
            if _task_schema is not None:
                with _quiet("Could not attach output schema to child %d", i):
                    child._delegate_output_schema = _task_schema
                    child._delegate_resume["output_schema"] = _task_schema
            # Validated per-task images; absent on image-less tasks, which keep the text-only goal turn.
            _t_images = task_images[i] if task_images and i < len(task_images) else None
            if _t_images:
                with _quiet("Could not attach images to child %d", i):
                    child._delegate_images = _t_images
            # Tee progress events into the live transcript (wrapper keeps the
            # _flush contract and swallows writer failures).
            _writer = live_writers[i] if i < len(live_writers) else None
            if _writer is not None:
                child.tool_progress_callback = wrap_progress_callback(getattr(child, "tool_progress_callback", None), _writer)
                child._live_transcript_path = str(_writer.path)
            if route.report() is not None:
                child._delegate_route = route.report()
            if live_deleg_id:
                child._delegation_id = live_deleg_id
                _ident_ref = getattr(child, "_progress_identity_ref", None)
                if isinstance(_ident_ref, dict):
                    _ident_ref["delegation_id"] = live_deleg_id
        except ValueError as exc:
            # An owner refusal can land mid-batch: the siblings built so far hold reservations.
            _discard_built_children(children, parent_agent)
            return [], str(exc)
        except Exception:
            # Any other mid-batch failure (a full disk reserving a transcript, a failed child build)
            # leaves the same reservations behind; nothing runs, so release every sibling first.
            _discard_built_children(children, parent_agent)
            raise
    return children, None


def _routes_for(task_list: list[dict[str, Any]], cfg: dict[str, Any], credentials_cfg: Optional[dict[str, Any]],
                parent_agent: Any, requested: dict[str, Any]) -> tuple[list[Any], Optional[str]]:
    """Per-task routes: an internal caller's explicit ``credentials_cfg`` (e.g. /review → auxiliary.review) owns
    every task's route; otherwise the active delegation provider decides each one."""
    from agent.subagents.routes import resolve_task_routes, route_for_config
    if credentials_cfg is None:
        return resolve_task_routes(task_list, cfg, parent_agent, requested)
    try:
        route = route_for_config(credentials_cfg, parent_agent)
    except ValueError as exc:
        return [], str(exc)
    return [route] * len(task_list), None


def _apply_task_model_selection(
    task_list: list[dict[str, Any]], routes: list[Any], parent_agent: Any,
) -> tuple[list[Any], Optional[str]]:
    """Per-task model selection (ported from Kilo-Org/kilocode#11786, gated behind
    delegation.allow_model_selection): when enabled and a task names a ``model``, resolve it leniently via the
    shared model_switch pipeline against that task's routed credential bundle and swap the route's creds for the
    resolved ones. The flag-off path returns the routes untouched. A task the backend already refused keeps its
    refusal (no resolution attempted); an unresolvable name fails the whole call with a clear per-task error
    rather than silently falling back to the default model. ``dataclasses.replace`` (never in-place mutation):
    routes may share one object (the credentials_cfg path repeats one route) or a cached creds dict, so a new
    TaskRoute per overridden task keeps siblings and the cache intact."""
    if not _get_allow_model_selection():
        return routes, None
    routes = list(routes)
    for i, t in enumerate(task_list):
        request = (t.get("model") or "").strip() if isinstance(t, dict) else ""
        if not request or routes[i].error:
            continue
        try:
            task_creds = _resolve_task_model_creds(request, parent_agent, routes[i].creds)
        except ValueError as exc:
            return routes, f"Task {i}: could not resolve model '{request}': {exc}"
        routes[i] = replace(routes[i], creds=task_creds)
    return routes, None


def _apply_worker_model_routing(
    task_list: list[dict[str, Any]], routes: list[Any], parent_agent: Any,
) -> tuple[list[Any], Optional[str]]:
    """Round-robin over ``delegation.worker_models`` (autonomous backbone §1).

    Runs after :func:`_apply_task_model_selection`, so a per-task ``model``
    the agent named still wins. Tasks without one are assigned the next
    model in the configured list, resolved through the same
    :func:`_resolve_task_model_creds` pipeline; an unresolvable list entry
    fails the whole call, like an unresolvable per-task name. With
    ``worker_model_fallback`` on, each assigned worker also gets the rest of
    the list as its fallback chain (AG2 ordered fallback), so a rate-limit
    failure retries on the next model instead of hammering the same one.
    An empty list leaves every route untouched (inherit the parent model).
    """
    models = _get_worker_models()
    if not models:
        return routes, None
    routes = list(routes)
    base_creds = next((r.creds for r in routes if not r.error), routes[0].creds if routes else {})
    resolved: list[dict[str, Any]] = []
    for name in models:
        try:
            resolved.append(_resolve_task_model_creds(name, parent_agent, base_creds))
        except ValueError as exc:
            return routes, f"Could not resolve worker model '{name}' from delegation.worker_models: {exc}"
    parent_provider = getattr(parent_agent, "provider", "") or ""
    fallback = _get_worker_model_fallback()
    assignable = [i for i, t in enumerate(task_list)
                  if not routes[i].error and not ((t.get("model") or "").strip() if isinstance(t, dict) else "")]
    for pos, i in enumerate(assignable):
        creds = resolved[pos % len(resolved)]
        routes[i] = replace(routes[i], creds=creds)
        if fallback and len(resolved) > 1:
            rest = [
                {"provider": (c.get("provider") or parent_provider), "model": c.get("model")}
                for c in resolved
                if (c.get("provider") or parent_provider, c.get("model")) != (creds.get("provider") or parent_provider, creds.get("model"))
            ]
            if rest:
                routing_cfg = dict(routes[i].routing_cfg or {})
                routing_cfg["fallback_providers"] = rest
                routes[i] = replace(routes[i], routing_cfg=routing_cfg)
    return routes, None


def _route_lane_key(route: Any, parent_agent: Any) -> tuple[str, str]:
    """The (provider, model) lane a route runs on, with inheritance resolved."""
    creds = route.creds if route is not None else {}
    provider = creds.get("provider") or getattr(parent_agent, "provider", "") or ""
    model = creds.get("model") or getattr(parent_agent, "model", "") or ""
    return (str(provider), str(model))


def _apply_per_model_cap(
    task_list: list[dict[str, Any]], routes: list[Any], parent_agent: Any,
) -> list[Any]:
    """Refuse tasks past ``delegation.max_concurrent_per_model`` per lane.

    The quota is per (provider, model), so a spread batch that would put three
    workers on one model refuses the third with a reason instead of letting
    it 429 with its siblings. Refusals use the same route-error shape as a
    backend refusal, so the existing runnable/refused split surfaces them
    as per-task refused entries and the siblings still run.

    The cap binds only when the batch is spread across more than one lane
    (``delegation.worker_models`` with two or more models, or per-task
    models). When the whole batch shares one model — the default, every
    worker inheriting the parent's — there is no spread to protect and the
    global ``max_concurrent_children`` bounds the burst; refusing siblings
    there would drop work the owner asked for.
    """
    cap = _get_max_concurrent_per_model()
    keys = {_route_lane_key(route, parent_agent) for route in routes if not route.error}
    if len(keys) <= 1:
        return routes
    counts: dict[tuple[str, str], int] = {}
    routes = list(routes)
    for i, route in enumerate(routes):
        if route.error:
            continue
        key = _route_lane_key(route, parent_agent)
        counts[key] = counts.get(key, 0) + 1
        if counts[key] > cap:
            provider, model = key
            routes[i] = replace(route, error=(
                f"Task {i}: per-model concurrency cap reached — at most {cap} workers may share "
                f"model '{model}' on provider '{provider}' (delegation.max_concurrent_per_model). "
                f"Spread the work across delegation.worker_models or raise the cap."
            ))
    return routes


def _ledger_configured_alternatives(route: Any, cfg: dict[str, Any], parent_agent: Any) -> list[tuple[str, str, str]]:
    """Alternative lanes in the owner's configured order only: the route's /
    delegation fallback chain (else the parent chain it inherits), then
    ``delegation.worker_models`` when worker-model fallback is on.
    ``(provider, model, source)``; the ledger invents nothing beyond this."""
    chain = None
    if isinstance(route.routing_cfg, dict) and isinstance(route.routing_cfg.get("fallback_providers"), list):
        chain = route.routing_cfg["fallback_providers"]
    elif isinstance(cfg.get("fallback_providers"), list):
        chain = cfg["fallback_providers"]
    elif isinstance(getattr(parent_agent, "_fallback_chain", None), list):
        chain = parent_agent._fallback_chain
    out: list[tuple[str, str, str]] = []
    if chain:
        from hermes_cli.fallback_config import get_fallback_chain

        for entry in get_fallback_chain({"fallback_providers": chain}):
            provider = str(entry.get("provider") or "").strip().lower()
            model = str(entry.get("model") or "").strip()
            if provider and model:
                out.append((provider, model, "fallback_chain"))
    if _get_worker_model_fallback():
        parent_provider = str(getattr(parent_agent, "provider", "") or "").strip().lower()
        out.extend((parent_provider, name, "worker_models") for name in _get_worker_models())
    return out


def _apply_ledger_gate(task_list: list[dict[str, Any]], routes: list[Any], parent_agent: Any,
                       cfg: dict[str, Any], *, top_model: Optional[str] = None) -> tuple[list[Any], list[str]]:
    """Delegation-ledger admission check (V3 item 11), at spawn only.

    Reads saved lane outcomes (agent/subagents/ledger.py): trusted lanes
    spawn as before; a probation lane admits one probe task in this call;
    a dead lane is rerouted only to a free, alive alternative from the
    configured order when auto-fallback is on, else the task is refused
    with plain stop/wait/ask evidence plus a free-lane SUGGESTION for the
    owner. An explicit model/provider in the call is the owner's force and
    always spawns after one evidence warning. Running children and the
    owner's direct calls are never touched. Returns ``(routes, notes)``;
    notes ride in the delegation tool result for the parent to relay."""
    from agent.subagents import ledger

    home = _parent_live_home(parent_agent)
    records = ledger.read_records(home)
    if not records:
        return routes, []
    from agent.last_used_route import auto_fallback_enabled

    fallback_allowed = auto_fallback_enabled() and cfg.get("fallback_providers") != []
    routes = list(routes)
    notes: list[str] = []
    probes: dict[tuple[str, str], int] = {}

    def note(text: str) -> None:
        if text not in notes:
            notes.append(text)

    for i, route in enumerate(routes):
        if route.error:
            continue
        lane = _route_lane_key(route, parent_agent)
        if not lane[0] or not lane[1]:
            continue
        verdict = ledger.verdict_for(records, lane[0], lane[1])
        if verdict.state == "trusted":
            continue
        task = task_list[i] if isinstance(task_list[i], dict) else {}
        forced = bool(top_model or task.get("model") or task.get("provider") or task.get("run_route"))
        if forced:
            note(f"Delegation ledger warning: {verdict.evidence()}. An explicit model/provider was named "
                 f"in this call, so it spawns as ordered (owner force).")
            continue
        if verdict.state == "probation":
            if probes.get(lane, 0) >= 1:
                routes[i] = replace(route, error=(
                    f"Task {i}: not started. Delegation ledger: {verdict.evidence()}. One probe task on "
                    f"this lane is already in this call; re-dispatch this task after the probe outcome is "
                    f"known. Running children are unaffected."))
            else:
                probes[lane] = 1
                note(f"Delegation ledger: {verdict.evidence()}. Admitting one probe task on this lane first.")
            continue
        # Dead lane, not forced: configured-order alternative or plain stop.
        paid_option: Optional[tuple[str, str]] = None
        rerouted = False
        if fallback_allowed:
            for provider, model, source in _ledger_configured_alternatives(route, cfg, parent_agent):
                if (provider, model) == lane:
                    continue
                if ledger.verdict_for(records, provider, model).state == "dead":
                    continue
                if not ledger.is_free_model(model):
                    paid_option = paid_option or (provider, model)
                    continue
                try:
                    if source == "worker_models":
                        creds = _resolve_task_model_creds(model, parent_agent, route.creds)
                    else:
                        creds = _resolve_delegation_credentials(
                            {"provider": provider, "model": model, "fallback_providers": []}, parent_agent)
                except Exception:
                    logger.debug("ledger alternative %s/%s did not resolve", provider, model, exc_info=True)
                    continue
                resolved_lane = (str(creds.get("provider") or provider).lower(),
                                 str(creds.get("model") or model))
                if not ledger.is_free_model(resolved_lane[1]) or resolved_lane == lane:
                    continue
                routes[i] = replace(route, creds=creds)
                note(f"Delegation ledger: {verdict.evidence()}. Task {i} rerouted to the configured "
                     f"free alternative {resolved_lane[0]}/{resolved_lane[1]}.")
                rerouted = True
                break
        if rerouted:
            continue
        suggestion = ledger.suggest_free_lane(records, exclude=lane, home=home)
        parts = [f"Task {i}: not started. Delegation ledger: {verdict.evidence()}."]
        if not fallback_allowed:
            parts.append("Auto-fallback is off, so no alternative was chosen inside this lane.")
        elif paid_option:
            parts.append(f"The next configured alternative {paid_option[0]}/{paid_option[1]} is not "
                         f"free-marked, so it was not silently chosen.")
        if suggestion:
            parts.append(f"SUGGESTION for the owner: last-used free lane {suggestion[0]}/{suggestion[1]} "
                         f"is not rate-limited in the ledger. Suggestion only — use it only if the owner "
                         f"says yes; relay this to the owner and wait.")
        parts.append("Stop, wait for the reset, or ask the owner. Naming the model/provider explicitly "
                     "in a new delegate_task call forces this lane. Running children are unaffected.")
        routes[i] = replace(route, error=" ".join(parts))
    return routes, notes


def _apply_worker_retry_policy(child: Any) -> None:
    """Worker model-call retries: at most ``rate_limit_max_retries`` attempts,
    exponential backoff from a 5 s base honouring Retry-After (see
    :func:`agent.turn_recovery.compute_error_backoff`). The coordinator keeps
    the agent-wide ``api_max_retries`` (default 3) and 2 s base."""
    child._api_max_retries = _get_rate_limit_max_retries()
    child._retry_backoff_base_seconds = 5.0


def _delegate_precheck_error(parent_agent: Any) -> Optional[dict[str, Any]]:
    """Pre-spawn refusals, in order: delegation depth limit, then a spent
    autonomous run budget (§3). Returns the ``tool_error`` dict for the first
    refusal, else None. Both happen before any child is built, so a refused
    spawn starts no work it cannot finish."""
    depth = getattr(parent_agent, "_delegate_depth", 0)
    scope = scope_of(parent_agent)
    if scope is not None and (not scope.aliases or (scope.route is not None and
            getattr(parent_agent, "_delegate_role", None) != "orchestrator")):
        return tool_error("This scoped worker is a leaf")
    max_spawn = scope.grant.max_depth if scope else _get_max_spawn_depth()
    if depth >= max_spawn:
        return tool_error(
            f"Delegation depth limit reached (depth={depth}, max_spawn_depth={max_spawn}). Raise "
            f"delegation.max_spawn_depth in config.yaml if deeper nesting is required (no hard ceiling, but each level "
            f"multiplies API cost)."
        )
    from tools.delegate_tool_budget import run_budget_refusal

    refusal = run_budget_refusal(parent_agent)
    if refusal is not None:
        return tool_error(refusal)
    return None


def _effective_worker_max_iterations(cfg: dict[str, Any]) -> int:
    """Per-worker turn cap: ``max_iterations_per_worker`` wins when set to a
    positive int, else the delegation ``max_iterations`` parsed exactly like
    ``agent.max_turns`` (upstream d1e3afb569): unset/null/0/-1/"unlimited"
    mean no cap, so a child runs until its work is done unless the owner
    sets a cap. Reads from the caller's loaded section (``cfg``), not the
    live loader, so callers with an explicit section see their own values.
    """
    raw = cfg.get("max_iterations_per_worker")
    if raw is not None:
        try:
            per_worker = int(raw)
        except (TypeError, ValueError):
            logger.warning(
                "delegation.max_iterations_per_worker=%r is not a valid integer; using max_iterations", raw)
            per_worker = 0
        if per_worker >= 1:
            return per_worker
        # 0 (or a negative) reads as unset — fall through below.
    from hermes_cli.config import resolve_turn_limit

    return resolve_turn_limit(cfg.get("max_iterations"))


def _oneshot_spawn_budget(parent_agent: Any, requested: int) -> Optional[str]:
    """Charge *requested* children against the finite one-shot session's total (delegation.oneshot_max_children);
    the error text tells the model to do the work inline. Interactive and gateway sessions are never charged."""
    from agent.oneshot_footprint import is_single_query_session
    if not is_single_query_session():
        return None
    cap = _get_oneshot_max_children()
    if cap <= 0:
        return None
    spent = getattr(parent_agent, "_oneshot_children_spawned", 0)
    if spent + requested > cap:
        if spent < cap:
            return (
                f"This batch exceeds the one-shot delegation budget ({requested} runnable, "
                f"{cap - spent} remaining; delegation.oneshot_max_children). No subagents started. "
                "Use a smaller batch and do the remaining work yourself."
            )
        return (
            f"Delegation budget for this one-shot run is exhausted ({spent}/{cap} subagents used; "
            f"delegation.oneshot_max_children). Do the remaining work yourself in this session — reviewing "
            f"your own diff and running the tests inline is expected here, not a delegated review."
        )
    parent_agent._oneshot_children_spawned = spent + requested
    return None


def delegate_task(
    goal: Optional[str] = None, context: Optional[str] = None, tasks: Optional[list[dict[str, Any]]] = None,
    max_iterations: Optional[int] = None, role: Optional[str] = None,
    background: Optional[bool] = None,
    output_schema: Optional[dict[str, Any]] = None, images: Optional[list[str]] = None, action: Optional[str] = None,
    subagent_id: Optional[str] = None, message: Optional[str] = None, parent_agent=None,
    credentials_cfg: Optional[dict[str, Any]] = None, request_id: Optional[str] = None,
    model: Any = None, provider: Any = None, sender_id: Optional[str] = None,
) -> str:
    """Spawn child agents (single ``goal`` or ``tasks=[...]`` batch) or control running ones. ``action``
    list/steer/stop run synchronously and bypass the pause gate, depth limit and async dispatch. ``role`` is legacy
    (per-task beats top-level; capability is depth-derived). Returns JSON with one results entry per task, or a
    dispatch handle when running in the background. ``request_id`` is the caller's id for this call (the model's
    tool_call_id): a resend of the same request returns the original receipt instead of spawning again
    (``dispatch_receipts``). ``provider`` never chooses a route, and ``model`` chooses one only under
    ``delegation.allow_model_selection`` (fork): otherwise a value the tasks would not run on refuses
    the call (``routes.resolve_task_routes``), and a continue refuses any. ``sender_id``: the messaging user who
    asked, for hooks only, from a caller whose ``parent_agent`` may be another speaker's (``/review``); None takes
    the parent's."""
    if parent_agent is None:
        return tool_error("delegate_task requires a parent agent context.")
    from tools.context import host_feature_refusal
    if refusal := host_feature_refusal("delegation", "delegate_task"):  # /review reaches here outside a tool call
        return tool_error(refusal)

    requested = {k: v for k, v in (("model", model), ("provider", provider)) if v is not None}
    normalized_action = (action or "").strip().lower()
    scope = scope_of(parent_agent)
    if scope is not None and (normalized_action not in ("", "spawn") or credentials_cfg is not None
                              or model is not None or images is not None):
        return tool_error("Scoped calls accept only new explicit run_route tasks")
    if normalized_action == "continue":
        if refusal := continue_route_refusal(requested, tasks):
            return tool_error(refusal)
        from agent.subagents.continuation import continue_subagent
        return continue_subagent(subagent_id, message, parent_agent, background=is_truthy_value(background, default=False))
    if normalized_action in _CONTROL_ACTIONS:
        return _handle_control_action(normalized_action, subagent_id, message, parent_agent)
    if normalized_action and normalized_action != "spawn":
        return tool_error(f"Unknown action '{action}'. Use spawn (default), list, steer, stop, or continue.")

    # Operator kill switch (TUI / delegation.pause RPC): blocks NEW spawns only.
    if is_spawn_paused():
        return tool_error(
            "Delegation spawning is paused. Clear the pause via the TUI "
            "(`p` in /agents) or the `delegation.pause` RPC before retrying."
        )

    payload = {"goal": goal, "context": context, "tasks": tasks, "role": role, "output_schema": output_schema,
               "images": images, "background": background, "credentials_cfg": credentials_cfg}
    payload.update(requested)  # only when sent: receipts written without them keep their digest
    return admit(parent_agent, request_id, payload, lambda admission: _spawn(
        goal, context, tasks, max_iterations, role, background, output_schema, images, parent_agent,
        credentials_cfg, admission, requested, sender_id, scope=scope, model=model))

def _resolve_spawn_routes(task_list, err, *, output_schema, images, scope, cfg, credentials_cfg, parent_agent,
                          requested=None):
    """Coerce per-task schemas/images and resolve one route per task for :func:`_spawn`.

    Returns ``(task_schemas, task_images, routes, err, refusal)``: ``err`` is the first
    validation/routing error (the caller wraps it in ``tool_error``); ``refusal`` is an
    already-wrapped tool error for the grant refusals, which return immediately.
    """
    task_schemas = task_images = routes = None
    if scope is None and not err and any("run_route" in t or "child_routes" in t for t in task_list):
        return task_schemas, task_images, routes, err, tool_error(
            "No active owner-issued run grant; refusing to use saved defaults")
    if not err:
        task_schemas, err = _coerce_task_schemas(task_list, output_schema)
    if not err:
        task_images, err = _coerce_task_images(task_list, images)
    if not err:
        # One route per task from the active delegation provider (delegation.backend), or from credentials_cfg
        # (internal callers only, e.g. /review → auxiliary.review: a per-call routing owner shaped like the
        # delegation section, kept together with its fallback policy through child construction). Explicit-pin
        # preflight failures (e.g. pinned delegation.command missing from PATH) refuse the spawn loudly (#80450).
        if scope is not None:
            try:
                routes = resolve_scoped(scope, task_list, parent_agent)
            except GrantError as exc:
                return task_schemas, task_images, routes, err, tool_error(str(exc))
        else:
            # Fork model selection: with delegation.allow_model_selection on, a named model is a
            # choice _apply_task_model_selection applies after routing, so judge routes without
            # the model name (provider still checked) instead of upstream's refusal. Flag off,
            # upstream's named-model/provider refusal stands unchanged.
            if _get_allow_model_selection():
                route_tasks = [{k: v for k, v in t.items() if k != "model"} if isinstance(t, dict) else t
                               for t in task_list]
                route_requested = {k: v for k, v in (requested or {}).items() if k != "model"}
            else:
                route_tasks, route_requested = task_list, requested or {}
            routes, err = _routes_for(route_tasks, cfg, credentials_cfg, parent_agent, route_requested)
    if not err and scope is None:
        routes, err = _apply_task_model_selection(task_list, routes, parent_agent)
    if not err and scope is None and credentials_cfg is None:
        # Round-robin over delegation.worker_models; internal callers with an
        # explicit credentials_cfg (e.g. /review) own their route and skip it.
        routes, err = _apply_worker_model_routing(task_list, routes, parent_agent)
    if not err and scope is None:
        routes = _apply_per_model_cap(task_list, routes, parent_agent)
    return task_schemas, task_images, routes, err, None

def _spawn(goal, context, tasks, max_iterations, role, background, output_schema, images, parent_agent,
           credentials_cfg, admission, requested=None, sender_id=None, scope=None, model=None) -> str:
    """The spawn path of :func:`delegate_task`, run at most once per caller request (``admission`` is its held
    claim, or None without a request id)."""
    if model is None and isinstance(requested, dict):
        model = requested.get("model")
    model = model if isinstance(model, str) else None  # a non-string name only feeds the route refusal
    top_role = _normalize_role(role)
    # background applies to single tasks AND batches: a batch is ONE async unit
    # that joins on every child and re-enters as a single consolidated message.
    background = is_truthy_value(background, default=False) if background is not None else False

    # Pre-spawn refusals (depth limit, then a spent autonomous run budget):
    # each carries its reason and happens before any child is built.
    _precheck_error = _delegate_precheck_error(parent_agent)
    if _precheck_error is not None:
        return _precheck_error

    cfg = delegate_tool_config._load_config()
    if refusal := delegate_tool_config.limits_unavailable(cfg):
        return tool_error(refusal)
    default_max_iter = _effective_worker_max_iterations(cfg)
    # Caller-supplied max_iterations is ignored: the config value is authoritative
    # so budgets stay predictable (kwarg kept for internal callers/tests).
    if max_iterations is not None and max_iterations != default_max_iter:
        logger.debug(
            "delegate_task: ignoring caller-supplied max_iterations=%s; using effective worker cap %s "
            "(delegation.max_iterations_per_worker or delegation.max_iterations) from config",
            max_iterations, default_max_iter,
        )
    # A scoped grant caps the task list itself; unscoped, the list is capped
    # at the lane width (delegation.max_concurrent_children).
    max_children = delegate_tool_config._get_max_concurrent_children(cfg)
    task_cap = scope.grant.max_tasks if scope else max_children
    task_list, err = _normalize_task_list(
        goal, context, tasks, output_schema, top_role, task_cap, model=model)
    if task_list is None and not err:
        return tool_error("No tasks to delegate.")
    if scope is not None:
        background = False  # a grant ends with this originating turn, never a detached/auto-resumed task
    task_schemas, task_images, routes, err, refusal = _resolve_spawn_routes(
        task_list, err, output_schema=output_schema, images=images, scope=scope, cfg=cfg,
        credentials_cfg=credentials_cfg, parent_agent=parent_agent, requested=requested)
    if refusal is not None:
        return refusal
    if err:
        return tool_error(err)
    routes = refuse_waiting_duplicates(task_list, routes, parent_agent)
    # Delegation ledger admission (V3 item 11): spawn-time only. A scoped
    # grant and an internal caller's explicit credentials_cfg are already
    # the owner's explicit route, so the gate does not second-guess them.
    ledger_notes: list[str] = []
    if scope is None and credentials_cfg is None:
        routes, ledger_notes = _apply_ledger_gate(task_list, routes, parent_agent, cfg, top_model=model)
    # Fail closed per task: a task its backend cannot route is refused alone (its entry carries the error); the call
    # is a tool error only when no task can run.
    runnable = [r for r in routes if not r.error]
    if not runnable:
        return tool_error(" ".join(dict.fromkeys(r.error for r in routes)))
    refused = [r.refused_entry(i) for i, r in enumerate(routes) if r.error]
    # Batch-level model/provider labels (transcript headers, completion block): blank when tasks took different
    # routes, so each child reports what it actually runs on.
    creds = runnable[0].creds if all(r.creds == runnable[0].creds for r in runnable) else dict.fromkeys(runnable[0].creds)
    if scope is not None:
        try:
            scope.grant.charge(len(runnable))
        except GrantError as exc:
            return tool_error(str(exc))
    err = _oneshot_spawn_budget(parent_agent, len(runnable))
    if err:
        return tool_error(err)

    overall_start = time.monotonic()
    # Live transcripts: cache/delegation/live/<id>/task-<n>.log per task, a side channel with zero effect on message
    # content or prompt caching. Best-effort: on failure live_paths is empty and delegation proceeds.
    #
    # The transcripts' profile home is resolved from stable parent-owned
    # state (the parent's per-profile storage handle), NOT ambient
    # get_hermes_dir(): this thread may have crossed a raw threading.Thread
    # boundary that dropped the session's _HERMES_HOME_OVERRIDE ContextVar,
    # and process-wide HERMES_HOME is unstable under concurrent
    # multi-profile workers — either way transcripts could land in the
    # wrong profile (#91996). The handle's profile directory IS the
    # home; None falls back to today's ambient resolve
    # (with a warning — that fallback is exactly the #91996 failure mode).
    _live_home = _parent_live_home(parent_agent)

    live_deleg_id, live_writers, live_paths = live_log.create_live_transcripts(
        task_list, context, model=creds.get("model"), provider=creds.get("provider"),
        home=_live_home,
    )
    if refused:  # settled before anything runs: transcripts and manifest show the refusal (async units skip them)
        _settle_refused_transcripts(refused, live_deleg_id, live_writers, _live_home)
    _announce_batch(parent_agent, len(task_list), live_deleg_id)
    origin = _capture_origin()

    children, err = _build_children(
        task_list, task_schemas, routes, top_role=top_role, max_iterations=default_max_iter, parent_agent=parent_agent,
        live_deleg_id=live_deleg_id, live_writers=live_writers, task_images=task_images, sender_id=sender_id,
    )
    if err:
        return tool_error(err)
    if admission is not None:  # from here on children may start: a lost reply must not respawn them
        try:
            admission.note_delegation(live_deleg_id)
        except Exception as exc:
            entries = []
            for i, _, child in children:
                entry = _fabricated_entry(i, "error", str(exc), child)
                entry.pop("_child_role", None)
                entries.append(entry)
            _discard_built_children(children, parent_agent)
            _settle_refused_transcripts(entries, live_deleg_id, live_writers, _live_home, completed=True)
            raise
    batch = _Batch(
        task_list, children, parent_agent, creds, context, top_role, max_children,
        live_deleg_id, live_writers, live_paths, *origin, overall_start,
        live_home=_live_home, refused=refused, admission=admission, ledger_notes=ledger_notes,
    )
    return _run_batch(batch, background)
