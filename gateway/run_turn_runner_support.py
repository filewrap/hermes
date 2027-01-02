"""Small turn-runner support helpers: approval-button probing, viewer turns, persisted-turn
receipts, API runtime locks and resolution-failure replies.

Split out of ``gateway.run_turn_runner`` (file-size ratchet); the names stay importable from the
facade so existing imports keep working.
"""

from __future__ import annotations

from agent.i18n import t
from gateway.config import Platform
from gateway.platforms.base import BasePlatformAdapter


def _renders_exec_approval_buttons(adapter_cls: type) -> bool:
    """True when the adapter class renders native approval buttons. BasePlatformAdapter subclasses
    say so through ``supports_exec_approval_buttons``; anything else (test doubles, relay-style
    duck types) counts when it defines ``send_exec_approval`` itself."""
    probe = getattr(adapter_cls, "supports_exec_approval_buttons", None)
    if callable(probe) and issubclass(adapter_cls, BasePlatformAdapter):
        return bool(probe())
    return getattr(adapter_cls, "send_exec_approval", None) is not None


# Rendered on a native clarify card whose wait ended without a click (mirrors the notice the
# Slack click handler shows on a dead entry).
def _clarify_expired_notice() -> str:
    return t("gateway.clarify.expired")


def _finite_viewer_turn() -> bool:
    from gateway.session_finite import finite_turn_required
    return finite_turn_required() is True


def _persisted_turn(agent, agent_history, result, compressions) -> dict | None:
    """``message.complete.persisted_turn`` for this turn, the receipt the TUI gateway's own turns
    publish: clients bind the streamed reply to its stored row instead of comparing words. The
    agent copies ``conversation_history`` into its message list, so an untouched pre-turn prefix
    is the same dicts (transcript rows here carry no ``_row_id`` to compare)."""
    from agent.persisted_turn_receipt import persisted_turn_receipt
    from gateway.session_results import settled_outcome
    if not isinstance(result, dict):
        return None
    status = {"interrupted": "interrupted", "failed": "error",
              "completed": "complete"}[settled_outcome(result)]
    return persisted_turn_receipt(
        result.get("messages"), getattr(agent, "_persist_user_message_idx", None), agent_history,
        result.get("final_response"), status,
        compression_unchanged=type(compressions) is int and compressions == getattr(
            getattr(agent, "context_compressor", None), "compression_count", None),
        prefix_row_matches=lambda before, after: before is after,
        turn_uids=getattr(agent, "_current_turn_uids", ()))


def _settle_api_runtime_lock(agent, result, captured):
    """A confirmed API model lock settles only on the runtime it named (main's
    ``_finish_turn_result``): the served runtime rides the usage, a mismatch fails the turn."""
    from gateway.session_api_turn import api_runtime_locked
    api = api_runtime_locked()
    if api is None or not isinstance(result, dict):
        return
    settings = api['settings']
    try:
        captured['usage']['runtime'] = api['adapter']._turn_runtime_metadata(
            agent, route=settings.get('route'), requested_runtime=settings.get('requested_runtime'),
            route_source=settings.get('route_source') or '', confirmed_runtime_lock=True,
            resolved_runtime=api.get('resolved_runtime'))
    except RuntimeError as exc:
        result.update(final_response='', failed=True, completed=False, error=str(exc))

