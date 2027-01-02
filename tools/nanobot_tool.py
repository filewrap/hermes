"""Nanobots: tiny single-shot helpers the main agent runs in place.

A nanobot is one small job, done by a minimal child agent that runs
synchronously inside the parent's turn and returns a short plain-text
answer. It keeps no memory, writes no record, has no persistent session or
ledger, and cannot be resumed or retried: a single failure is one line,
``Couldn't do that: <reason>``, and the parent decides what to do next.

Execution budgets default from the ``nanobot`` config section; the parent may set
``timeout_seconds``, ``max_tokens`` and ``max_iterations`` per call, and
``0`` means no limit for that call (no timeout — it runs until it
finishes or is stopped; no token cap; no step cap). The parent may also
pass per-call ``instructions`` — rules that apply to the child for this
query only — and ``allow_web=False``, which takes the web away from the
child for that call. ``max_per_turn`` stays config-only. Depth is 0 by
construction: the child's toolset holds only read-only tools, so it
cannot delegate, write, run commands, or send messages. The model is
inherited from the parent unless ``nanobot.model`` names one. No rich
messages from the helper itself. The parent may display its lifecycle. Batch results and in-memory draft proposals use JSON.

A string task keeps the historical plain response. One array of tasks uses
the bounded worker pool; ordering follows input, not completion. The configured
per-turn start quota, parent/model concurrency policy and optional nanobot.max_parallel
apply independently. Token limits are checked between model iterations, not
a promise about the size of the final response or the provider invoice.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from contextvars import copy_context
import difflib
import time
from uuid import uuid4
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any, Optional

from agent.subagents import config as delegate_tool_config
from agent.subagents.toolsets import _blocked_toolsets_for_role
from tools.registry import registry

logger = logging.getLogger("tools.nanobot")

# Defaults for the nanobot.* config section (see hermes_cli/config_defaults.py).
DEFAULT_MAX_ITERATIONS = 10
DEFAULT_MAX_TOKENS = 100_000
DEFAULT_TIMEOUT_SECONDS = 120
DEFAULT_MAX_PER_TURN = 5
TASK_MAX_CHARS = 32_000
INSTRUCTIONS_MAX_CHARS = 8_000
_TIMEOUT_GRACE_SECONDS = 10
_FAILURE_PREFIX = "Couldn't do that: "
# The child's toolset: read files, search files, web search and extract.
# Nothing that writes, executes, messages, or delegates.
NANOBOT_TOOLSET = "nanobot_readonly"
# The same read-only set with the web taken away, for calls whose parent
# said allow_web=False. Shell and contact with other agents are never in
# either set: there is no tool for them, so no task can order them done.
NANOBOT_TOOLSET_NO_WEB = "nanobot_readonly_noweb"

NANOBOT_SYSTEM_PROMPT = (
    "You are a nanobot: a tiny single-shot helper. Do the ONE task in the user message, then stop.\n"
    "You are read-only: you may read files and the web. You cannot write files, run commands, send messages, or call other agents.\n"
    "Answer briefly, in plain text. No preamble, no fences.\n"
    "If you cannot do the task, say so in one line and stop."
)


def _load_config() -> dict:
    """The ``nanobot`` config section (read-only — do NOT mutate). Same loader
    precedence as the delegation section: shared ``load_config_readonly()``
    (follows HERMES_HOME/profile), except ``HERMES_IGNORE_USER_CONFIG=1``,
    which only the legacy loader honors."""
    if os.environ.get("HERMES_IGNORE_USER_CONFIG") != "1":
        try:
            from hermes_cli.config import load_config_readonly

            cfg = load_config_readonly().get("nanobot") or {}
            if isinstance(cfg, dict):
                return cfg
        except Exception:
            logger.debug("nanobot: shared config read failed; falling back to CLI_CONFIG", exc_info=True)
    try:
        from cli import CLI_CONFIG

        cfg = CLI_CONFIG.get("nanobot") or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        logger.debug("nanobot: CLI_CONFIG read failed; using defaults", exc_info=True)
        return {}


def _int_knob(cfg: dict, key: str, default: int, floor: int) -> int:
    """``nanobot.<key>`` as an int (``floor`` is the smallest legal value);
    an invalid value logs a warning and yields the default."""
    raw = cfg.get(key)
    if raw is None or isinstance(raw, bool):
        if raw is not None:
            logger.warning("nanobot.%s=%r is not a valid integer; using default %s", key, raw, default)
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("nanobot.%s=%r is not a valid integer; using default %s", key, raw, default)
        return default
    return max(floor, value)


def _non_negative_int(raw: Any, key: str, default: int) -> int:
    """A nanobot knob as a non-negative int: 0 stays 0 (no limit); an
    invalid or negative value logs a warning and yields the default."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        logger.warning("nanobot.%s=%r is not a valid integer; using default %s", key, raw, default)
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("nanobot.%s=%r is not a valid integer; using default %s", key, raw, default)
        return default
    if value < 0:
        logger.warning("nanobot.%s=%r is not a valid integer; using default %s", key, raw, default)
        return default
    return value


