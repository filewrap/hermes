"""Credential-pool rotation tail for ``recover_with_credential_pool``: the bounded
force-retry lap once every key has failed, and swapping the rotated entry in (with the
quota-revert arm).

Split out of ``agent.agent_runtime_helpers`` (code-health size ratchet); that module keeps
the recovery dispatch and calls these two helpers.
"""
from __future__ import annotations

import logging

from agent.credential_pool import credential_pool_entry_serves_endpoint
from agent.error_classifier import FailoverReason

logger = logging.getLogger("run_agent")  # origin module's logger name: log records / caplog filters unchanged


def force_retry_lap_entry(agent, pool, pool_provider: str, credential_id, model):
    """Next entry for one bounded force-retry lap, or None.

    Every key failed: clear the benches once and go through all keys again, starting on a
    different key. One lap per turn episode — the turn id bounds it; without one, once per
    pool instance on this agent. The lap is spent even when it yields no entry.
    """
    turn_id = getattr(agent, "_inflight_turn_id", None)
    lap_key = (pool_provider, turn_id or f"pool:{id(pool)}")
    used = getattr(agent, "_credential_pool_force_laps", None)
    if not isinstance(used, set):
        used = set()
        agent._credential_pool_force_laps = used
    if lap_key in used or not hasattr(pool, "force_retry_lap"):
        return None
    used.add(lap_key)
    return pool.force_retry_lap(
        exclude_ids=[credential_id] if credential_id else (),
        model=model if isinstance(model, str) else None)


def swap_rotated_entry(agent, pool, next_entry, *, credential_id, effective_reason,
                       label: str, rotate_status: int, arm_revert: bool) -> bool:
    """Swap the rotated ``next_entry`` in; True when swapped. ``arm_revert`` arms the
    per-turn revert to the benched preferred entry (never for a force-retry lap)."""
    if not credential_pool_entry_serves_endpoint(next_entry, getattr(agent, "base_url", None)):
        # Mixed same-provider pool (#68237): the entry serves another endpoint and _swap_credential
        # would rebind this session to it. Treat as no recovery, like a rotation that yields nothing.
        logger.info(
            "Credential %s (%s) — pool entry %s serves another endpoint; not swapping",
            rotate_status, label, getattr(next_entry, "id", "?"),
        )
        return False
    logger.info(
        "Credential %s (%s) — rotated to pool entry %s",
        rotate_status, label, getattr(next_entry, "id", "?"),
    )
    swapped = agent._swap_credential(next_entry) is not False
    benched = next((e for e in pool.entries() if e.id == credential_id), None) if credential_id else None
    if (
        arm_revert
        and swapped
        and benched is not None
        and benched.priority < getattr(next_entry, "priority", benched.priority)
        and not getattr(agent, "_credential_pool_revert_id", None)
        and effective_reason in (FailoverReason.rate_limit, FailoverReason.billing)
    ):
        # A quota bench (429/402) lifts when the window reopens, and a fresh session's
        # select() would go straight back to this entry; arm the per-turn hook so the live
        # session does too (#114501). Only when the benched entry OUTRANKS the one we rotated
        # to: a session that was already on the fallback (preferred benched elsewhere) and
        # rotates UP once the preferred window reopened must not be pulled back down when
        # the fallback's cooldown lifts. Keep the FIRST benched entry across chained
        # rotations — it is the preferred one. Auth benches are not windows; they stay.
        agent._credential_pool_revert_id = credential_id
    return swapped
