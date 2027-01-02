"""Tool-call loop guardrail primitives (no-limits build).

Enforcement is REMOVED: the controller is kept importable (names, config
parsing, helpers) but every decision is ``allow`` — a turn is never blocked,
warned, or halted for repeating identical/failing tool calls, and the per-turn
web-search / subagent caps are unenforced. The one exception is the
not-a-JSON-object arguments streak (port of Kilo-Org/kilocode#14163): after
``loop_caps.max_invalid_arguments`` consecutive malformed calls the turn stops,
regardless of the no-limits downgrade. The only remaining backstop against
a runaway turn is otherwise the turn-level iteration budget in the conversation
loop (``agent/conversation_loop.py``), which bounds total API calls, not what
the agent may do.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections import deque
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Mapping

from utils import safe_json_loads
from tools.results import (
    GUARDRAIL_REFUSAL_KEY, shape_failure_error, file_mutation_result_landed, has_failure_marker, is_guardrail_refusal,
    is_user_decline, tool_may_have_side_effect)
from agent.redaction.cut import hidden_head, hidden_strings
from agent.tool_dispatch_helpers import _append_subdir_hint_to_multimodal
from session_rules.turns import _is_multimodal_tool_result


IDEMPOTENT_TOOL_NAMES = frozenset({
    "read_file", "search_files", "web_search", "web_extract", "session_search", "skill_view", "skills_list",
    "browser_snapshot", "browser_console", "browser_get_images",
    # Deferred-tool bridge lookups: a deterministic catalog query that always "succeeds", so only
    # the no-progress detector can see a search re-issued for a capability the catalog lacks.
    "tool_search", "tool_describe",
})

# Pollers: legitimately re-invoked with identical args; the identical-call NOTICE never fires.
STALL_GUARD_REPEATABLE_TOOLS = frozenset({"process_manage"})
_STALL_GUARD_REPEATABLE_SUFFIXES = ("_get_result", "_poll")  # generated / MCP poller conventions
# Nth consecutive identical (tool, args, result) call that fires the notice; 3 tolerates one double-check.
STALL_GUARD_IDENTICAL_CALL_THRESHOLD = 3
# Repeating multi-call cycles (A,B,A,B,... with identical args AND results) defeat the
# consecutive streak above — every alternation resets it, so a model replaying the same
# 2–4 call batch each iteration ran to the budget unflagged (port of can1357/oh-my-pi#10521,
# which widened their loop guard from single-call turns to whole tool-call batches).
# Longest cycle period detected; laps reuse the streak thresholds (notice at
# STALL_GUARD_IDENTICAL_CALL_THRESHOLD laps, halt at no_progress_block_after laps).
_STALL_GUARD_MAX_CYCLE_PERIOD = 4
# History window: enough for block_after laps of the longest cycle plus slack.
_STALL_GUARD_CYCLE_HISTORY = 64
# From the 2nd byte-identical repeat the duplicate payload becomes a reference stub; smaller results
# aren't worth it, errors never are. The args preview keeps WHAT was called if compression evicts the original.
IDENTICAL_RESULT_STUB_MIN_CHARS = 512
_RESULT_STUB_ARGS_PREVIEW_CHARS = 120

# Tools whose "failure" is normal work output (red test run, empty grep, page timeout).
# same_tool_failure (DIFFERENT commands) never halts these; only an exact-args replay with
# no intervening change, or an identical-result streak, can.
FAILURE_TOLERANT_TOOL_NAMES = frozenset({
    "terminal", "execute_code", "process_manage", "process", "browser_navigate", "web_extract",
})

# A successful call to one of these marks progress for every failing signature still counted
# this turn: the next retry is a new experiment (edit -> re-run), not a replay.
PROGRESS_RESET_TOOL_NAMES = frozenset({
    "write_file", "patch", "terminal", "execute_code", "browser_click", "browser_type", "browser_press",
    "browser_navigate", "process_manage", "process", "delegate_task", "send_message", "cronjob",
    "cronjob_manage", "todo", "todo_list", "memory", "skill_manage",
})

_BOOL_FIELDS = ("warnings_enabled", "hard_stop_enabled", "non_interactive_hard_stop_enabled")
# Threshold field -> (nested section, nested key). The flat legacy key is the field name itself.
_THRESHOLD_SOURCES: dict[str, tuple[str, str]] = {
    "exact_failure_warn_after": ("warn_after", "exact_failure"),
    "same_tool_failure_warn_after": ("warn_after", "same_tool_failure"),
    "no_progress_warn_after": ("warn_after", "idempotent_no_progress"),
    "exact_failure_block_after": ("hard_stop_after", "exact_failure"),
    "same_tool_failure_halt_after": ("hard_stop_after", "same_tool_failure"),
    "no_progress_block_after": ("hard_stop_after", "idempotent_no_progress"),
}

# Per-turn caps on runaway-prone tools (counters reset in reset_for_turn).
_DEFAULT_MAX_WEB_SEARCHES_PER_TURN = 50
_DEFAULT_MAX_SUBAGENTS_PER_TURN = 50
# Consecutive tool calls whose arguments were not a JSON object (the tool never ran). Counted per
# TURN across tools, so alternating tools or alternating malformed payloads cannot keep the loop
# alive; any call that reaches a tool clears it. A harness-side rejection has no legitimate retry
# past the first correction, so this fires regardless of hard_stop_enabled, like the other caps
# (port of Kilo-Org/kilocode#14163).
_DEFAULT_MAX_INVALID_ARGUMENTS_PER_TURN = 3

# Interactive surfaces plus bounded supervised task loops (subagent stopped by its parent;
# api_server has a live client) doing real edit -> re-run work keep the warn-only default.
_ATTENDED_PLATFORMS = frozenset({"cli", "tui", "desktop", "acp", "subagent", "api_server"})


def is_stall_guard_repeatable(tool_name: str) -> bool:
    """Whether a tool is exempt from the identical-call loop notice."""
    return tool_name in STALL_GUARD_REPEATABLE_TOOLS or tool_name.endswith(_STALL_GUARD_REPEATABLE_SUFFIXES)


def _is_non_interactive_platform(platform: str | None) -> bool:
    """True for gateway/cron sessions where tool loops are unattended."""
    if not isinstance(platform, str) or not platform.strip():
        return False
    return platform.strip().lower() not in _ATTENDED_PLATFORMS


@dataclass(frozen=True)
class LoopCapConfig:
    """Per-turn ceilings on web_search calls / subagent spawns. No-limits: parsed
    for config compatibility but UNENFORCED — ``_check_loop_cap`` always allows."""

    max_web_searches: int = _DEFAULT_MAX_WEB_SEARCHES_PER_TURN
    max_subagents: int = _DEFAULT_MAX_SUBAGENTS_PER_TURN
    max_invalid_arguments: int = _DEFAULT_MAX_INVALID_ARGUMENTS_PER_TURN

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> LoopCapConfig:
        """Build config from the ``tool_loop_guardrails.loop_caps`` section."""
        if not isinstance(data, Mapping):
            return cls()
        return cls(**{f.name: _int_at_least(data.get(f.name), f.default, 0) for f in fields(cls)})


@dataclass(frozen=True)
class ToolCallGuardrailConfig:
    """Thresholds for per-turn tool-call loop detection. No-limits: parsed for
    config compatibility but UNENFORCED — the controller always allows."""

    warnings_enabled: bool = True
    hard_stop_enabled: bool = False
    non_interactive_hard_stop_enabled: bool = True
    exact_failure_warn_after: int = 2
    exact_failure_block_after: int = 1
    same_tool_failure_warn_after: int = 3
    same_tool_failure_halt_after: int = 8
    no_progress_warn_after: int = 2
    no_progress_block_after: int = 1
    idempotent_tools: frozenset[str] = field(default_factory=lambda: IDEMPOTENT_TOOL_NAMES)
    loop_caps: LoopCapConfig = field(default_factory=LoopCapConfig)

    @classmethod
    def from_mapping(
        cls, data: Mapping[str, Any] | None, *, platform: str | None = None,
    ) -> ToolCallGuardrailConfig:
        """Build config from `tool_loop_guardrails`; nested ``warn_after`` / ``hard_stop_after`` win over flat legacy keys."""
        if not isinstance(data, Mapping):
            data = {}
        d = cls()
        flags = {name: _as_bool(data.get(name), getattr(d, name)) for name in _BOOL_FIELDS}
        if flags["non_interactive_hard_stop_enabled"] and _is_non_interactive_platform(platform):
            flags["hard_stop_enabled"] = True

        def threshold(name: str, section_name: str, key: str) -> int:
            section = data.get(section_name)
            nested = section.get(key, data.get(name)) if isinstance(section, Mapping) else data.get(name)
            return _int_at_least(nested, getattr(d, name), 1)

        thresholds = {name: threshold(name, *src) for name, src in _THRESHOLD_SOURCES.items()}
        return cls(loop_caps=LoopCapConfig.from_mapping(data.get("loop_caps")), **flags, **thresholds)


@dataclass(frozen=True)
class IdenticalCallObservation:
    """``notice`` is appended after the result, ``stub`` replaces a byte-identical duplicate result;
    ``kind`` names the detector behind the notice (``identical_call_streak`` / ``identical_cycle``)."""

    notice: str | None = None
    stub: str | None = None
    kind: str | None = None
    # Compatibility with upstream's IdenticalCallObservation (11da2bebc7): the
    # fork's no-limits build never steers, so this is always None here; it
    # exists so callers written against the upstream shape do not AttributeError.
    steer: ToolGuardrailDecision | None = None


@dataclass(frozen=True)
class ToolCallSignature:
    """Stable, non-reversible identity for a tool name plus canonical args."""

    tool_name: str
    args_hash: str

    @classmethod
    def from_call(cls, tool_name: str, args: Mapping[str, Any] | None) -> ToolCallSignature:
        return cls(tool_name=tool_name, args_hash=_sha256(canonical_tool_args(args or {})))

    def to_metadata(self) -> dict[str, str]:
        """Return public metadata without raw argument values."""
        return asdict(self)


@dataclass(frozen=True)
class ToolGuardrailDecision:
    """Decision returned by the tool-call guardrail controller."""

    action: str = "allow"  # allow | warn | block | halt
    code: str = "allow"
    message: str = ""
    tool_name: str = ""
    count: int = 0
    signature: ToolCallSignature | None = None

    @property
    def allows_execution(self) -> bool:
        return self.action in {"allow", "warn"}

    @property
    def should_halt(self) -> bool:
        return self.action in {"block", "halt"}

    def to_metadata(self) -> dict[str, Any]:
        data = asdict(self)
        if data["signature"] is None:
            del data["signature"]
        return data


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def canonical_tool_args(args: Mapping[str, Any]) -> str:
    """Return sorted compact JSON for parsed tool arguments."""
    if not isinstance(args, Mapping):
        raise TypeError(f"tool args must be a mapping, got {type(args).__name__}")
    return _canonical_json(args)


def classify_tool_failure(tool_name: str, result: str | None) -> tuple[bool, str]:
    """Fallback classifier used only when callers don't pass ``failed``; mirrors
    ``agent.display._detect_tool_failure`` so the guardrail never disagrees with the CLI's ``[error]`` tag."""
    if result is None or file_mutation_result_landed(tool_name, result):
        return False, ""

    # A harness REFUSAL of a redundant call (repeated identical read/search) carries
    # ``"error"`` for the model's benefit -- exactly what the substring test below keys
    # on -- but nothing failed; counting it lets the cheap refusal feed the streak that
    # fires the next, harder one. Mirrored in ``agent.display._detect_tool_failure``.
    if is_guardrail_refusal(result) or is_user_decline(result):
        return False, ""

    if tool_name == "terminal":
        data = safe_json_loads(result)
        exit_code = data.get("exit_code") if isinstance(data, dict) else None
        return (True, f" [exit {exit_code}]") if exit_code is not None and exit_code != 0 else (False, "")

    data = safe_json_loads(result)
    if isinstance(data, dict):
        failed = data.get("success") is False
        if tool_name == "memory" and failed and "exceed the limit" in data.get("error", ""):
            return True, " [full]"
        # Same rule as _detect_tool_failure: a JSON object is judged by its top-level
        # shape, never by a substring scan of its nested content.
        err = data.get("error") or data.get("message")
        return (True, " [error]") if (err and (failed or "error" in data)) or shape_failure_error(data) else (False, "")
    return (True, " [error]") if has_failure_marker(result) else (False, "")


