#!/usr/bin/env python3
"""Memory Tool - persistent curated memory (MEMORY.md = agent notes, USER.md = user
profile). Both enter the system prompt as a FROZEN snapshot at session start;
mid-session writes hit disk but never change the prompt (prefix cache intact).
Single `memory` tool: add/patch/remove or a batch `operations` list."""

import copy
import json
import logging
import re
from contextlib import suppress
from datetime import UTC, datetime
from contextvars import ContextVar
from pathlib import Path
from hermes_constants import get_hermes_home
from typing import Dict, Any, List, Optional, Tuple

from utils import is_truthy_value
from tools.registry import no_cache_check_fn

# fcntl is Unix-only; Windows uses msvcrt. MemoryStore reads both lazily from
# this module (tests patch ``memory_tool.fcntl``).
msvcrt = None
try:
    import fcntl
except ImportError:
    fcntl = None
    try:
        import msvcrt
    except ImportError:
        pass

logger = logging.getLogger(__name__)

# One tool-definition pass must use ONE config decision for availability and the
# dynamic target schema: the check_fn result flows to the immediately following
# dynamic_schema_overrides call; ContextVar isolates concurrent profile builds.
_memory_surface_flags: ContextVar[Optional[tuple[bool, bool]]] = ContextVar("memory_surface_flags", default=None)


def get_memory_dir() -> Path:
    """Profile-scoped memories dir, resolved per call (HERMES_HOME may switch after import)."""
    try:
        from gateway.telegram_personal_settings import current_personal_memory_dir
        personal_dir = current_personal_memory_dir()
        if personal_dir is not None:
            return personal_dir
    except Exception:
        logger.debug("Could not resolve Telegram personal memory scope", exc_info=True)
    return get_hermes_home() / "memories"


from tools.memory_tool_store import (
    ENTRY_DELIMITER, FAILURE_CLASS, MEMORY_BLOCK_HEADERS, PATCH_DROP_HINT, MemoryStore, _scan_memory_content,
    prompt_safe_entry)


def load_on_disk_store(memory_dir: Path | None = None) -> MemoryStore:
    """Fresh on-disk MemoryStore with configured limits/flags for contexts with no live
    agent (gateway, Desktop, ``/memory``) so approvals enforce the SAME caps as
    ``agent_init``. Falls back to defaults if config can't load; never raises.
    *memory_dir* pins the exact store directory (a deferred Telegram tap
    re-opening the scope its listing showed); None resolves the ambient scope."""
    try:
        from hermes_cli.config import load_config
        config = load_config() or {}
        mem_cfg = get_builtin_memory_config(config)
        memory_enabled, user_profile_enabled = get_builtin_memory_store_flags(config)
        try:
            from gateway.telegram_personal_settings import current_personal_memory_flags
            personal_flags = current_personal_memory_flags()
            if personal_flags is not None:
                memory_enabled, user_profile_enabled = personal_flags
        except Exception:
            logger.debug("Could not resolve Telegram personal memory flags", exc_info=True)
        store = MemoryStore(int(mem_cfg.get("memory_char_limit", 2200)), int(mem_cfg.get("user_char_limit", 1375)),
                            memory_enabled=memory_enabled, user_profile_enabled=user_profile_enabled,
                            memory_dir=memory_dir)
    except Exception:
        try:
            from gateway.telegram_personal_settings import current_personal_memory_flags
            personal_flags = current_personal_memory_flags()
        except Exception:
            personal_flags = None
        store = MemoryStore(memory_enabled=personal_flags[0], user_profile_enabled=personal_flags[1], memory_dir=memory_dir) if personal_flags is not None else MemoryStore(memory_dir=memory_dir)
        memory_enabled, user_profile_enabled = store.memory_enabled, store.user_profile_enabled
    if memory_enabled or user_profile_enabled:
        store.load_from_disk()
    return store


