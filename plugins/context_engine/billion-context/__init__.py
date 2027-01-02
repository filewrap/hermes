"""billion-context context engine — incremental, reversible folds, inbuilt.

Attribution: this engine implements the billion-context / acp-kernel fold
design by ranxianglei — https://github.com/ranxianglei/billion-context and
https://github.com/ranxianglei/acp-kernel (MIT + attribution term; see
LICENSE in this directory).

How it differs from the built-in ``compressor`` engine:
- Folds are incremental small ranges on a flat growth cadence (default
  50K tokens of growth, window-size independent), not one big middle
  summary at a percentage threshold.
- Folds are hierarchical: tier-1 folds of raw messages, tier-2 distillations
  of tier-1 blocks, tier-3 condensations of tier-2 blocks.
- Folds are reversible: originals are kept in a durable per-home store and
  can be restored exactly (decompress) or searched (search_context).
- The protected head is never rewritten, so the prompt-cache prefix stays
  byte-stable between folds.

Automatic by construction: the engine decides itself (preflight cadence
check + emergency threshold) and calls the configured auxiliary compression
model (``auxiliary.compression`` — switchable in config) to write each fold
summary. The agent never has to choose to compress; the compress /
decompress / search_context / acp_status tools are extras.

Select it with ``context.engine: billion-context``. The built-in native
engine stays the default (``context.engine: compressor``) and is untouched;
switching back is one config value and fold carriers remain readable (and
expandable via decompress) under either engine.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable, Optional

from agent.context_engine import ContextEngine

from .rules import PHILOSOPHY, rules_for_tier
from .store import FoldStore

logger = logging.getLogger(__name__)

CARRIER_MARKER = "[billion-context fold b"
_CARRIER_RE = re.compile(r"\[billion-context fold b(\d+) tier(\d+)")

DEFAULTS: dict[str, Any] = {
    # Flat growth cadence: fold after this many tokens of growth since the
    # last fold (upstream design: 50000 for every window size).
    "growth_tokens": 50000,
    # Smallest range worth folding (upstream minCompressRange).
    "min_fold_tokens": 5000,
    # Tier-2/3 distillation fires when accumulated summary mass of a tier
    # reaches this multiple of growth_tokens (upstream: 1.5).
    "tier_trigger_multiplier": 1.5,
    "tiers_enabled": True,
    "max_tier": 3,
    # Protected head: non-system messages kept verbatim (first user pinned).
    "protect_first_n": 3,
    # Protected recent tail (upstream preserveRecentMessages/Tokens).
    "preserve_recent_messages": 3,
    "preserve_recent_tokens": 5000,
    # Emergency: force folding at this fraction of the window.
    "emergency_threshold_pct": 0.95,
    # Summary length bounds (chars), upstream 50..20000.
    "min_summary_chars": 50,
    "max_summary_chars": 20000,
    # On summary-model failure: deterministic extractive fallback fold
    # (originals kept, reversible) instead of leaving context unbounded.
    "fallback_on_summary_error": True,
}


def estimate_tokens_text(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text") or part.get("content") or ""))
            else:
                parts.append(str(part))
        text = "\n".join(p for p in parts if p)
    else:
        text = "" if content is None else str(content)
    tool_calls = message.get("tool_calls")
    if tool_calls:
        text += "\n" + json.dumps(tool_calls, ensure_ascii=False, default=str)
    return text


def estimate_message_tokens(message: dict[str, Any]) -> int:
    return estimate_tokens_text(message_text(message)) + 4


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_message_tokens(m) for m in messages if isinstance(m, dict))


def carrier_block_id(message: dict[str, Any]) -> Optional[int]:
    match = _CARRIER_RE.search(message_text(message))
    return int(match.group(1)) if match else None


def carrier_tier(message: dict[str, Any]) -> Optional[int]:
    match = _CARRIER_RE.search(message_text(message))
    return int(match.group(2)) if match else None


class BillionContextEngine(ContextEngine):
    """Incremental reversible fold engine (see module docstring)."""

    def __init__(
        self,
        config: Optional[dict[str, Any]] = None,
        summarizer: Optional[Callable[[str, str], str]] = None,
        store: Optional[FoldStore] = None,
        store_path: Optional[Path | str] = None,
    ):
        self._config_override = dict(config) if config else None
        self._cfg: dict[str, Any] = {**DEFAULTS, **(config or {})}
        self._summarizer = summarizer
        self._store = store
        self._store_path = Path(store_path) if store_path else None
        self._session_id = ""
        self._hermes_home: Optional[Path] = None
        self._baseline_tokens: Optional[int] = None
        self._model = ""
        self._provider = ""
        self._base_url = ""
        self._api_key = ""
        self._api_mode = ""
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0
        self.last_total_tokens = 0
        self.context_length = 0
        self.compression_count = 0
        self.protect_first_n = int(self._cfg["protect_first_n"])
        self.protect_last_n = int(self._cfg["preserve_recent_messages"])
        self.threshold_percent = float(self._cfg["emergency_threshold_pct"])
        self.threshold_tokens = 0
        # Routine folds are background maintenance; keep them silent.
        self.emit_automatic_compaction_status = False

    @property
    def name(self) -> str:
        return "billion-context"

    # -- config / store ----------------------------------------------------

    def _config(self) -> dict[str, Any]:
        if self._config_override is None:
            try:
                from hermes_constants import get_hermes_home
                from hermes_yaml import safe_load

                cfg_path = get_hermes_home() / "config.yaml"
                mtime = cfg_path.stat().st_mtime if cfg_path.exists() else None
                if mtime != getattr(self, "_cfg_mtime", object()):
                    self._cfg_mtime = mtime
                    raw = safe_load(cfg_path.read_text(encoding="utf-8")) if mtime else {}
                    section = ((raw or {}).get("context") or {}).get("billion_context") or {}
                    if isinstance(section, dict):
                        self._cfg = {**DEFAULTS, **section}
            except Exception as exc:  # health: allow BLE001 -- config read must never break a turn
                logger.debug("billion-context config read failed, using defaults: %s", exc)
        # Keep host-visible attrs in sync so settings changes take effect live.
        self.protect_first_n = int(self._cfg["protect_first_n"])
        self.protect_last_n = int(self._cfg["preserve_recent_messages"])
        return self._cfg

    def _get_store(self) -> FoldStore:
        if self._store is None:
            if self._store_path is None:
                home = self._hermes_home
                if home is None:
                    from hermes_constants import get_hermes_home

                    home = get_hermes_home()
                self._store_path = Path(home) / "billion-context" / "folds.db"
            self._store = FoldStore(self._store_path)
        return self._store

    # -- lifecycle ----------------------------------------------------------

    def on_session_start(self, session_id: str, **kwargs) -> None:
        self._session_id = session_id or self._session_id
        home = kwargs.get("hermes_home")
        if home:
            self._hermes_home = Path(home)
        # After a committed compaction the host re-fires on_session_start with
        # boundary_reason="compression" (same or rotated id). The cadence
        # baseline set by the fold must survive that, or the next preflight
        # would see the whole history as fresh growth and fold again.
        if kwargs.get("boundary_reason") != "compression":
            self._baseline_tokens = None

    def bind_session_state(self, session_db=None, session_id: str = "", **kwargs) -> None:
        """Host session-storage hook: authoritative session id on (re)bind."""
        if session_id:
            self._session_id = session_id

    def on_session_reset(self) -> None:
        super().on_session_reset()
        self._baseline_tokens = None

    def clone_for_agent(self) -> "BillionContextEngine":
        clone = BillionContextEngine(
            config=self._config_override,
            summarizer=self._summarizer,
            store=self._store,
            store_path=self._store_path,
        )
        clone._session_id = self._session_id
        clone._hermes_home = self._hermes_home
        clone.context_length = self.context_length
        clone.threshold_tokens = self.threshold_tokens
        clone._model, clone._provider = self._model, self._provider
        clone._base_url, clone._api_key, clone._api_mode = self._base_url, self._api_key, self._api_mode
        return clone

    def update_model(self, model: str, context_length: int, base_url: str = "", api_key: str = "",
                     provider: str = "", api_mode: str = "") -> None:
        self._model, self._provider = model, provider
        self._base_url, self._api_key, self._api_mode = base_url, api_key, api_mode
        self.context_length = int(context_length or 0)
        pct = float(self._config()["emergency_threshold_pct"])
        self.threshold_percent = pct
        self.threshold_tokens = int(self.context_length * pct) if self.context_length else 0

    def update_from_response(self, usage: dict[str, Any]) -> None:
        self.last_prompt_tokens = int(usage.get("prompt_tokens") or 0)
        self.last_completion_tokens = int(usage.get("completion_tokens") or 0)
        self.last_total_tokens = int(usage.get("total_tokens") or 0)

    # -- trigger decisions ----------------------------------------------------

    def _growth(self, tokens: int) -> int:
        if self._baseline_tokens is None:
            return tokens
        return tokens - self._baseline_tokens

    def should_compress(self, prompt_tokens: int | None = None) -> bool:
        tokens = prompt_tokens if prompt_tokens is not None else self.last_prompt_tokens
        if tokens <= 0:
            return False
        cfg = self._config()
        if self.context_length and tokens >= self.context_length * float(cfg["emergency_threshold_pct"]):
            return True
        return self._growth(tokens) >= int(cfg["growth_tokens"])

    def should_compress_preflight(self, messages: list[dict[str, Any]]) -> bool:
        """Cadence check below the emergency threshold (automatic folds)."""
        try:
            tokens = estimate_messages_tokens(messages)
            if self._baseline_tokens is None:
                # First sight: growth is measured from the protected head, so a
                # fresh session folds after ~growth_tokens of real growth and a
                # long existing history folds immediately.
                head_end = self._head_end(messages)
                self._baseline_tokens = estimate_messages_tokens(messages[:head_end])
            return self.should_compress(tokens) and self.has_content_to_compress(messages)
        except Exception as exc:  # health: allow BLE001 -- preflight must never break a turn
            logger.debug("billion-context preflight check failed: %s", exc)
            return False

    def has_content_to_compress(self, messages: list[dict[str, Any]]) -> bool:
        start, end = self._foldable_bounds(messages)
        if end <= start:
            return False
        cfg = self._config()
        raw = [m for m in messages[start:end] if carrier_block_id(m) is None]
        foldable = estimate_messages_tokens(raw)
        if foldable >= min(int(cfg["min_fold_tokens"]), int(cfg["growth_tokens"])):
            return True
        # Tier distillation alone is also content to compress.
        carriers = [m for m in messages if carrier_block_id(m) is not None]
        return len(carriers) >= 2 and bool(cfg["tiers_enabled"])

    # -- bounds ----------------------------------------------------------------

    def _head_end(self, messages: list[dict[str, Any]]) -> int:
        cfg = self._config()
        idx = 0
        while idx < len(messages) and messages[idx].get("role") == "system":
            idx += 1
        protect = int(cfg["protect_first_n"])
        return min(len(messages), idx + protect)

    def _tail_start(self, messages: list[dict[str, Any]], head_end: int) -> int:
        cfg = self._config()
        keep_messages = int(cfg["preserve_recent_messages"])
        keep_tokens = int(cfg["preserve_recent_tokens"])
        idx = len(messages)
        kept_tokens = 0
        while idx > head_end:
            if len(messages) - idx >= keep_messages and kept_tokens >= keep_tokens:
                break
            idx -= 1
            kept_tokens += estimate_message_tokens(messages[idx])
        # Never start the tail on a tool result whose call would be folded.
        while idx > head_end and messages[idx].get("role") == "tool":
            idx -= 1
        return idx

    def _foldable_bounds(self, messages: list[dict[str, Any]]) -> tuple[int, int]:
        head_end = self._head_end(messages)
        return head_end, self._tail_start(messages, head_end)

    # -- compression -------------------------------------------------------------

    def compress(
        self, messages: list[dict[str, Any]], current_tokens: Optional[int] = None,
        focus_topic: Optional[str] = None, force: bool = False, memory_context: str = "",
    ) -> list[dict[str, Any]]:
        try:
            return self._compress(messages, current_tokens, focus_topic, force, memory_context)
        except Exception as exc:  # health: allow BLE001 -- fail-open: never wedge a session
            logger.warning("billion-context fold failed, leaving context unchanged: %s", exc)
            return messages

    def _compress(self, messages, current_tokens, focus_topic, force, memory_context):
        cfg = self._config()
        tokens = current_tokens or estimate_messages_tokens(messages)
        emergency = bool(self.context_length) and tokens >= self.context_length * float(
            cfg["emergency_threshold_pct"])
        result = list(messages)
        # Tier distillation first when not in emergency and summary mass is high.
        if cfg["tiers_enabled"] and not emergency:
            distilled = self._maybe_distill_tier(result, focus_topic, memory_context)
            if distilled is not None:
                return self._after_fold(distilled)
        folded = self._fold_oldest_range(result, force=force or emergency,
                                         focus_topic=focus_topic, memory_context=memory_context)
        if folded is None and cfg["tiers_enabled"]:
            folded = self._maybe_distill_tier(result, focus_topic, memory_context)
        if folded is None:
            return messages
        return self._after_fold(folded)

    def _after_fold(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self.compression_count += 1
        self._baseline_tokens = estimate_messages_tokens(messages)
        return messages

    def _fold_oldest_range(self, messages, *, force, focus_topic, memory_context):
        cfg = self._config()
        start, end = self._foldable_bounds(messages)
        # Existing fold carriers stay put: new folds take the oldest RAW range
        # after them, so blocks accumulate and tier distillation can fire.
        while start < end and carrier_block_id(messages[start]) is not None:
            start += 1
        if end <= start:
            return None
        # Oldest contiguous chunk up to the growth cadence (incremental, not
        # one giant middle). Emergency/manual folds may take more.
        budget = int(cfg["growth_tokens"]) * (4 if force else 1)
        chunk_end = start
        chunk_tokens = 0
        while chunk_end < end and chunk_tokens < budget:
            if carrier_block_id(messages[chunk_end]) is not None:
                break
            chunk_tokens += estimate_message_tokens(messages[chunk_end])
            chunk_end += 1
        # Do not split a tool call from its results at the chunk boundary.
        while chunk_end > start and messages[chunk_end - 1].get("tool_calls"):
            chunk_end -= 1
        if chunk_end <= start:
            return None
        chunk = messages[start:chunk_end]
        chunk_tokens = estimate_messages_tokens(chunk)
        min_fold = int(cfg["min_fold_tokens"]) if not force else min(500, int(cfg["min_fold_tokens"]))
        if chunk_tokens < min_fold:
            return None
        child_ids = [bid for m in chunk if (bid := carrier_block_id(m)) is not None]
        tier = 1
        if child_ids and len(child_ids) == len(chunk):
            tier = min(int(cfg["max_tier"]), max(carrier_tier(m) or 1 for m in chunk) + 1)
        summary = self._summarize(chunk, tier=tier, focus_topic=focus_topic,
                                  memory_context=memory_context)
        return self._apply_fold(messages, start, chunk_end, summary, tier=tier, child_ids=child_ids)

    def _maybe_distill_tier(self, messages, focus_topic, memory_context):
        cfg = self._config()
        trigger_mass = int(cfg["growth_tokens"]) * float(cfg["tier_trigger_multiplier"])
        for tier in (1, 2):
            if tier >= int(cfg["max_tier"]):
                continue
            carriers = [(i, m) for i, m in enumerate(messages) if carrier_tier(m) == tier]
            mass = sum(estimate_message_tokens(m) for _, m in carriers)
            if len(carriers) >= 2 and mass >= trigger_mass:
                start = carriers[0][0]
                # Only distill a contiguous run of carriers at the front.
                run_end = start
                while run_end < len(messages) and carrier_tier(messages[run_end]) == tier:
                    run_end += 1
                if run_end - start < 2:
                    continue
                chunk = messages[start:run_end]
                child_ids = [carrier_block_id(m) for m in chunk]
                summary = self._summarize(chunk, tier=tier + 1, focus_topic=focus_topic,
                                          memory_context=memory_context)
                return self._apply_fold(messages, start, run_end, summary,
                                        tier=tier + 1,
                                        child_ids=[c for c in child_ids if c is not None])
        return None

    def _apply_fold(self, messages, start, end, summary, *, tier, child_ids):
        chunk = messages[start:end]
        tokens_before = estimate_messages_tokens(chunk)
        store = self._get_store()
        block_id = store.add_block(
            session_id=self._session_id, tier=tier, summary=summary,
            originals=copy.deepcopy(chunk), child_ids=child_ids,
            tokens_before=tokens_before, tokens_after=estimate_tokens_text(summary),
        )
        carrier = {
            "role": self._carrier_role(messages, start, end),
            "content": (
                f"{CARRIER_MARKER}{block_id} tier{tier} — {len(chunk)} messages folded, "
                f"~{tokens_before} tokens. Originals kept: use decompress(block_id={block_id}) "
                f"for exact content, search_context to search folded content.]\n{summary}"
            ),
        }
        return messages[:start] + [carrier] + messages[end:]

    @staticmethod
    def _carrier_role(messages, start, end) -> str:
        prev_role = messages[start - 1].get("role") if start > 0 else None
        next_role = messages[end].get("role") if end < len(messages) else None
        role = "user" if prev_role in (None, "system", "assistant", "tool") else "assistant"
        if next_role == role:
            role = "assistant" if role == "user" else "user"
        return role

    # -- summarization -------------------------------------------------------------

    def _summarize(self, chunk, *, tier, focus_topic, memory_context) -> str:
        cfg = self._config()
        rendered = self._render_chunk(chunk)
        system = PHILOSOPHY + "\n\n" + rules_for_tier(tier)
        user = rendered
        if focus_topic:
            user += f"\n\nFocus topic for this fold: {focus_topic}"
        if memory_context:
            user += f"\n\nMemory context:\n{memory_context[:6000]}"
        try:
            summary = self._call_summarizer(system, user).strip()
            if len(summary) < int(cfg["min_summary_chars"]):
                raise ValueError("summary too short")
        except Exception as exc:  # health: allow BLE001 -- fallback fold keeps turn working
            if not cfg["fallback_on_summary_error"]:
                raise
            logger.warning("billion-context summary call failed (%s); extractive fallback fold", exc)
            summary = self._extractive_fallback(chunk)
        return summary[: int(cfg["max_summary_chars"])]

    def _call_summarizer(self, system: str, user: str) -> str:
        if self._summarizer is not None:
            return self._summarizer(system, user)
        from agent.auxiliary_client import call_llm

        response = call_llm(
            task="compression",
            main_runtime={
                "model": self._model, "provider": self._provider,
                "base_url": self._base_url, "api_key": self._api_key,
                "api_mode": self._api_mode,
            },
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
        content = ""
        choices = getattr(response, "choices", None) or []
        if choices:
            message = getattr(choices[0], "message", None)
            content = getattr(message, "content", "") or getattr(message, "reasoning_content", "") or ""
        if not content and isinstance(response, dict):
            content = str(response.get("content") or "")
        return str(content)

    @staticmethod
    def _render_chunk(chunk: list[dict[str, Any]]) -> str:
        lines = []
        for i, message in enumerate(chunk):
            ref = f"m{i:05d}"
            role = message.get("role", "?")
            lines.append(f"[{ref} {role}] {message_text(message)}")
        return "\n\n".join(lines)

    @staticmethod
    def _extractive_fallback(chunk: list[dict[str, Any]]) -> str:
        lines = ["[extractive fallback fold — summary model unavailable; originals kept]"]
        for i, message in enumerate(chunk):
            text = " ".join(message_text(message).split())
            if text:
                lines.append(f"- m{i:05d} {message.get('role', '?')}: {text[:240]}")
        return "\n".join(lines)[:4000]

    # -- expansion / switching -------------------------------------------------------

    def expand_messages(self, messages: list[dict[str, Any]], *, full: bool = True) -> list[dict[str, Any]]:
        """Replace fold carriers with their exact originals (switch-back proof)."""
        store = self._get_store()
        expanded: list[dict[str, Any]] = []
        for message in messages:
            block_id = carrier_block_id(message)
            if block_id is None:
                expanded.append(message)
            else:
                originals = store.expand_block(block_id, full=full)
                expanded.extend(originals if originals else [message])
        return expanded

    # -- tools -------------------------------------------------------------------------

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "compress",
                "description": "Fold the oldest foldable context range now (automatic folding "
                               "already runs on a growth cadence; this is a manual extra).",
                "parameters": {"type": "object", "properties": {
                    "focus_topic": {"type": "string", "description": "Optional focus for the fold summary."}}},
            },
            {
                "name": "decompress",
                "description": "Restore exact original messages behind a billion-context fold block.",
                "parameters": {"type": "object", "properties": {
                    "block_id": {"type": "integer"},
                    "full": {"type": "boolean", "description": "Recurse to raw originals (default true)."}},
                    "required": ["block_id"]},
            },
            {
                "name": "search_context",
                "description": "Keyword search over folded summaries and folded-away originals.",
                "parameters": {"type": "object", "properties": {
                    "query": {"type": "string"}}, "required": ["query"]},
            },
            {
                "name": "acp_status",
                "description": "billion-context status: size, folds, tiers, tokens saved.",
                "parameters": {"type": "object", "properties": {}},
            },
        ]

    def handle_tool_call(self, name: str, args: dict[str, Any], **kwargs) -> str:
        try:
            return json.dumps(self._handle_tool(name, args or {}, kwargs), ensure_ascii=False)
        except Exception as exc:  # health: allow BLE001 -- tool errors return, never raise into turn
            return json.dumps({"error": str(exc)})

    def _handle_tool(self, name, args, kwargs) -> dict[str, Any]:
        store = self._get_store()
        if name == "acp_status":
            return self.get_status()
        if name == "search_context":
            hits = store.search(str(args.get("query") or ""), self._session_id)
            return {"hits": [{"block_id": h["id"], "tier": h["tier"], "score": h["score"],
                              "summary": h["summary"][:500]} for h in hits]}
        if name == "decompress":
            block_id = int(args.get("block_id") or 0)
            originals = store.expand_block(block_id, full=bool(args.get("full", True)))
            if not originals:
                return {"error": f"no fold block b{block_id}"}
            return {"block_id": block_id, "messages": originals}
        if name == "compress":
            messages = kwargs.get("messages")
            if not isinstance(messages, list):
                return {"status": "automatic folding is active; no live message list was provided"}
            folded = self.compress(messages, force=True, focus_topic=args.get("focus_topic"))
            if folded is messages or len(folded) == len(messages):
                return {"status": "nothing foldable yet"}
            messages[:] = folded
            return {"status": "folded", "messages_now": len(messages)}
        return {"error": f"Unknown context engine tool: {name}"}

    def get_status(self) -> dict[str, Any]:
        status = super().get_status()
        try:
            store_ready = self._store is not None or (
                self._store_path is not None and Path(self._store_path).exists())
            blocks = self._get_store().list_blocks(self._session_id, active_only=False) if store_ready else []
        except Exception:  # health: allow BLE001 -- status must not raise
            blocks = []
        active = [b for b in blocks if b["active"]]
        status.update({
            "engine": self.name,
            "growth_tokens": int(self._config()["growth_tokens"]),
            "baseline_tokens": self._baseline_tokens,
            "folds_total": len(blocks),
            "folds_active": len(active),
            "folds_by_tier": {str(t): sum(1 for b in active if b["tier"] == t) for t in (1, 2, 3)},
            "tokens_saved": sum(b["tokens_before"] - b["tokens_after"] for b in active),
            "originals_kept": sum(len(b["originals"]) for b in blocks),
        })
        return status

    def head_fingerprint(self, messages: list[dict[str, Any]]) -> str:
        """Cache-prefix stability measure: hash of the protected head."""
        head = messages[: self._head_end(messages)]
        return hashlib.sha256(json.dumps(head, sort_keys=True, default=str).encode()).hexdigest()[:16]


def register(ctx) -> None:
    ctx.register_context_engine(BillionContextEngine())