# Guardrail verdict text injected into the conversation, keyed by decision code.
# ``same_tool_failure_warning`` is built by _tool_failure_recovery_hint (tool-specific).
_DECISION_MESSAGES: dict[str, str] = {
    "repeated_exact_failure_block": (
        "Blocked {tool_name}: the same tool call failed {count} times with identical arguments. "
        "Stop retrying it unchanged; change strategy or explain the blocker."
    ),
    "idempotent_no_progress_block": (
        "Blocked {tool_name}: this read-only call returned the same result {count} times. "
        "Stop repeating it unchanged; use the result already provided or try a different query."
    ),
    "same_tool_failure_halt": (
        "Stopped {tool_name}: it failed {count} times this turn. "
        "Stop retrying the same failing tool path and choose a different approach."
    ),
    "repeated_exact_failure_warning": (
        "{tool_name} has failed {count} times with identical arguments. This looks like a loop; "
        "inspect the error and change strategy instead of retrying it unchanged."
    ),
    "idempotent_no_progress_warning": (
        "{tool_name} returned the same result {count} times. Use the result already provided "
        "or change the query instead of repeating it unchanged."
    ),
    "identical_call_streak_halt": (
        "Stopped {tool_name}: the same call with identical arguments returned the same result "
        "{count} times in a row. Stop repeating it unchanged; use the result already provided or change strategy."
    ),
    "identical_cycle_halt": (
        "Stopped {tool_name}: the same repeating cycle of tool calls (period {period}) with identical "
        "arguments and identical results has run {count} times. Repeating the batch unchanged is not "
        "progress; use the results already provided or change strategy."
    ),
    "loop_web_search_cap": (
        "Blocked web_search: this turn has already made {cap} web searches, the per-turn limit. "
        "This looks like a runaway search loop. Work with the results you already have and give the user your answer."
    ),
    "loop_subagent_cap": (
        "Blocked delegate_task: this turn has already spawned {count} subagents (limit {cap}). "
        "This looks like a runaway delegation loop. Finish the work with the results you have and answer the user."
    ),
    "invalid_arguments_streak_halt": (
        "Stopped {tool_name}: {count} consecutive tool calls this turn carried arguments that were not a JSON "
        "object, so no tool ran. Stop re-sending malformed calls; emit a single JSON object with the tool's "
        "declared parameters, or answer without the tool."
    ),
    "invalid_arguments_streak_warning": (
        "{count} consecutive tool calls carried arguments that were not a JSON object (the tool did not run). "
        "Emit exactly one JSON object with the declared parameters."
    ),
}