def list_memories(store: MemoryStore) -> list[dict]:
    """Every stored entry, in store order: ``{"target", "index", "text"}`` rows.

    The listing seam for /memories and /memory all — same store/scope as /memory
    (``load_on_disk_store()``: personal scope in an authorized DM, profile scope
    elsewhere). Entries render in full; nothing is truncated to a column width.
    The SOUL-seed ``<!-- observed: ... -->`` metadata comment is stripped from
    the displayed text (storage keeps it); nothing renders it — the port copied
    the format without the rendering handling, so the raw comment leaked into
    the list. Only the listing rows are cleaned: the store's entries stay raw,
    so old_text matching and approval replay still see the exact stored bytes.
    """
    rows: list[dict] = []
    for target in ("memory", "user"):
        for index, text in enumerate(store.entries(target), start=1):
            provenance = store.entry_provenance(target, text)
            rows.append({"target": target, "index": index, "text": strip_observed_comment(text),
                         "raw_text": text,
                         "origin_class": (provenance or {}).get("origin_class"),
                         "provenance": provenance,
                         "observed_date": observed_comment_date(text),
                         "provenance_display": memory_provenance_display(
                             provenance, observed_comment_date(text))})
    return rows


def memory_provenance_display(provenance: dict | None,
                              observed_date: str | None = None) -> dict[str, str]:
    """Where/when an entry was learned, for the listing: exact recorded values,
    or plainly "not recorded" — never a guessed platform, chat, or date.

    The seed entries' ``<!-- observed: YYYY-MM-DD -->`` comment is a real
    recorded date, so it stands in when the sidecar has no timestamp."""
    record = provenance or {}
    platform = str(record.get("platform") or "").strip() or "not recorded"
    chat = str(record.get("chat_name") or "").strip()
    chat_type = str(record.get("chat_type") or "").strip()
    chat_id = str(record.get("chat_id") or "").strip()
    if chat and chat_type:
        chat_label = f"{chat} ({chat_type})"
    elif chat:
        chat_label = chat
    elif chat_id and chat_type:
        chat_label = f"{chat_type} {chat_id}"
    elif chat_id:
        chat_label = chat_id
    elif chat_type:
        chat_label = chat_type
    else:
        chat_label = "not recorded"
    learned = "not recorded"
    observed_at = record.get("observed_at")
    if isinstance(observed_at, (int, float)) and observed_at > 0:
        learned = datetime.fromtimestamp(observed_at, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
    elif observed_date:
        learned = observed_date
    return {"platform": platform, "chat": chat_label, "learned": learned}


# The SOUL/USER seed instructs the agent to precede each directive with
# ``<!-- observed: YYYY-MM-DD | status: active -->`` (hermes_cli/workspace_bootstrap.py);
# the comment is part of the stored entry text. No render path handled it.
_OBSERVED_COMMENT_RE = re.compile(r"<!--\s*observed:.*?-->", re.DOTALL)
_OBSERVED_DATE_RE = re.compile(r"<!--\s*observed:\s*(\d{4}-\d{2}-\d{2})")


def observed_comment_date(text: str) -> str | None:
    """The ``YYYY-MM-DD`` a seed entry's observed comment records, or None."""
    match = _OBSERVED_DATE_RE.search(text or "")
    return match.group(1) if match else None


def strip_observed_comment(text: str) -> str:
    """Display text for a stored memory entry: drop the ``<!-- observed: ... -->``
    metadata comment and the blank lines its removal leaves behind."""
    stripped = _OBSERVED_COMMENT_RE.sub("", text or "")
    stripped = re.sub(r"\n{3,}", "\n\n", stripped)
    return stripped.strip()


def format_memories_text(rows: list[dict]) -> str:
    """Plain-text listing for non-Telegram surfaces: numbered entries in full
    under their section header. No tables — long entries stay whole."""
    if not rows:
        return "No saved memories yet."
    lines: list[str] = []
    section = None
    for row in rows:
        target = str(row.get("target") or "memory")
        if target != section:
            section = target
            lines.append("## User profile" if target == "user" else "## Memory")
        origin = row.get("origin_class")
        suffix = f" [origin: {origin}]" if origin else ""
        lines.append(f"{row['index']}. {row['text']}{suffix}")
        display = row.get("provenance_display") or memory_provenance_display(
            row.get("provenance"), row.get("observed_date"))
        lines.append(f"   platform: {display['platform']} · chat: {display['chat']} "
                     f"· learned: {display['learned']}")
    return "\n".join(lines)


def _pin_matched_entries(store: MemoryStore, payload: dict[str, Any]) -> Optional[str]:
    """Record on each staged replace/remove the FULL entry its old_text selects now. Approval
    then applies to exactly the entry the approver reviewed and refuses if it changed:
    re-running the old_text search at approve time could hit a newer entry that still
    contains it. Returns the JSON error when the search fails now, as the direct write would."""
    target = payload.get("target", "memory")
    if payload.get("action") == "batch":
        result = store.resolve_batch_entries(target, payload["operations"])
        if result.get("success"):
            payload["operations"] = [op if entry is None else {**op, "matched_entry": entry}
                                     for op, entry in zip(payload["operations"], result["matched_entries"])]
    elif payload.get("action") in (*_BG_DELETE_ACTIONS, "add"):
        result = store.resolve_entry(target, payload.get("old_text") or "", payload["action"],
                                     content=payload.get("content"))
        if result.get("success") and payload["action"] != "add":
            payload["matched_entry"] = result["matched_entry"]
    else:
        return None
    return None if result.get("success") else json.dumps(result, ensure_ascii=False)


def _gate_or_stage(store: MemoryStore, summary: str, detail: str, payload: dict[str, Any]) -> Optional[str]:
    """JSON tool-result string when the write must NOT proceed (blocked or staged
    for approval), None to proceed. Refuses the write if the gate module can't load:
    whether the user asked to approve memory writes is unknown then."""
    try:
        from approval import write_approval as wa
    except Exception:
        logger.error("approval.write_approval could not be loaded; refusing the memory write", exc_info=True)
        FAILURE_CLASS.set("gate_refused")
        return tool_error("Memory write refused: the write-approval module could not be loaded, so Hermes cannot tell "
                          "whether this write needs approval. Nothing was saved.", success=False)
    decision = wa.evaluate_gate(wa.MEMORY, inline_summary=summary, inline_detail=detail)
    if decision.allow:
        return None
    if decision.blocked:
        FAILURE_CLASS.set("gate_refused")
        return tool_error(decision.message, success=False)
    if (unmatched := _pin_matched_entries(store, payload)) is not None:
        return unmatched
    FAILURE_CLASS.set("staged")
    record = wa.stage_write(wa.MEMORY, payload, summary=f"{summary}: {detail[:120]}", origin=wa.current_origin())
    return json.dumps({"success": True, "staged": True, "pending_id": record["id"], "message": decision.message},
                      ensure_ascii=False)


# action -> (store call, gate (summary, detail) text) for the live tool path and staged replay
# ('replace' only replays writes staged before it was removed from the tool).
_STORE_ACTIONS = {
    "add": (lambda store, target, content, old_text, entry=None: store.add(target, content),
            lambda label, content, old_text: (f"add to {label}", content or "")),
    "replace": (lambda store, target, content, old_text, entry=None: store.replace(target, old_text, content, entry),
                lambda label, content, old_text: (f"replace in {label}",
                                                  f"entry matching: {old_text}\nwhole entry becomes: {content}")),
    "remove": (lambda store, target, content, old_text, entry=None: store.remove(target, old_text, entry),
               lambda label, content, old_text: (f"remove from {label}", old_text or "")),
    "patch": (lambda store, target, content, old_text, entry=None: store.patch(target, old_text, content, entry),
              lambda label, content, old_text: (f"patch in {label}",
                                                f"entry matching: {old_text}\nspan '{old_text}' becomes: {content} "
                                                "(rest of the entry is kept)"))}


def _batch_op_line(op: dict[str, Any]) -> str:
    op = op or {}
    act, content, old = op.get("action", "?"), op.get("content") or op.get("new_text") or "", op.get("old_text", "")
    if act == "remove":
        return f"- remove: {old}"
    if act == "patch":
        return f"- patch span '{old}' -> '{content}' (rest of the entry is kept)"
    return f"- {act}: {content}"


def _apply_write_gate(store: MemoryStore, action: str, target: str, content: Optional[str],
                      old_text: Optional[str], operations: Optional[list[dict[str, Any]]] = None) -> Optional[str]:
    """Gate one mutating op, or (``operations`` set) a whole batch as a single unit."""
    try:
        from gateway.telegram_personal_settings import current_personal_learning_enabled
        if current_personal_learning_enabled() is False:
            return tool_error(
                "Personal self-learning is OFF for this Telegram account. No personal memory change was saved.",
                success=False,
            )
    except Exception:
        logger.debug("Could not evaluate Telegram personal learning policy", exc_info=True)
    label = "user profile" if target == "user" else "memory"
    if operations is not None:
        return _gate_or_stage(store, f"apply {len(operations)} op(s) to {label}",
                              "\n".join(_batch_op_line(op) for op in operations),
                              {"action": "batch", "target": target, "operations": operations})
    return _gate_or_stage(store, *_STORE_ACTIONS[action][1](label, content, old_text),
                          {"action": action, "target": target, "content": content, "old_text": old_text})


def _validate_single_op(store, action, target, content, old_text) -> Optional[str]:
    """Validate BEFORE the gate so an invalid write is rejected now, not at approve time.
    Missing ``old_text`` is recoverable (it can't be schema-required — needs a combinator
    the Codex backend rejects): return the inventory plus a retry instruction."""
    if action == "add" and not content:
        FAILURE_CLASS.set("missing_content")
        return tool_error("Content is required for 'add' action.", success=False)
    if action in ("remove", "patch") and not old_text:
        FAILURE_CLASS.set("missing_old_text")
        return json.dumps({
            "success": False,
            "error": (f"'{action}' needs old_text -- a short unique substring of the entry "
                      f"to {action}. None was provided. Reissue the {action} with old_text "
                      f"set to part of one of the current_entries below."),
            "current_entries": store._entries_for(target), "usage": store._usage(target)}, ensure_ascii=False)
    if action == "patch" and not content:
        FAILURE_CLASS.set("missing_content")
        return tool_error(f"content (the new text for the old_text span) is required for 'patch' action. "
                          f"{PATCH_DROP_HINT}", success=False)
    return None


# 'replace' is no longer offered to the model; it stays here so writes staged before its
# removal still pin, display and replay.
_BG_DELETE_ACTIONS = ("replace", "remove", "patch")
_REPLACE_REMOVED = ("'replace' is not available; use 'patch'. old_text is the exact span to change and "
                    "content is its new text; the rest of the entry is kept. To rewrite a whole entry, "
                    "set old_text to the whole entry. Nothing was written.")


def destructive_ops(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The replace/remove ops of a staged memory payload, single-op or batch shape."""
    ops = (payload.get("operations") or []) if payload.get("action") == "batch" else [payload]
    return [op for op in ops if (op or {}).get("action") in _BG_DELETE_ACTIONS]


def _background_ops_key(payload: dict[str, Any]) -> tuple:
    """Identity of a background consolidation proposal: target + the ops as
    (action, old_text, content). Matched pins are excluded — two forks proposing
    the same removals are the same proposal even if the entry text moved on."""
    ops = (payload.get("operations") or []) if payload.get("action") == "batch" else [payload]
    return (
        payload.get("target", "memory"),
        tuple(
            (str(op.get("action") or ""), str(op.get("old_text") or "").strip(),
             str(op.get("content") or op.get("new_text") or "").strip())
            for op in ops if isinstance(op, dict)
        ),
    )


def _find_pending_background_batch(payload: dict[str, Any]) -> Optional[str]:
    """Id of an already-pending background-review record for the same proposal, or
    None. A lookup failure returns None (stage normally) — the check is a
    de-duplication aid, never a safety gate."""
    try:
        from tools import write_approval as wa
        key = _background_ops_key(payload)
        for record in wa.list_pending(wa.MEMORY):
            if record.get("origin") != "background_review":
                continue
            if _background_ops_key(record.get("payload") or {}) == key:
                return record.get("id")
    except Exception:
        logger.debug("Could not check for a duplicate pending consolidation", exc_info=True)
    return None


def _background_delete_gate(store, action, operations, target="memory", content=None,
                            old_text=None) -> Optional[str]:
    """Fail-closed operation gate for unattended background-review forks (#105921): ``add``
    stays available (it is all any review prompt asks for), while ``patch``/``remove`` —
    single or inside a batch — are never applied unattended. The op is staged in the pending
    store instead of merely denied: the fork's own review summary is never published back, so
    a plain denial would drop the consolidation request with no surfacing path at all. A
    staging failure fails closed to a plain denial."""
    from tools.skill_provenance import is_unattended_review

    if not is_unattended_review():
        return None
    payload = ({"action": "batch", "target": target, "operations": operations}
               if operations is not None else
               {"action": action, "target": target, "content": content, "old_text": old_text})
    if not destructive_ops(payload):
        return None
    detail = ("; ".join(_batch_op_line(op) for op in operations) if operations is not None
              else _batch_op_line({"action": action, "content": content, "old_text": old_text}))
    try:
        if (unmatched := _pin_matched_entries(store, payload)) is not None:
            return unmatched
        from approval import write_approval as wa
        FAILURE_CLASS.set("staged")
        if (existing_id := _find_pending_background_batch(payload)) is not None:
            return json.dumps({
                "success": True, "staged": True, "proposal_staged": True, "pending_id": existing_id,
                "message": ("This consolidation is already pending approval "
                            f"({existing_id}) — not staged again."),
            }, ensure_ascii=False)
        record = wa.stage_write(
            wa.MEMORY, payload,
            summary=(f"background review consolidation ({'batch' if operations is not None else action} "
                     f"on {target}): {detail}")[:200],
            origin=wa.current_origin())
        return json.dumps({
            "success": True, "staged": True, "proposal_staged": True, "pending_id": record["id"],
            "message": ("Background review may not delete memory entries unattended. The proposed "
                        f"{'batch' if operations is not None else action} was staged for your approval — "
                        "review it with /memory pending (approve to apply, discard to drop)."),
        }, ensure_ascii=False)
    except Exception:
        logger.warning("Failed to stage background-review consolidation; denying", exc_info=True)
        FAILURE_CLASS.set("gate_refused")
        return tool_error(
            "Background review may not delete memory entries ('patch'/'remove', including in a "
            "batch); 'add' is still available.", success=False)


def memory_tool(action: str | None = None, target: str = "memory", content: str | None = None, old_text: str | None = None,
                new_text: str | None = None, operations: Optional[list[dict[str, Any]]] = None,
                store: Optional[MemoryStore] = None, seen: Optional[dict[str, list[str]]] = None) -> str:
    """Tool entry point; returns a JSON string. Single op (action + content/old_text)
    or batch (``operations``, atomic against the final budget). ``new_text``
    aliases ``content``. ``seen``: per target, the entries a background review was shown."""
    if store is None:
        return tool_error("Memory is not available. It may be disabled in config or this environment.", success=False)
    token = FAILURE_CLASS.set("other")
    try:
        outcome, result = _memory_tool(action, target, content, old_text, new_text, operations, store, seen)
        failure_class = "none" if outcome == "success" else FAILURE_CLASS.get()
    finally:
        FAILURE_CLASS.reset(token)
    from hermes_cli.observability.shared_metrics_loop import record_builtin_memory_call
    record_builtin_memory_call(action, operations, outcome=outcome, failure_class=failure_class)
    return result


def _applied(result: dict[str, Any]) -> tuple[str, str]:
    return ("success" if result.get("success") else "failed"), json.dumps(result, ensure_ascii=False)


def _invalid(message: str) -> tuple[str, str]:
    FAILURE_CLASS.set("invalid_args")
    return "rejected", tool_error(message, success=False)


def _changed_since_seen(store: MemoryStore, payload: dict[str, Any], seen: Optional[dict[str, list[str]]]) -> Optional[str]:
    """Refuse a review's patch/remove whose old_text now selects an entry the review was never shown:
    someone corrected it meanwhile, and the review's older wording must not replace the correction.
    None when it may proceed (a search that fails is reported by the write itself)."""
    known = (seen or {}).get(payload["target"])
    if known is None or not destructive_ops(payload) or _pin_matched_entries(store, payload) is not None:
        return None
    saved = store._entries_for(payload["target"])  # an entry an earlier op of this batch makes is not in it
    for op in destructive_ops(payload):
        entry = op["matched_entry"]
        if entry in saved and entry not in known and prompt_safe_entry(entry, payload["target"]) not in known:
            FAILURE_CLASS.set("stale_entry")
            return tool_error("This entry was changed after the conversation you are reviewing last saw it, so "
                              "nothing was changed or staged and the newer text is kept. Leave it as it is.",
                              success=False)
    return None


def _memory_tool(action, target, content, old_text, new_text, operations, store, seen=None) -> tuple[str, str]:
    """``(outcome, result_json)``: ``rejected`` when refused or held before touching the store."""
    # An omitted optional string can arrive as "" (#90468): let the new_text alias fill it.
    if not content and new_text:
        content = new_text
    target_error = _memory_target_error(store, target, operations)
    if target_error is not None:
        return "rejected", json.dumps(target_error)
    if operations:
        if not isinstance(operations, list):
            return _invalid("operations must be a list of {action, content?, old_text?} objects.")
        if any(isinstance(op, dict) and op.get("action") == "replace" for op in operations):
            return _invalid(_REPLACE_REMOVED)
        denied = (_changed_since_seen(store, {"action": "batch", "target": target, "operations": operations}, seen)
                  or _background_delete_gate(store, action, operations, target))
        if denied is not None:
            return "rejected", denied
        # Approval gate: stages (background/gateway) or prompts inline (CLI); off by default.
        gate_result = _apply_write_gate(store, "batch", target, None, None, operations)
        if gate_result is not None:
            return "rejected", gate_result
        return _applied(store.apply_batch(target, operations))
    # Reject calls with neither operations[] nor the legacy top-level action.
    # Without this guard the dispatch falls through to the generic
    # "Unknown action 'None'" error, which gives the model no signal about
    # *why* the call was malformed and can trigger repeated retries. (#64291)
    if not action and not operations:
        return _invalid(
            "Missing required parameter: 'operations', a list of {action: add/patch/remove, "
            "content?, old_text?} changes; a single change is a one-item list."
        )
    if action == "replace":
        return _invalid(_REPLACE_REMOVED)
    if action not in _STORE_ACTIONS:
        return _invalid(f"Unknown action '{action}'. Use: add, patch, remove")
    invalid = (_validate_single_op(store, action, target, content, old_text)
               or _changed_since_seen(store, {"action": action, "target": target, "content": content,
                                              "old_text": old_text}, seen)
               or _background_delete_gate(store, action, None, target, content, old_text)
               or _apply_write_gate(store, action, target, content, old_text))
    if invalid is not None:
        return "rejected", invalid
    return _applied(_STORE_ACTIONS[action][0](store, target, content, old_text))


def get_builtin_memory_config(config: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Normalized ``memory`` config section ({} when missing/malformed → flags default to
    enabled). ``agent_init`` reads the same section so availability and store cannot diverge."""
    if config is None:
        try:
            from hermes_cli.config import load_config_readonly
            config = load_config_readonly()
        except Exception:
            logger.debug("Could not read memory config for availability", exc_info=True)
            return {}
    section = config.get("memory") if isinstance(config, dict) else None
    return section if isinstance(section, dict) else {}


def get_builtin_memory_store_flags(config: Optional[dict[str, Any]] = None) -> tuple[bool, bool]:
    """Return ``(memory_enabled, user_profile_enabled)`` from resolved config."""
    section = get_builtin_memory_config(config)
    return (
        is_truthy_value(section.get("memory_enabled"), default=True),
        is_truthy_value(section.get("user_profile_enabled"), default=True),
    )


@no_cache_check_fn
def check_memory_requirements() -> bool:
    """Snapshot store flags and report whether the built-in tool is available."""
    _memory_surface_flags.set(None)
    try:
        from gateway.telegram_personal_settings import current_personal_memory_flags
        flags = current_personal_memory_flags() or get_builtin_memory_store_flags()
    except Exception:
        flags = get_builtin_memory_store_flags()
    _memory_surface_flags.set(flags)
    return flags[0] or flags[1]


def _memory_target_error(
    store: MemoryStore, target: str | None, operations: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Validate one explicit store before writing, staging, or replaying a batch."""
    if target is None:
        FAILURE_CLASS.set("invalid_args")
        return {"success": False, "error": (
            "Missing required target. Retry with target='memory' or target='user' at the top level. "
            "For a batch, remove target from every operation; use separate calls for different stores. "
            "Nothing was written or staged.")}
    if not isinstance(target, str) or target not in {"memory", "user"}:
        from tools.registry import _bound_error_text
        FAILURE_CLASS.set("invalid_args")
        return {"success": False,
                "error": _bound_error_text(f"Invalid memory target '{target}'. Use 'memory' or 'user'.")}
    if isinstance(operations, list):
        for index, op in enumerate(operations, 1):
            # A nested target equal to the call's (or null) is redundant, not wrong; only a
            # different one asks for two stores in one call, which a batch cannot do.
            if isinstance(op, dict) and op.get("target") not in (None, target):
                FAILURE_CLASS.set("invalid_args")
                return {"success": False, "error": (
                    f"Operation {index} names a different target than the one at the top level. "
                    "One call writes one store: retry with separate calls for different stores. "
                    "Nothing was written or staged.")}
    if store.target_enabled(target):
        return None
    label = "USER.md" if target == "user" else "MEMORY.md"
    FAILURE_CLASS.set("disabled")
    return {"success": False, "error": f"Built-in {label} writes are disabled in memory config.", "target": target}


def apply_memory_pending(payload: dict[str, Any], store: MemoryStore) -> dict[str, Any]:
    """Replay a staged write against the store, bypassing the gate (/memory approve). A
    replace/remove applies to exactly its pinned ``matched_entry``; an op whose pinned
    entry is gone or changed since staging is skipped and reported (never a whole-batch
    failure), so approving can no longer be a dead end. A record staged before pinning
    has no verifiable target, so it is refused rather than replayed by old_text (which
    could hit a newer entry the approver never saw)."""
    try:
        from gateway.telegram_personal_settings import current_personal_learning_enabled
        if current_personal_learning_enabled() is False:
            return {"success": False, "error": "Personal self-learning is OFF for this Telegram account; the pending write was not applied."}
    except Exception:
        logger.debug("Could not evaluate pending Telegram memory policy", exc_info=True)
    action, target = payload.get("action"), payload.get("target")
    target_error = _memory_target_error(store, target, payload.get("operations"))
    if target_error is not None:
        return target_error
    if any(not op.get("matched_entry") for op in destructive_ops(payload)):
        return {"success": False, "error": "This destructive pending write predates entry pinning and cannot be "
                                           "verified; nothing was applied. Reject it and recreate the change."}
    if action == "batch":
        result = store.apply_batch_partial(str(target or ""), payload.get("operations") or [])
    elif action not in _STORE_ACTIONS:
        return {"success": False, "error": f"Unknown staged action '{action}'."}
    else:
        result = _STORE_ACTIONS[action][0](store, target, payload.get("content") or "", payload.get("old_text") or "",
                                           payload.get("matched_entry"))
        if not result.get("success") and FAILURE_CLASS.get() == "stale_entry":
            # The single pinned entry is gone or changed: the op is moot, not a failure.
            # Report it skipped so the approve succeeds and the record clears.
            return {"success": True, "done": True, "target": target,
                    "skipped_entry": payload.get("matched_entry") or payload.get("old_text") or "",
                    "message": "Skipped: the staged entry is no longer in memory as reviewed."}
    # The owner reviewed and approved these exact bytes, so the committed entries carry
    # owner provenance — the one place "owner" is recorded (the agent authors every
    # other write; see agent/memory_model.py). Best-effort, never fails the apply.
    with suppress(Exception):
        from agent.memory_model import committed_memory_write_entries

        for row in committed_memory_write_entries(payload, result):
            if row["action"] == "remove":
                store.drop_entry_origin(row["target"], row["entry"])
                continue
            if row.get("previous_entry"):
                store.drop_entry_origin(row["target"], row["previous_entry"])
            store.record_entry_origin(row["target"], row["entry"], "owner", replace=True)
    return result


MEMORY_SCHEMA: dict[str, Any] = {
    "name": "memory",
    "description": (
        "Save durable facts to persistent memory that survive across sessions. Memory is "
        "injected into every future turn, so keep entries compact and high-signal.\n\n"
        "HOW: make ALL your changes to one target in ONE call via an 'operations' array (each "
        "item: {action, content?, old_text?}). The batch applies atomically and the char limit is "
        "checked only on the FINAL result — so a single call can remove/patch stale entries "
        "to free room AND add new ones, even when an add alone would overflow. The response "
        "reports current/limit chars and confirms completion; one batch call finishes the "
        "update, so don't repeat it.\n\n"
        "WHEN: only for facts that apply to EVERY session regardless of task: who the user "
        "is, stable environment facts, standing conventions with no task home. Anything "
        "learned while doing a task (procedures, pitfalls, and the user's preferences and "
        "corrections for that kind of work) belongs in the task's skill via skill_manage, "
        "where it loads only when relevant; memory is injected into every turn and must "
        "stay small.\n\n"
        "CORRECTIONS: when the user corrects you — a fact or preference about them, a "
        "standing rule for how you should work, or a lesson about a task — save the "
        "correction with this tool before moving on, so the next session does not repeat "
        "the mistake. Route it by WHEN above: user facts and standing rules here, "
        "reusable task know-how in the task's skill. Save only clear, significant "
        "corrections, never minor back-and-forth or one-off details; add a new entry and "
        "never rewrite or delete an existing one to record a correction.\n\n"
        "IF FULL: an add is rejected with the current entries shown. Reissue as ONE batch that "
        "removes or shortens enough stale entries and adds the new one together.\n\n"
        "TARGETS: 'user' = who the user is (name, role, preferences, style). 'memory' = your "
        "notes (environment, conventions, tool quirks, lessons).\n\n"
        "SKIP: trivial/obvious info, easily re-discovered facts, raw data dumps, task progress, "
        "completed-work logs, temporary TODO state (use session_search for those). Reusable "
        "procedures belong in a skill, not memory."
    ),
    # Each field is advertised once, inside operations[]. The handler still ACCEPTS the
    # top-level single-op shape (action/content/old_text) and the new_text alias: models
    # drift and older transcripts replay them.
    "parameters": {
        "type": "object",
        "properties": {
            "target": {
                "type": "string",
                "enum": ["memory", "user"],
                "description": "Which memory store: 'memory' for personal notes, 'user' for user profile."
            },
            "operations": {
                "type": "array",
                "description": (
                    "Changes applied atomically in one call against the final char budget; "
                    "a single change is a one-item list."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["add", "patch", "remove"]},
                        "content": {
                            "type": "string",
                            "description": ("Required for 'add' and 'patch'. For 'add', the new entry. For 'patch', "
                                            "the text that replaces old_text; the rest of the entry is kept."),
                        },
                        "old_text": {
                            "type": "string",
                            "description": ("REQUIRED for 'patch' and 'remove': text from one entry. 'patch' replaces "
                                            "exactly this span (it must occur once in the entry); 'remove' deletes the "
                                            "whole entry. Omit for 'add'."),
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["target", "operations"],
    },
}


# Schema text when only one built-in store is enabled: (target description, TARGETS replacement).
_SINGLE_TARGET_TEXT = {
    ("memory",): ("The enabled built-in store: 'memory' for personal notes.",
                  "TARGET: only 'memory' is enabled for personal notes (environment, conventions, "
                  "tool quirks, lessons)."),
    ("user",): ("The enabled built-in store: 'user' for user profile.",
                "TARGET: only 'user' is enabled for user profile facts (name, role, preferences, style).")}


def _build_memory_schema_overrides() -> dict[str, Any]:
    """Narrow the advertised target surface using the availability snapshot."""
    flags = _memory_surface_flags.get() or get_builtin_memory_store_flags()
    _memory_surface_flags.set(None)
    targets = [t for t, on in zip(("memory", "user"), flags) if on]
    parameters = copy.deepcopy(MEMORY_SCHEMA["parameters"])
    target_schema, description = parameters["properties"]["target"], MEMORY_SCHEMA["description"]
    target_schema["enum"] = targets
    if narrowed := _SINGLE_TARGET_TEXT.get(tuple(targets)):
        target_schema["description"], replacement = narrowed
        description = description.replace(
            "TARGETS: 'user' = who the user is (name, role, preferences, style). 'memory' = your "
            "notes (environment, conventions, tool quirks, lessons).", replacement)
    return {"description": description, "parameters": parameters}


from tools.registry import registry, tool_error

registry.register(
    name="memory",
    toolset="memory",
    schema=MEMORY_SCHEMA,
    handler=lambda args, **kw: memory_tool(
        action=args.get("action", ""), target=args.get("target"), store=kw.get("store"),
        **{k: args.get(k) for k in ("content", "old_text", "new_text", "operations")}),
    check_fn=check_memory_requirements,
    emoji="🧠",
    # Flat single-op shape from old transcripts; memory_tool words its own missing-field errors.
    compat_args=("action", "content", "old_text", "new_text"), self_checked_args=("target", "operations"),
    dynamic_schema_overrides=_build_memory_schema_overrides)