def _get_max_iterations(cfg: Optional[dict] = None) -> int:
    """Step cap per nanobot; 0 = no step cap."""
    return _non_negative_int(
        (cfg if cfg is not None else _load_config()).get("max_iterations"),
        "max_iterations", DEFAULT_MAX_ITERATIONS)


def _get_max_tokens(cfg: Optional[dict] = None) -> int:
    """Token budget per nanobot; 0 = no cap."""
    return _non_negative_int(
        (cfg if cfg is not None else _load_config()).get("max_tokens"),
        "max_tokens", DEFAULT_MAX_TOKENS)


def _get_timeout_seconds(cfg: Optional[dict] = None) -> int:
    """Wall-clock cap per nanobot, in seconds; 0 = no timeout (the child
    runs until it finishes or the parent stops it)."""
    return _non_negative_int(
        (cfg if cfg is not None else _load_config()).get("timeout_seconds"),
        "timeout_seconds", DEFAULT_TIMEOUT_SECONDS)


def _child_max_iterations(cfg: dict) -> int:
    """The step cap to hand the child agent: the loop's own unlimited
    value (sys.maxsize, its default) when the cap is 0 — a literal 0
    would let the child take no steps at all — else the cap."""
    max_iterations = _get_max_iterations(cfg)
    return sys.maxsize if max_iterations == 0 else max_iterations


def _get_instructions(cfg: Optional[dict] = None) -> str:
    """Per-call rules for the child, if the parent passed any."""
    raw = (cfg if cfg is not None else _load_config()).get("instructions")
    return raw.strip() if isinstance(raw, str) and raw.strip() else ""


def _get_allow_web(cfg: Optional[dict] = None) -> bool:
    """Whether the child may reach the web on this call (default True)."""
    raw = (cfg if cfg is not None else _load_config()).get("allow_web")
    return raw if isinstance(raw, bool) else True


def _effective_cfg(cfg: dict, *, timeout_seconds: Any = None, max_tokens: Any = None,
                   max_iterations: Any = None, instructions: Any = None,
                   allow_web: Any = None) -> dict:
    """Config with the parent's per-call values overlaid; None keeps the
    config value. The build and run helpers keep reading the same getters,
    so a per-call value flows through without new signatures."""
    effective = dict(cfg)
    if timeout_seconds is not None:
        effective["timeout_seconds"] = timeout_seconds
    if max_tokens is not None:
        effective["max_tokens"] = max_tokens
    if max_iterations is not None:
        effective["max_iterations"] = max_iterations
    if instructions is not None:
        effective["instructions"] = instructions
    if allow_web is not None:
        effective["allow_web"] = allow_web
    return effective


def _get_max_per_turn(cfg: Optional[dict] = None) -> int:
    return _int_knob(cfg if cfg is not None else _load_config(), "max_per_turn", DEFAULT_MAX_PER_TURN, 1)


def _get_model(cfg: Optional[dict] = None) -> str:
    raw = (cfg if cfg is not None else _load_config()).get("model")
    return raw.strip() if isinstance(raw, str) and raw.strip() else ""