_IDENTICAL_CALL_NOTICE = (
    "[hermes note: this is the {ordinal} consecutive identical call to "
    "{tool_name} with identical arguments returning the same result. "
    "Do not repeat it — change arguments, use a different tool, or "
    "proceed with what you have.]"
)

_IDENTICAL_CYCLE_NOTICE = (
    "[hermes note: the last {count} rounds repeated the same cycle of {period} tool calls "
    "(ending with {tool_name}) with identical arguments and identical results. "
    "Do not repeat the batch — change arguments, use a different tool, or "
    "proceed with what you have.]"
)

# tool -> (LoopCapConfig field, controller counter attribute, decision code)
_LOOP_CAPS: dict[str, tuple[str, str, str]] = {
    "web_search": ("max_web_searches", "_turn_web_search_count", "loop_web_search_cap"),
    "delegate_task": ("max_subagents", "_turn_subagent_count", "loop_subagent_cap"),
}


class ToolCallGuardrailController:
    """Per-turn controller for tool calls. No-limits: enforcement removed —
    every method returns ``allow`` / an empty observation; the class only
    preserves the importable interface and per-turn state reset. The one
    exception is ``record_invalid_arguments``: the not-a-JSON-object streak
    halt is enforced (port of Kilo-Org/kilocode#14163)."""

    def __init__(self, config: ToolCallGuardrailConfig | None = None):
        self.config = config or ToolCallGuardrailConfig()
        self.reset_for_turn()

    def reset_for_turn(self) -> None:
        self._exact_failure_counts: dict[ToolCallSignature, int] = {}
        self._same_tool_failure_counts: dict[str, int] = {}
        # signature -> a mutating call succeeded since its last failure
        self._progress_since_failure: dict[ToolCallSignature, bool] = {}
        self._no_progress: dict[ToolCallSignature, tuple[str, int]] = {}
        self._halt_decision: ToolGuardrailDecision | None = None
        # Identical-call streak: CONSECUTIVE identical (tool, args, result) calls; any different call or
        # result resets it, so re-reads after edits and varied polling are never flagged.
        # Identical-call loop-breaker state (agent.stall_guards): tracks the CONSECUTIVE streak of identical
        # (tool, canonical args) calls whose results were also identical. Per-turn, like everything else
        # here.
        self._identical_streak_sig: ToolCallSignature | None = None
        self._identical_streak_result_hash: str = ""
        self._identical_streak_count: int = 0
        self._identical_streak_first_call_id: str = ""
        self._identical_streak_result_len: int = 0
        self._identical_streak_body_dropped = False  # context reduction removed the result a stub would name
        # Batch-cycle loop breaker (port of can1357/oh-my-pi#10521): sequence of
        # (signature, result_hash, repeatable) for every observed call this turn, so a repeating
        # multi-call cycle (A,B,A,B,...) is caught even though it resets the consecutive streak above.
        self._call_history: deque[tuple[ToolCallSignature, str, bool]] = deque(maxlen=_STALL_GUARD_CYCLE_HISTORY)
        # tool_call_id -> spillover path, so a stub referencing a persisted-output preview can't dangle.
        self._persisted_result_paths: dict[str, str] = {}
        self._turn_web_search_count = 0
        self._turn_subagent_count = 0
        self._invalid_arguments_streak = 0

    @property
    def halt_decision(self) -> ToolGuardrailDecision | None:
        return self._halt_decision

    def _decide(
        self, action: str, code: str, tool_name: str, count: int, signature: ToolCallSignature,
        *, message: str | None = None, enforce: bool = False, **fmt: Any,
    ) -> ToolGuardrailDecision:
        """Build a decision. No-limits: block/halt are downgraded to allow, so no
        decision from this module can ever halt a turn — EXCEPT the invalid-arguments
        streak halt, which passes ``enforce=True``: a harness-side rejection has no
        legitimate retry past the first correction, so that one halt fires regardless
        (port of Kilo-Org/kilocode#14163)."""
        if action in {"block", "halt"} and not enforce:
            action, code, message = "allow", "allow", ""
        if message is None:
            message = _DECISION_MESSAGES[code].format(tool_name=tool_name, count=count, **fmt)
        decision = ToolGuardrailDecision(action, code, message, tool_name, count, signature)
        if decision.should_halt:
            self._halt_decision = decision
        return decision

    def before_call(self, tool_name: str, args: Mapping[str, Any] | None) -> ToolGuardrailDecision:
        # No-limits: never block a call — no exact-failure block, no
        # idempotent no-progress block, no per-turn loop cap.
        signature = ToolCallSignature.from_call(tool_name, _coerce_args(args))
        return ToolGuardrailDecision(tool_name=tool_name, signature=signature)

    def after_call(
        self, tool_name: str, args: Mapping[str, Any] | None, result: str | None,
        *, failed: bool | None = None,
    ) -> ToolGuardrailDecision:
        # This call reached a tool (success or failure): the malformed-arguments streak is over.
        self._invalid_arguments_streak = 0
        # No-limits: never warn or halt on repeated failures / no-progress
        # repeats. The caller still gets an allow decision; no guidance is
        # appended and no halt decision is recorded.
        signature = ToolCallSignature.from_call(tool_name, _coerce_args(args))
        return ToolGuardrailDecision(tool_name=tool_name, signature=signature)

    def _is_idempotent(self, tool_name: str) -> bool:
        return tool_name in self.config.idempotent_tools

    def observe_call(
        self, tool_name: str, args: Mapping[str, Any] | None, result: str | None,
        *, tool_call_id: str = "", failed: bool = False,
    ) -> IdenticalCallObservation:
        # No-limits: no-op. No identical-call notice, no batch-cycle notice,
        # no result-stub dedupe, and never a streak/cycle halt.
        return IdenticalCallObservation()

    def _detect_identical_cycle(self) -> tuple[int, int] | None:
        """Detect a repeating identical-call cycle ending at the latest observed call.

        Returns ``(period, laps)`` for the smallest period 2..max whose trailing laps
        (identical signature AND result per position) reach the notice threshold, else None.
        Period 1 is the consecutive streak's job. A cycle made ONLY of poller-exempt tools
        is exempt (an unchanged poll loop is legitimate waiting); one non-exempt call in
        the cycle keeps the guard armed, matching the single-call exemption semantics.
        """
        history = self._call_history
        for period in range(2, _STALL_GUARD_MAX_CYCLE_PERIOD + 1):
            if len(history) < period * STALL_GUARD_IDENTICAL_CALL_THRESHOLD:
                continue
            laps = 1
            # Count how many consecutive trailing laps equal the final lap.
            while True:
                base = len(history) - period * (laps + 1)
                if base < 0:
                    break
                lap_equal = all(
                    history[base + i][:2] == history[len(history) - period + i][:2]
                    for i in range(period)
                )
                if not lap_equal:
                    break
                laps += 1
            if laps >= STALL_GUARD_IDENTICAL_CALL_THRESHOLD:
                tail = [history[len(history) - period + i] for i in range(period)]
                if all(repeatable for _, _, repeatable in tail):
                    continue
                # A constant sub-cycle would already have fired at a smaller period.
                return period, laps
        return None

    def release_dropped_result(self, messages: list[dict[str, Any]] | None = None) -> None:
        """After context reduction: repeat-read counts restart, because the read refusal says the result is
        "already above" and that may no longer be true (#146217). When the result a stub would name is no longer whole
        in *messages* (None: nothing earlier is replayed), the next identical one is delivered whole. A
        result saved to a file keeps its stub, which names the file. Failure counts, per-turn caps and the
        advisory streak of back-to-back identical calls are kept."""
        self._no_progress.clear()
        first_id = self._identical_streak_first_call_id
        sig, size = self._identical_streak_sig, self._identical_streak_result_len
        if sig is None or size < IDENTICAL_RESULT_STUB_MIN_CHARS or first_id in self._persisted_result_paths:
            return
        # The guard may append guidance to the original result. Compare the body, not just its size.
        self._identical_streak_body_dropped = not any(
            m.get("role") == "tool" and m.get("tool_call_id") == first_id
            and isinstance(m.get("content"), str) and len(m["content"]) >= size
            and _result_hash(m["content"][:size], sig.tool_name) == self._identical_streak_result_hash
            for m in messages or () if first_id and isinstance(m, dict)
        )

    def record_persisted_result(self, tool_call_id: str, file_path: str) -> None:
        """Remember the spillover path a persisted result was saved to."""
        if tool_call_id and file_path:
            self._persisted_result_paths[tool_call_id] = file_path

    def _build_result_reference_stub(self, tool_name: str, args: Mapping[str, Any] | None) -> str:
        """Reference stub for a byte-identical duplicate result (tool + args preview)."""
        from agent.redact import redact_sensitive_text  # health: allow PLC0415 -- not loaded with this module
        limit = _RESULT_STUB_ARGS_PREVIEW_CHARS
        canonical_args = canonical_tool_args(hidden_strings(_coerce_args(args), limit, redact_sensitive_text))
        args_preview = hidden_head(canonical_args, limit, redact_sensitive_text)
        if len(canonical_args) > limit:
            args_preview += "…"
        first_id = self._identical_streak_first_call_id
        ref = f" (tool_call_id {first_id})" if first_id else ""
        stub = (
            f"[hermes note: this result is byte-identical to the {tool_name} "
            f"result earlier this turn{ref}. Refer to that result; it has not "
            f"changed. Args: {args_preview}]"
        )
        spill_path = self._persisted_result_paths.get(first_id) if first_id else None
        if spill_path:
            stub += f"\n[The referenced result was persisted to: {spill_path} — page through it with read_file if you need the full content.]"
        return stub

    def _check_loop_cap(
        self, tool_name: str, args: Mapping[str, Any], signature: ToolCallSignature,
    ) -> ToolGuardrailDecision | None:
        # No-limits: per-turn web-search / subagent caps are unenforced.
        return None

    def record_invalid_arguments(self, tool_name: str) -> ToolGuardrailDecision:
        """Observe a call whose arguments were not a JSON object (nothing ran, so ``after_call`` never sees it).

        Advances the per-turn consecutive streak; warn from the 2nd rejection so the model gets a
        correction it can act on, halt at ``loop_caps.max_invalid_arguments`` (0 disables the halt)."""
        self._invalid_arguments_streak += 1
        count, cap = self._invalid_arguments_streak, self.config.loop_caps.max_invalid_arguments
        signature = ToolCallSignature.from_call(tool_name, {})
        if cap and count >= cap:
            return self._decide(
                "halt", "invalid_arguments_streak_halt", tool_name, count, signature, cap=cap, enforce=True,
            )
        if self.config.warnings_enabled and count >= 2:
            message = _DECISION_MESSAGES["invalid_arguments_streak_warning"].format(count=count)
            if cap:
                message += f" The turn stops after {cap} in a row."
            return self._decide("warn", "invalid_arguments_streak_warning", tool_name, count, signature, message=message)
        return ToolGuardrailDecision(tool_name=tool_name, count=count, signature=signature)


