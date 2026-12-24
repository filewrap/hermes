"""Context-full hint: one small self-deleting message as a session nears compression.

Owner-ordered shape (Pending List V2 item 3): a single hint-like message when
the session nears its context limit, saying compression will now happen,
auto-deleting after about two minutes, with no per-turn spam.

Trigger source is read-only usage state the turn already reports
(``last_prompt_tokens`` against the compressor's effective
``threshold_tokens`` — the real compression trigger, including the small-window
floor, per-model thresholds and any absolute token cap). Nothing here touches
the compressor: no threshold or behaviour change, only observation. Firing at
90% of the compression threshold (rather than 90% of the raw window) is what
makes the hint reachable at all: compression intervenes at the threshold
(50% of a large window, floored at 75% below 512K), so a window-relative
warning would almost never be seen before compression already ran. The text
therefore names the compression threshold and shows the window percentage the
footer already shows, instead of claiming the window itself is nearly full
when it may be at 45%.

Notice settings: this hint is deliberately NOT gated on
``compression.progress_notices`` (default off). That setting governs the
routine progress chatter *during* compression; gating an explicitly ordered
one-shot hint on it would mean the hint never shows. It does respect
``compression.enabled`` (no compression coming, no hint claiming one is) and
its own ``compression.context_full_hint`` switch (default on), both read live
per turn. The gateway call site additionally applies the usual automatic-notice
rules (bot peers, finite turns, intentional silence, raw/local surfaces).

Re-arm: once per approach. After firing, the session stays muted while usage
remains at or above 80% of the threshold (hysteresis, so hovering at the line
cannot re-fire); it re-arms when usage drops below that — which is what
compression, a /new, or a switch to a larger window all produce — or when the
compressor reports its post-compression sentinel (``last_prompt_tokens < 0``).
State is in-memory per gateway process, keyed by session key: a gateway
restart can therefore re-fire once for a still-full session. That is the
accepted limit; persisting hint state was not worth a schema change.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger("gateway.run")

#: Fire when usage reaches this fraction of the compression threshold.
HINT_TRIGGER_FRACTION = 0.90
#: Re-arm only once usage falls below this fraction of the threshold.
HINT_REARM_FRACTION = 0.80
#: Fallback trigger when no threshold is known: this fraction of the window.
HINT_WINDOW_FALLBACK_FRACTION = 0.90
#: How long the hint stays up before deleting itself (~2 minutes, owner shape).
HINT_DELETE_AFTER_SECONDS = 120.0
#: Bound on remembered sessions (LRU); eviction simply re-arms that session.
HINT_TRACKER_MAX_SESSIONS = 1024

HINT_TEXT_THRESHOLD = (
    "💡 Context is close to the compression threshold ({pct}% of the window) "
    "— compression will run soon."
)
HINT_TEXT_WINDOW = "💡 Context nearly full ({pct}%) — compression will run soon."


def _config_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def context_full_hint_enabled(config: Any) -> bool:
    """True unless compression is off or the hint's own switch is off.

    ``compression.progress_notices`` is intentionally not consulted (see the
    module docstring). A malformed config reads as the defaults: compression
    on, hint on.
    """
    compression = config.get("compression") if isinstance(config, dict) else None
    if not isinstance(compression, dict):
        return True
    if not _config_bool(compression.get("enabled"), True):
        return False
    return _config_bool(compression.get("context_full_hint"), True)


class ContextFullHintTracker:
    """Once-per-approach state: which sessions have already been hinted."""

    def __init__(self, max_sessions: int = HINT_TRACKER_MAX_SESSIONS) -> None:
        self._fired: OrderedDict[str, None] = OrderedDict()
        self._max_sessions = max(1, int(max_sessions))

    def release(self, session_key: str) -> None:
        """Forget a fired hint (e.g. its send failed, so a later turn may retry)."""
        self._fired.pop(session_key, None)

    def observe(
        self,
        session_key: str,
        *,
        used_tokens: Any,
        threshold_tokens: Any,
        context_length: Any,
    ) -> Optional[str]:
        """Record one turn's usage; return the hint text iff it should fire now.

        ``used_tokens < 0`` is the compressor's post-compression sentinel
        (awaiting real usage): re-arm, never fire. ``used_tokens == 0`` means
        no usage was reported: unknown, so neither fire nor change state.
        """
        if not session_key:
            return None
        try:
            used = int(used_tokens or 0)
            threshold = int(threshold_tokens or 0)
            window = int(context_length or 0)
        except (TypeError, ValueError):
            return None
        if used < 0:
            self.release(session_key)
            return None
        if used == 0:
            return None

        if threshold > 0:
            trigger_at = threshold * HINT_TRIGGER_FRACTION
            rearm_below = threshold * HINT_REARM_FRACTION
            template = HINT_TEXT_THRESHOLD
        elif window > 0:
            trigger_at = window * HINT_WINDOW_FALLBACK_FRACTION
            rearm_below = window * HINT_REARM_FRACTION
            template = HINT_TEXT_WINDOW
        else:
            return None

        if used < rearm_below:
            self.release(session_key)
            return None
        if used < trigger_at or session_key in self._fired:
            return None

        self._fired[session_key] = None
        self._fired.move_to_end(session_key)
        while len(self._fired) > self._max_sessions:
            self._fired.popitem(last=False)
        pct = round(used / window * 100) if window > 0 else round(used / threshold * 100)
        return template.format(pct=max(0, min(100, pct)))


async def _delete_hint_later(
    adapter: Any,
    chat_id: str,
    message_id: str,
    delay: float,
    sleep: Callable[[float], Awaitable[None]],
) -> None:
    """Delete the hint after ``delay``; every failure is harmless and swallowed."""
    try:
        await sleep(delay)
        await adapter.delete_message(chat_id, message_id)
    except Exception:  # health: allow BLE001 -- a failed hint delete must never surface
        logger.debug("context-full hint delete failed for %s/%s", chat_id, message_id, exc_info=True)


async def send_context_full_hint(
    adapter: Any,
    chat_id: str,
    text: str,
    *,
    metadata: Optional[dict[str, Any]] = None,
    delete_after: float = HINT_DELETE_AFTER_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    task_sink: Optional[set] = None,
) -> bool:
    """Send the one hint message and schedule its self-delete ~120s later.

    Returns True when the hint landed (even if it carries no message id to
    delete by — adapters without a deletion API simply leave it). The delete
    runs as a detached task so the post-delivery callback that calls this
    never waits out the two minutes; ``task_sink`` (a set the caller owns)
    keeps a strong reference until it finishes. Never raises.
    """
    try:
        result = await adapter.send(chat_id, text, metadata=metadata)
    except Exception:  # health: allow BLE001 -- the hint must never break the turn
        logger.debug("context-full hint send failed", exc_info=True)
        return False
    if not getattr(result, "success", False):
        logger.debug("context-full hint send refused: %s", getattr(result, "error", ""))
        return False
    message_id = getattr(result, "message_id", None)
    if message_id:
        task = asyncio.create_task(
            _delete_hint_later(adapter, str(chat_id), str(message_id), float(delete_after), sleep)
        )
        if task_sink is not None:
            task_sink.add(task)
            task.add_done_callback(task_sink.discard)
    return True


def schedule_context_full_hint(gateway: Any, event: Any, source: Any, session_key: str,
                               run_generation: Any, agent_result: Any,
                               intentional_silence: bool) -> None:
    """Register the hint as the turn's post-delivery callback, if it should fire.

    Post-delivery (like the usage-limit offer) so the hint lands under the reply:
    on non-streamed surfaces the reply is sent after the turn handler returns.
    Applies the automatic-notice rules — bot peer, finite turn, intentional
    silence, raw/local surfaces, failed/interrupted turn — and the live config
    switches. Usage is observed only on turns eligible to show the hint, so a
    muted turn never consumes the once-per-approach firing. Never raises.
    """
    try:
        if intentional_silence or not session_key or not isinstance(agent_result, dict):
            return
        if agent_result.get("failed") or agent_result.get("interrupted"):
            return
        from gateway.bot_peer_notices import automatic_notices_allowed
        if not automatic_notices_allowed(source):
            return
        from gateway.run import _gateway_surface_passes_raw_text, _load_gateway_config
        if _gateway_surface_passes_raw_text(getattr(source, "platform", None)):
            return
        from gateway.session_finite import finite_turn_required
        if finite_turn_required() is True:
            return
        if not context_full_hint_enabled(_load_gateway_config()):
            return
        adapter = gateway._delivery_adapter_for(source)
        register = getattr(adapter, "register_post_delivery_callback", None)
        if adapter is None or not callable(register):
            return
        tracker = getattr(gateway, "_context_full_hint_tracker", None)
        if tracker is None:
            tracker = gateway._context_full_hint_tracker = ContextFullHintTracker()
        text = tracker.observe(
            session_key,
            used_tokens=agent_result.get("last_prompt_tokens"),
            threshold_tokens=agent_result.get("compression_threshold_tokens"),
            context_length=agent_result.get("context_length"),
        )
        if not text:
            return
        metadata = gateway._event_thread_metadata(event, source)
        chat_id = source.chat_id
        tasks = getattr(gateway, "_context_full_hint_tasks", None)
        if tasks is None:
            tasks = gateway._context_full_hint_tasks = set()

        async def _send_hint() -> None:
            if not await send_context_full_hint(
                    adapter, chat_id, text, metadata=metadata, task_sink=tasks):
                # The hint never landed: re-arm so a later turn can retry it once.
                tracker.release(session_key)

        register(session_key, _send_hint, generation=run_generation)
    except Exception:  # health: allow BLE001 -- the hint must never break the turn
        logger.debug("context-full hint scheduling failed", exc_info=True)