def _one_line(text: Any) -> str:
    """One line of text: whitespace collapsed, capped at 200 chars."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= 200 else flat[:197].rstrip() + "…"


def _failure(reason: Any) -> str:
    return _FAILURE_PREFIX + _one_line(reason)


_ADMISSION_LOCK = threading.Lock()


def _claim_turn_slot(parent_agent: Any, max_per_turn: int, turn_id: str) -> Optional[str]:
    """Reserve a start, atomically, before allocating a child or contacting a provider."""
    with _ADMISSION_LOCK:
        if (getattr(parent_agent, "_current_turn_id", "") or "") != turn_id:
            return "parent turn ended"
        counts = getattr(parent_agent, "_nanobot_calls_by_turn", None)
        if not isinstance(counts, dict):
            counts = {}
            parent_agent._nanobot_calls_by_turn = counts
        for key in [key for key in counts if key != turn_id]:
            del counts[key]
        if counts.get(turn_id, 0) >= max_per_turn:
            return f"nanobot limit reached ({max_per_turn} calls per turn)"
        counts[turn_id] = counts.get(turn_id, 0) + 1
        return None


def _refund_build(parent_agent: Any, turn_id: str) -> None:
    with _ADMISSION_LOCK:
        counts = getattr(parent_agent, "_nanobot_calls_by_turn", None)
        if isinstance(counts, dict) and counts.get(turn_id, 0) > 0:
            counts[turn_id] -= 1


def _allowed(parent_agent: Any, cfg: dict) -> frozenset[str]:
    names = getattr(parent_agent, "valid_tool_names", frozenset())
    if cfg.get("_draft_only") or not isinstance(names, (set, frozenset)):
        return frozenset()
    allowed = {"read_file", "search_files"}
    if _get_allow_web(cfg):
        allowed.update(("web_search", "web_extract"))
    return frozenset(allowed.intersection(names))


def _draft_model_runtime(runtime: dict) -> dict:
    """Pin draft workers to the current configured HTTP inference route only.

    An ACP, Codex app-server or other external-process model has capabilities
    outside Hermes' tool schema. Do not construct it, and do not permit a
    configured fallback chain to switch a draft worker onto such a route.
    """
    from urllib.parse import urlsplit
    from hermes_cli.runtime_provider_backends import _is_external_process_provider

    provider = str(runtime.get("provider") or "").strip().lower()
    requested = str(runtime.get("requested_provider") or provider).strip().lower()
    endpoint = urlsplit(str(runtime.get("base_url") or ""))
    key = runtime.get("api_key")
    if (not provider or provider in {"auto", "moa"} or
            _is_external_process_provider(provider) or
            (requested != provider and _is_external_process_provider(requested)) or
            runtime.get("api_mode") not in {"chat_completions", "anthropic_messages", "codex_responses"} or
            endpoint.scheme not in {"http", "https"} or not endpoint.hostname or
            endpoint.username is not None or endpoint.password is not None or
            not isinstance(key, str) or not key.strip() or
            any(runtime.get(field) for field in ("acp_command", "acp_args", "command", "args"))):
        raise ValueError("drafts require an explicit HTTP inference route without a host process")
    return {**runtime, "fallback_model": [], "skip_background_review": True}


def _build_nanobot_child(parent_agent: Any, cfg: dict) -> Any:
    """Build (don't run) the minimal child: parent's route, read-only tools,
    no memory, no context files, no session record. The parent's tool names
    are untouched: the child resolves within a context-local allowlist."""
    from run_agent import AIAgent

    model = _get_model(cfg) or None
    parent_api_key = getattr(parent_agent, "api_key", None)
    if not parent_api_key and hasattr(parent_agent, "_client_kwargs"):
        parent_api_key = parent_agent._client_kwargs.get("api_key")
    delegation_cfg = delegate_tool_config._load_config()
    from agent.delegation_context import delegated_child_context
    from tools.schemas import scoped_leaf_schema

    allowed = _allowed(parent_agent, cfg)
    with delegated_child_context(), scoped_leaf_schema(allowed):
        runtime = delegate_tool_config._resolve_child_runtime(
            parent_agent, delegation_cfg, parent_api_key, model=model,
            override_provider=None, override_base_url=None, override_api_key=None,
            override_api_mode=None, override_acp_command=None, override_acp_args=None,
        )
        if cfg.get("_draft_only"):
            runtime = _draft_model_runtime(runtime)
        child = AIAgent(
            **runtime, max_iterations=_child_max_iterations(cfg),
            enabled_toolsets=[NANOBOT_TOOLSET_NO_WEB if not _get_allow_web(cfg) else NANOBOT_TOOLSET],
            disabled_toolsets=_blocked_toolsets_for_role("leaf"),
            quiet_mode=True, ephemeral_system_prompt=_system_prompt(cfg),
            log_prefix="[nanobot]", platform="subagent", side_agent=True,
            skip_context_files=True, skip_memory=True, memory_agent_context="subagent",
            clarify_callback=None, iteration_budget=None,
        )
    # The agent constructor can append context-engine schemas after resolution.
    # Pin the effective child list too; no tools at all in proposal-only mode.
    child.tools = [td for td in child.tools if td["function"]["name"] in allowed]
    child.valid_tool_names = {td["function"]["name"] for td in child.tools}
    child._nanobot_allowed = allowed
    # Ephemeral by design: no session row, no transcript, no memory write.
    child._persist_disabled = True
    max_tokens = _get_max_tokens(cfg)
    if max_tokens > 0:
        # The loop's per-worker token cap is a generic per-agent attribute,
        # checked for every agent at the top of each iteration. Only the cap
        # is stamped here (no autonomous run context), so the run branch
        # never fires and the child stops with a budget exit.
        child._autonomous_worker_token_cap = max_tokens
    return child


def _system_prompt(cfg: dict) -> str:
    """The child's system prompt: the base rules plus any per-call rules
    the parent passed for this query. Rules are words; the hard limits
    live in the toolset, not here."""
    instructions = _get_instructions(cfg)
    if not instructions:
        return NANOBOT_SYSTEM_PROMPT
    return NANOBOT_SYSTEM_PROMPT + "\nRules for this call:\n" + instructions


def _nanobot_failure_detail(result: dict, max_iterations: int, max_tokens: int) -> str:
    """Plain-English reason for a non-completed run, from the loop's own verdict."""
    error = result.get("error")
    if isinstance(error, str) and error.strip():
        return _one_line(error)
    exit_reason = str(result.get("turn_exit_reason") or "")
    if "budget" in exit_reason:
        return f"hit its {max_tokens:,}-token limit" if max_tokens > 0 else "hit its token limit"
    if "max_iterations" in exit_reason:
        return f"hit its {max_iterations}-step limit" if max_iterations > 0 else "hit its step limit"
    if result.get("interrupted"):
        return "was interrupted"
    if not (isinstance(result.get("final_response"), str) and result["final_response"].strip()):
        return "empty answer"
    return _one_line(exit_reason) if exit_reason else "failed"


def _settle_nanobot_result(child: Any, result: Any, max_iterations: int, max_tokens: int,
                           started: float) -> tuple[str, str, str]:
    """Classify a settled result (the worker owns cleanup) as ``(text, outcome, detail)``.

    A nanobot keeps no session record; its one trace is a minimal
    delegation-ledger line (lane, outcome, classified failure) so the
    spawn gate's alive/dead evidence includes nanobot runs (V3 item 11)."""
    tokens = getattr(child, "session_total_tokens", 0)
    elapsed = time.monotonic() - started

    def trace(status: str, failure_reason: Any = None, failure_resets_at: Any = None) -> None:
        try:
            from agent.subagents import ledger

            ledger.record_outcome(getattr(child, "provider", None), getattr(child, "model", None),
                                  status, failure_reason=failure_reason,
                                  failure_resets_at=failure_resets_at, kind="nanobot")
        except Exception:
            logger.debug("nanobot ledger trace failed", exc_info=True)

    if not isinstance(result, dict):
        logger.info("[nanobot] failed in %.1fs tokens=%s (non-dict result)", elapsed, tokens)
        trace("failed")
        return "", "failed", "failed"
    text = result.get("final_response")
    if result.get("interrupted"):
        return "", "cancelled", "was interrupted"
    if result.get("completed") and not result.get("failed") and not result.get("error") and isinstance(text, str) and text.strip():
        logger.info("[nanobot] completed in %.1fs tokens=%s", elapsed, tokens)
        trace("completed")
        return text, "completed", ""
    detail = _nanobot_failure_detail(result, max_iterations, max_tokens)
    logger.info("[nanobot] failed in %.1fs tokens=%s: %s", elapsed, tokens, detail)
    trace("failed", result.get("failure_reason"), result.get("failure_resets_at"))
    return "", "failed", detail


class _LeafHandle:
    """Interruptible parent-owned registration. Only the child worker closes its client."""
    def __init__(self, child: Any):
        self.child = child
        self.cancelled = threading.Event()
        self.finished = threading.Event()

    def interrupt(self, message=None, *, tool_reason=None):
        self.cancelled.set()
        try:
            return self.child.interrupt(message, tool_reason=tool_reason or "parent stopped")
        except Exception:
            logger.debug("nanobot interrupt pending", exc_info=True)
            return False

    def hard_interrupt(self, message=None, *, tool_reason=None):
        self.cancelled.set()
        hard = getattr(self.child, "hard_interrupt", None)
        if not callable(hard):
            return self.interrupt(message, tool_reason=tool_reason)
        try:
            return hard(message, tool_reason=tool_reason or "parent stopped")
        except Exception:
            logger.debug("nanobot hard interrupt pending", exc_info=True)
            return False

    close = hard_interrupt
    release_clients = hard_interrupt


def _parent_stopped(parent: Any, turn_id: str) -> bool:
    return (getattr(parent, "_interrupt_requested", False) is True or
            (getattr(parent, "_current_turn_id", "") or "") != turn_id)


def _run_nanobot_child(child: Any, task: str, timeout_seconds: int, cfg: dict,
                       parent: Any, turn_id: str) -> tuple[str, str, str]:
    """Cancel cooperatively. A late result never masquerades as success.
    Winding-down children keep ownership of cleanup until the real run exits."""
    from agent.delegation_context import delegated_child_context
    from agent.daemon_pool import DaemonThreadPoolExecutor
    from tools.schemas import scoped_leaf_schema

    handle = _LeafHandle(child)
    lock = getattr(parent, "_active_children_lock", None)
    active = getattr(parent, "_active_children", None)
    tracked = lock is not None and isinstance(active, list)
    started = time.monotonic()
    def cleanup():
        try:
            child.close()
        except Exception:
            logger.debug("nanobot cleanup failed", exc_info=True)
        finally:
            handle.finished.set()
            if tracked:
                with lock:
                    if handle in active:
                        active.remove(handle)

    def run():
        try:
            if handle.cancelled.is_set() or _parent_stopped(parent, turn_id):
                return {"interrupted": True}
            with delegated_child_context(str(getattr(child, "session_id", "") or "")), \
                    scoped_leaf_schema(getattr(child, "_nanobot_allowed", frozenset())):
                # Actual executor entry, after capacity and cancellation checks. A
                # queued/rejected job is never counted as working.
                _nano_event(getattr(child, "_telegram_worker_callback", None), getattr(child, "_telegram_worker_id", None),
                            "subagent.start", provider=getattr(child, "provider", None),
                            model=getattr(child, "model", None))
                return child.run_conversation(task)
        finally:
            cleanup()

    # A provider which ignores interrupt may stay alive after the caller's timeout.
    # Bound such workers across batches on the same parent rather than reusing their slots.
    if tracked:
        busy = False
        with lock:
            busy = sum(isinstance(x, _LeafHandle) for x in active) >= _workers(cfg)
            if not busy:
                active.append(handle)
        if busy:
            cleanup()
            _refund_build(parent, turn_id)
            return "", "not_started", "active worker capacity occupied; job not started"
    executor = DaemonThreadPoolExecutor(max_workers=1)
    try:
        try:
            future = executor.submit(copy_context().run, run)
        except BaseException:
            cleanup()
            _refund_build(parent, turn_id)
            raise
        while True:
            cancelled = handle.cancelled.is_set() or _parent_stopped(parent, turn_id)
            remaining = timeout_seconds - (time.monotonic() - started)
            if cancelled or (timeout_seconds and remaining <= 0):
                reason = "parent stopped" if cancelled else f"timed out after {timeout_seconds}s"
                handle.hard_interrupt(tool_reason=reason)
                settled = handle.finished.wait(_TIMEOUT_GRACE_SECONDS)
                return "", "cancelled" if cancelled else "timeout", reason + ("" if settled else "; worker still stopping")
            try:
                result = future.result(timeout=min(.1, remaining) if timeout_seconds else .1)
            except FutureTimeoutError:
                if future.done():
                    # A provider can itself raise TimeoutError; distinguish it from polling.
                    result = future.result()
                else:
                    continue
            if handle.cancelled.is_set() or _parent_stopped(parent, turn_id):
                return "", "cancelled", "parent stopped"
            if timeout_seconds and time.monotonic() - started >= timeout_seconds:
                return "", "timeout", f"timed out after {timeout_seconds}s"
            return _settle_nanobot_result(child, result, _get_max_iterations(cfg), _get_max_tokens(cfg), started)
    finally:
        executor.shutdown(wait=False)


def _workers(cfg: dict) -> int:
    # Concurrency is an executor setting, distinct from how many jobs may be queued.
    owner_cap = min(delegate_tool_config._get_max_concurrent_children(),
                    delegate_tool_config._get_max_concurrent_per_model(), _get_max_per_turn(cfg))
    return min(owner_cap, _int_knob(cfg, "max_parallel", owner_cap, 1))


def _per_call_int(value: Any) -> Optional[int]:
    """A per-call budget as an int, or None when the value is unusable.
    Bools are not numbers here; a float must be whole."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    return None


def nanobot(task: Any, parent_agent: Any = None, timeout_seconds: Any = None,
            max_tokens: Any = None, max_iterations: Any = None,
            instructions: Any = None, allow_web: Any = None, draft_text: Any = None,
            save_draft: bool = False) -> str:
    """Run one small read-only job in place and return its short answer.

    Synchronous: the parent's turn waits for the answer. No record is
    kept and nothing is retried; every failure is one line. The parent
    may set the time, token and step budget for this call (0 = no limit
    for that call), add rules that apply to the child for this query
    only, and turn the child's web access off for this call; anything it
    leaves out falls back to the nanobot config section."""
    cfg = _load_config()
    if parent_agent is None:
        return _failure("needs a live session")
    from agent.subagents.run_grants import scope_of
    if scope_of(parent_agent) is not None:
        return _failure("this turn only authorized bounded delegate workers; nanobot has no granted route")
    if not isinstance(save_draft, bool):
        return _failure("save_draft must be true or false")
    if save_draft and (draft_text is None or isinstance(task, list)):
        return _failure("save_draft requires a single draft_text task")
    if isinstance(task, list):
        return _batch(task, parent_agent, cfg, timeout_seconds, max_tokens, max_iterations, instructions, allow_web, draft_text)
    _, value = _single(task, parent_agent, cfg, timeout_seconds, max_tokens, max_iterations, instructions, allow_web, draft_text,
                       save_draft=save_draft)
    return value


def _nano_event(cb, job, event, **facts):
    if callable(cb):
        try:
            cb(event, subagent_id=job, worker_kind="nanobot", **facts)
        except Exception:
            logger.debug("Could not report nanobot status", exc_info=True)


def _single(task, parent_agent, cfg, timeout_seconds, max_tokens, max_iterations, instructions, allow_web, draft_text,
            *, expected_turn=None, save_draft=False, job_id=None):
    cb = getattr(parent_agent, "_telegram_worker_callback", None)
    job_id = job_id or ("nano:" + uuid4().hex if callable(cb) else None)
    state = "failed"
    try:
        state, result = _single_inner(task, parent_agent, cfg, timeout_seconds, max_tokens, max_iterations,
            instructions, allow_web, draft_text, expected_turn=expected_turn, save_draft=save_draft,
            job_id=job_id, status_callback=cb)
        return state, result
    finally:
        if job_id:
            _nano_event(cb, job_id, "subagent.complete", status=state)


def _single_inner(task, parent_agent, cfg, timeout_seconds, max_tokens, max_iterations, instructions, allow_web, draft_text,
                  *, expected_turn, save_draft, job_id, status_callback):
    if not isinstance(task, str) or not task.strip():
        return "not_started", _failure("empty task")
    if len(task) > TASK_MAX_CHARS:
        return "not_started", _failure(f"task too long ({len(task):,} chars; max {TASK_MAX_CHARS:,})")
    if timeout_seconds is not None:
        timeout_seconds = _per_call_int(timeout_seconds)
        if timeout_seconds is None:
            return "not_started", _failure("bad timeout_seconds: use 0 for no limit, or a positive number")
    if max_tokens is not None:
        max_tokens = _per_call_int(max_tokens)
        if max_tokens is None:
            return "not_started", _failure("bad max_tokens: use 0 for no cap, or a positive number")
    if max_iterations is not None:
        max_iterations = _per_call_int(max_iterations)
        if max_iterations is None:
            return "not_started", _failure("bad max_iterations: use 0 for no cap, or a positive number")
    if instructions is not None and not isinstance(instructions, str):
        return "not_started", _failure("bad instructions: use text")
    if instructions is not None and len(instructions) > INSTRUCTIONS_MAX_CHARS:
        return "not_started", _failure(f"instructions too long ({len(instructions):,} chars; max {INSTRUCTIONS_MAX_CHARS:,})")
    if allow_web is not None and not isinstance(allow_web, bool):
        return "not_started", _failure("bad allow_web: use true or false")
    cfg = _effective_cfg(cfg, timeout_seconds=timeout_seconds, max_tokens=max_tokens,
                         max_iterations=max_iterations, instructions=instructions,
                         allow_web=allow_web)
    if draft_text is not None:
        if not isinstance(draft_text, str) or len(draft_text) > TASK_MAX_CHARS:
            return "not_started", _failure("draft_text must be supplied text within the nanobot task size")
        cfg["_draft_only"] = True
        cfg["allow_web"] = False
        task += "\nReturn only the proposed complete replacement text, not a diff. Source text follows:\n" + draft_text
    turn_id = expected_turn if expected_turn is not None else (getattr(parent_agent, "_current_turn_id", "") or "")
    if _parent_stopped(parent_agent, turn_id):
        return "not_started", _failure("parent stopped")
    if job_id:
        _nano_event(status_callback, job_id, "subagent.spawn_requested", goal=task.split("\n", 1)[0])
    grant = None
    if save_draft:
        from tools.nanobot_draft_artifact import DraftArtifactRefused, authorize_draft_artifact
        try:
            grant = authorize_draft_artifact(parent_agent, max_bytes=TASK_MAX_CHARS * 4)
        except DraftArtifactRefused as exc:
            return "not_started", _failure(f"draft artifact refused: {exc}")
        except (OSError, RuntimeError, TypeError, ValueError):
            return "not_started", _failure("could not validate the owner's approved draft workspace")
    slot_error = _claim_turn_slot(parent_agent, _get_max_per_turn(cfg), turn_id)
    if slot_error is not None:
        return "not_started", _failure(slot_error)
    try:
        child = _build_nanobot_child(parent_agent, cfg)
    except Exception as exc:
        _refund_build(parent_agent, turn_id)
        logger.warning("[nanobot] build failed: %s", exc, exc_info=True)
        return "not_started", _failure(str(exc) or "could not start")
    if callable(status_callback):
        child._telegram_worker_id = job_id
        child._telegram_worker_callback = status_callback
    logger.info("[nanobot] start model=%s timeout=%ss tokens=%s allow_web=%s",
                getattr(child, "model", "") or "", _get_timeout_seconds(cfg),
                _get_max_tokens(cfg), _get_allow_web(cfg))
    try:
        text, outcome, detail = _run_nanobot_child(child, task, _get_timeout_seconds(cfg), cfg, parent_agent, turn_id)
    except Exception as exc:
        logger.warning("[nanobot] run failed: %s", exc, exc_info=True)
        return "failed", _failure(str(exc) or "failed")
    if outcome == "completed":
        if draft_text is not None:
            diff = list(difflib.unified_diff(draft_text.splitlines(), text.splitlines(),
                                             fromfile="supplied-text", tofile="proposed-text", lineterm=""))
            proposal = {"status": "proposed", "applied": False, "replacement_text": text, "line_diff": diff}
            if grant is not None:
                from tools.nanobot_draft_artifact import DraftArtifactCancelled, DraftArtifactRefused
                try:
                    proposal["artifact"] = grant.publish(text, lambda: _parent_stopped(parent_agent, turn_id))
                except DraftArtifactCancelled as exc:
                    return "cancelled", _failure(exc)
                except DraftArtifactRefused as exc:
                    return "failed", _failure(f"draft artifact refused: {exc}")
                except (OSError, RuntimeError, TypeError, ValueError):
                    return "failed", _failure("draft artifact publication failed")
            return "proposed", json.dumps(proposal, ensure_ascii=False)
        return "completed", text.strip()
    return outcome, _failure(detail)


def _batch(tasks, parent, cfg, timeout, tokens, iterations, instructions, web, draft):
    from agent.daemon_pool import DaemonThreadPoolExecutor

    if draft is not None:
        return _failure("supply draft_text only for a single task")
    if not tasks or any(not isinstance(t, str) or not t.strip() or len(t) > TASK_MAX_CHARS for t in tasks):
        return _failure("batch requires nonempty, valid task strings")
    quota = _get_max_per_turn(cfg)
    if len(tasks) > quota:
        return _failure(f"batch exceeds configured per-turn budget ({quota}); no jobs started")
    turn_id = getattr(parent, "_current_turn_id", "") or ""
    batch_id = uuid4().hex
    cb = getattr(parent, "_telegram_worker_callback", None)
    if callable(cb):
        for index, text in enumerate(tasks, 1):
            _nano_event(cb, f"{batch_id}:{index}", "subagent.spawn_requested", goal=text)
    def one(job):
        index, text = job
        if _parent_stopped(parent, turn_id):
            state, value = "cancelled", _failure("parent stopped")
            _nano_event(cb, f"{batch_id}:{index+1}", "subagent.complete", status=state)
        else:
            state, value = _single(text, parent, cfg, timeout, tokens, iterations, instructions, web, None, expected_turn=turn_id,
                                   job_id=f"{batch_id}:{index+1}")
        return {"job": f"{batch_id}:{index+1}", "status": state, "result": value}
    with DaemonThreadPoolExecutor(max_workers=min(len(tasks), _workers(cfg))) as pool:
        jobs = [pool.submit(copy_context().run, one, job) for job in enumerate(tasks)]
        results = [f.result() for f in jobs]
    return json.dumps({"route": "nanobot", "jobs": results}, ensure_ascii=False)


def _describe(max_iterations: int, max_tokens: int, timeout_seconds: int, max_per_turn: int) -> str:
    """The tool description: what a nanobot is, when to use it, and its caps."""
    step_cap = "no step cap" if max_iterations == 0 else f"{max_iterations} steps"
    token_cap = "no token cap" if max_tokens == 0 else f"{max_tokens:,d} tokens"
    time_cap = "no time limit" if timeout_seconds == 0 else f"{timeout_seconds} seconds"
    return (
        "Use this route when the user asks for nanobots. Run a single small job or a batch of independent task strings. "
        "A batch returns ordered job IDs and results. Single-task draft_text returns a proposed replacement and never applies it. "
        "save_draft can save that proposal as a separate temporary artifact for a locally approved owner project. "
        "The helper runs in place and disappears: it remembers nothing, keeps no record, and cannot be resumed or retried. "
        "It can only read files and the web; it cannot write, run commands, send messages, or call other agents. "
        "Use it for a lookup, a short summary, or a small rewrite that stands alone. "
        "Do not use it for work that needs the full conversation, for multi-step jobs, or for anything that changes state. "
        f"Default budgets: {step_cap}, {token_cap} checked between steps, {time_cap} to request stop, "
        f"and at most {max_per_turn} times per turn. "
        "You may set its time, token and step budget per call (0 means no limit for that call), "
        "add rules that apply to it for this call only, and turn its web access off for the call."
    )


NANOBOT_SCHEMA = {
    "name": "nanobot",
    "description": _describe(DEFAULT_MAX_ITERATIONS, DEFAULT_MAX_TOKENS, DEFAULT_TIMEOUT_SECONDS, DEFAULT_MAX_PER_TURN),
    "parameters": {
        "type": "object",
        "properties": {
            "task": {
                "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                "description": "One short task string, or an ordered list of independent task strings.",
            },
            "draft_text": {"type": "string", "description": "Optional supplied text to revise in memory; returns a proposal only."},
            "save_draft": {"type": "boolean", "description": "Opt into saving the generated draft artifact if the local owner pre-approved this workspace. Never modifies project files."},
            "timeout_seconds": {
                "type": "integer",
                "description": "Wall-clock limit in seconds for this call. 0 means no time limit: it runs until it finishes or the parent stops it. Leave out to use the configured default.",
            },
            "max_tokens": {
                "type": "integer",
                "description": "Token budget for this call. 0 means no token cap. Leave out to use the configured default.",
            },
            "max_iterations": {
                "type": "integer",
                "description": "Step cap for this call. 0 means no step cap: it keeps going until it finishes or the parent stops it. Leave out to use the configured default.",
            },
            "instructions": {
                "type": "string",
                "description": "Extra rules for this call, applied to the helper for this query only. Use it to forbid things the task must not use, such as web access or contact with other helpers.",
            },
            "allow_web": {
                "type": "boolean",
                "description": "Set false to take web access away from the helper for this call. The helper then cannot reach the web even if the task asks it to.",
            },
        },
        "required": ["task"],
        "additionalProperties": False,
    },
}


def _build_dynamic_schema_overrides() -> dict:
    """Rebuild the description from the live caps so it stays truthful when the config changes."""
    return {"description": _describe(
        _get_max_iterations(), _get_max_tokens(), _get_timeout_seconds(), _get_max_per_turn())}


registry.register(
    name="nanobot",
    toolset="delegation",
    schema=NANOBOT_SCHEMA,
    handler=lambda args, **kw: nanobot(
        task=args.get("task"), parent_agent=kw.get("parent_agent"),
        timeout_seconds=args.get("timeout_seconds"), max_tokens=args.get("max_tokens"),
        max_iterations=args.get("max_iterations"),
        instructions=args.get("instructions"), allow_web=args.get("allow_web"), draft_text=args.get("draft_text"),
        save_draft=args.get("save_draft", False),
    ),
    dynamic_schema_overrides=_build_dynamic_schema_overrides,
)