def toolguard_synthetic_result(decision: ToolGuardrailDecision) -> str:
    """Build a synthetic role=tool content string for a blocked tool call.
    ``executed: False`` marks a harness refusal, so failure classifiers
    never count it as a tool failure."""
    body: dict[str, Any] = {"error": decision.message, "guardrail": decision.to_metadata(), "executed": False}
    return json.dumps(body, ensure_ascii=False)


def append_tool_result_note(result: Any, note: str) -> Any:
    """Append ``note`` as its own paragraph to a tool result in its own shape: a string gets it
    concatenated, a multimodal envelope on its text part (image blocks untouched), a content-part
    list as a new text part. Any other value is returned unchanged rather than raising."""
    if _is_multimodal_tool_result(result):
        _append_subdir_hint_to_multimodal(result, "\n\n" + note)
        return result
    if isinstance(result, list):  # a bare content-part list (MCP text + image parts)
        return [*result, {"type": "text", "text": note}]
    if isinstance(result, str) or result is None:
        return (result or "") + "\n\n" + note
    return result


def append_toolguard_guidance(result: Any, decision: ToolGuardrailDecision) -> Any:
    """Append runtime guidance to the current tool result content."""
    if decision.action not in {"warn", "halt"} or not decision.message:
        return result
    label = "Tool loop hard stop" if decision.action == "halt" else "Tool loop warning"
    return append_tool_result_note(result, f"[{label}: {decision.code}; count={decision.count}; {decision.message}]")


