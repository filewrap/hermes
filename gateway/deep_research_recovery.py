"""Process-local admission and restart reconciliation for durable research runs only."""
from pathlib import Path
import logging

from gateway import deep_research_sessions as store

logger = logging.getLogger(__name__)
_ACTIVE = {"starting", "running"}


def pause_orphan(home, owner, sid):
    directory = store.resolve_session_dir(home, owner, sid)
    with store._lock_for(directory / "session.json"):
        row = store.load_session(home, owner, sid)
        if row.get("status") not in _ACTIVE or row.get("run_process_id") == store.RESEARCH_PROCESS_ID:
            return False
        ready = bool(row.get("verified_report_sha256") and row.get("artifact_status") == "ready")
        reason = ("The gateway restarted during report delivery; check the topic before requesting a resend."
                  if ready else "The gateway restarted. Partial work is saved; only an explicit resume continues it.")
        store.update_session(home, owner, sid, status="interrupted",
                             failure_class="report_delivery_interrupted" if ready else "gateway_interrupted",
                             last_error=reason, final_response_status="interrupted")
        store.save_checkpoint(home, owner, sid, status="interrupted", last_error=reason)
        return True


def pause_previous_process_sessions(home):
    """Sweep only private research records in this already served Telegram profile."""
    root = Path(home).resolve() / "deep_research_sessions"
    if root.is_symlink() or not root.is_dir():
        return 0
    count = 0
    for owner in root.iterdir():
        if owner.is_symlink() or not owner.is_dir() or not store._USER_ID_RE.fullmatch(owner.name):
            continue
        for row in store.list_sessions(home, owner.name, statuses=_ACTIVE, limit=None):
            try:
                count += int(pause_orphan(home, owner.name, row["session_id"]))
            except (ValueError, OSError, TypeError):
                logger.warning("Could not reconcile an interrupted research record", exc_info=True)
    return count

async def pause_served_research_homes(runner):
    """Do not pause another process/profile's Telegram jobs on a multiplex host."""
    import asyncio
    from gateway.config import Platform
    from hermes_constants import get_routing_process_hermes_home
    homes = set()
    if Platform.TELEGRAM in (runner.adapters or {}):
        homes.add(Path(get_routing_process_hermes_home()).resolve())
    if getattr(runner.config, "multiplex_profiles", False):
        from gateway.run import _multiplex_profile_homes
        for name, home in _multiplex_profile_homes(runner.config):
            if Platform.TELEGRAM in ((getattr(runner, "_profile_adapters", {}) or {}).get(name) or {}):
                homes.add(Path(home).resolve())
    for home in homes:
        try:
            await asyncio.to_thread(pause_previous_process_sessions, home)
        except (OSError, ValueError):
            logger.warning("Failed to pause interrupted research in a served profile", exc_info=True)
