"""Autonomous-mode boot wiring for GatewayRunner.

Split out of ``gateway/run_startup.py``: a restart disables
autonomous mode, and the auto-resume drain must never restart an
autonomous turn. Module functions take the runner, the same shape as
``gateway.shutdown_flush.recover_gateway_pending``.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

# Bound only the optional transport cleanup; the owner run was already revoked.
_BOOT_PIN_TIMEOUT_SECONDS = 5.0

_AUTONOMOUS_AUTO_RESUME_BLOCK_STATES = frozenset({"running", "needs_input", "failed", "stopped"})


def autonomous_auto_resume_blocker(home: str | Path, session_key: str) -> Optional[dict[str, Any]]:
    """The autonomous run record blocking an auto-resume for this session, if any.

    A record in ``running`` (reconnect path), ``failed`` (what the boot
    marking leaves behind), ``needs_input`` or ``stopped`` (an owner-ended run with a leftover
    resume mark) means the interrupted turn belonged to the run: restarting
    it as an ordinary turn would rerun the goal's work outside the run
    record, and the owner decides via the resume ask on re-enable. Any other
    state — ``done``, ``idle``, or no record — leaves the drain alone.
    """
    from gateway import autonomous_state

    record = autonomous_state.find_run_for_session(home, session_key)
    if record is not None and str(record.get("state")) in _AUTONOMOUS_AUTO_RESUME_BLOCK_STATES:
        return record
    return None


async def fail_interrupted_autonomous_run_on_boot(runner) -> None:
    """Revoke the lease before the drain. Removal of an old Telegram pin is best-effort."""
    from gateway import autonomous_state
    from hermes_constants import get_routing_process_hermes_home

    home = get_routing_process_hermes_home()
    # Fail closed: a write error must not start another gateway with the old lease.
    healed = autonomous_state.fail_interrupted_run_on_boot(home)
    if healed:
        logger.info("Reconciled interrupted autonomous run %s: %s",
                    healed.get("run_id"), healed.get("state"))
    state = autonomous_state.load_state(home)
    pin, chat = state.get("pinned_message_id"), state.get("chat_id")
    if pin is None or chat is None:
        return
    adapters = getattr(runner, "adapters", {}) or {}
    adapter = next((a for k, a in adapters.items() if getattr(k, "value", k) == "telegram"), None)
    if adapter is None:
        return
    async def unpin_old_card():
        return await adapter.pin_chat_message(chat_id=chat, message_id=pin, unpin=True)

    task = asyncio.create_task(unpin_old_card())
    try:
        receipt = await asyncio.wait_for(asyncio.shield(task), timeout=_BOOT_PIN_TIMEOUT_SECONDS)
        if (isinstance(receipt, dict) and receipt.get("pinned") is False
                and str(receipt.get("message_id")) == str(pin)):
            autonomous_state.forget_inactive_pin(home, chat, pin)
    except TimeoutError:
        logger.warning("Mode is off; Telegram pin cleanup timed out and will be retried on a later boot")
    except Exception:
        logger.warning("Mode is off; could not confirm cleanup of old Telegram pin", exc_info=True)
    finally:
        if not task.done():
            # Do not hold startup behind a transport that ignores cancellation.
            task.add_done_callback(_retrieve_unpin_result)
            task.cancel()


def _retrieve_unpin_result(task) -> None:
    if not task.cancelled():
        task.exception()  # late result: no receipt was claimed; avoid unhandled task warnings