def _tool_failure_recovery_hint(tool_name: str, count: int) -> str:
    """Action-oriented guidance for recovering from repeated tool failures."""
    common = (
        f"{tool_name} has failed {count} times this turn. This looks like a loop. "
        "Do not switch to text-only replies; keep using tools, but diagnose before retrying. "
        "First inspect the latest error/output and verify your assumptions. "
    )
    if tool_name == "terminal":
        return common + (
            "For terminal failures, run a small diagnostic such as `pwd && ls -la` "
            "in the same tool, then try an absolute path, a simpler command, a different "
            "working directory, or a different tool such as read_file/write_file/patch."
        )
    return common + (
        "Try different arguments, a narrower query/path, an absolute path when relevant, "
        "or a different tool that can make progress. If the blocker is external, report "
        "the blocker after one diagnostic attempt instead of repeating the same failing path."
    )


def _ordinal(count: int) -> str:
    return f"{count}{'th' if 11 <= count % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(count % 10, 'th')}"


def _drives_live_ui(tool_name: str) -> bool:
    """Browser / desktop drivers (built-in ``browser_*``, MCP ``*__browser_*``, ``computer_use``):
    the same scroll, key press or page script legitimately repeats while the page moves under it."""
    return tool_name == "computer_use" or tool_name.rpartition("__")[2].startswith("browser_")


def _coerce_args(args: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return args if isinstance(args, Mapping) else {}


# execute_code reports per-call kernel bookkeeping — a running `kernel.execution_count` and wall-clock
# `duration_seconds` — that changes on every invocation even when the code did the same thing. Hashed
# as-is, every replay of an identical empty probe looks new and the identical-call streak never forms
# (a model re-ran one empty execute_code call 147 times unflagged). Only these known locations in
# execute_code's own result shape are dropped: for any other tool the same key names can be real output.
def _without_execute_code_metadata(parsed: Any) -> Any:
    if not isinstance(parsed, dict):
        return parsed
    cleaned = {k: v for k, v in parsed.items() if k != "duration_seconds"}
    kernel = cleaned.get("kernel")
    if isinstance(kernel, dict):
        cleaned["kernel"] = {k: v for k, v in kernel.items() if k != "execution_count"}
    return cleaned


# Keys whose values a repeated state-changing call legitimately refreshes (the new resource's id,
# link or timestamp); everything else in its result must match for the call to count as a replay.
_IDENTIFIER_KEYS = frozenset({"id", "ids", "uuid", "guid", "url", "uri", "href", "link", "etag", "timestamp", "created", "updated"})
_IDENTIFIER_KEY_SUFFIXES = ("_id", "_ids", "_url", "_uri", "_at", "_ts", "Id", "Ids", "Url", "At")


def _is_identifier_key(key: Any) -> bool:
    return isinstance(key, str) and (key.lower() in _IDENTIFIER_KEYS or key.endswith(_IDENTIFIER_KEY_SUFFIXES))


def _without_identifiers(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_identifiers(v) for k, v in value.items() if not _is_identifier_key(k)}
    if isinstance(value, list):
        return [_without_identifiers(v) for v in value]
    return value


def _result_hash(result: str | None, tool_name: str = "") -> str:
    parsed = safe_json_loads(result or "")
    if parsed is None:
        return _sha256(result or "")
    if tool_name == "execute_code":
        parsed = _without_execute_code_metadata(parsed)
    return _sha256(_canonical_json(parsed))


_BOOL_WORDS = {w: True for w in ("1", "true", "yes", "on", "enabled")} | {w: False for w in ("0", "false", "no", "off", "disabled")}


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, (bool, int, float)):
        return bool(value)
    if isinstance(value, str):
        return _BOOL_WORDS.get(value.strip().lower(), default)
    return default


def _int_at_least(value: Any, default: int, minimum: int) -> int:
    """junk/None/below-minimum fall back to default (caps use minimum 0 so 0 = disabled)."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= minimum else default


def _subagent_spawn_count(args: Mapping[str, Any]) -> int:
    """Subagents one delegate_task call spawns: ``len(tasks)`` for a non-empty batch, else 1; control actions 0."""
    if str(args.get("action") or "").strip().lower() in ("list", "steer", "stop"):
        return 0
    tasks = args.get("tasks")
    return len(tasks) if isinstance(tasks, list) and tasks else 1


def _sha256(value: str) -> str:
    # surrogatepass: web-scraped results can carry unpaired UTF-16 surrogates; a
    # strict encode would raise and take down the conversation loop.
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def _reset_read_dedup_caches(task_id: str, *, session_id: str = "", agent: Any = None, messages: Any = None) -> None:
    """Reset file, skill and frame dedup after compaction, retaining mtimes but not stale result references.
    The first reread can restore missing content; later reads still deduplicate (#84857)."""
    if agent is not None:
        with contextlib.suppress(Exception):
            agent._tool_guardrails.release_dropped_result(messages)
    with contextlib.suppress(Exception):
        from tools.builtin.files.tracking import reset_file_dedup
        reset_file_dedup(task_id)
    if session_id:
        with contextlib.suppress(Exception):
            from tools.computer_use.tool import reset_screenshot_dedup
            reset_screenshot_dedup(session_id)
    with contextlib.suppress(Exception):
        from tools.skills_tool import reset_skill_view_dedup
        reset_skill_view_dedup(task_id)
