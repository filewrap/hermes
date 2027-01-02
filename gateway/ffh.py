"""Time-travel sessions (``/ffh``, V3 item 9): per-chat fork state.

One chat can hold a main session plus fork sessions side by side. A reply is
an address: replying to a message routes the turn to the session that message
belongs to. The state that makes that work lives in the profile store's
``state_meta`` KV, one record per chat lane (platform + chat + thread):

- ``main``: the session plain group messages belong to.
- ``active``: the session plain DM messages belong to (the active-session
  pointer; switching, forking and replying move it).
- ``forks``: fork session id -> ``{parent, label}``. The label is lineage
  only (``9.1``, ``9.1.1`` for a fork of a fork); it is never injected into
  messages as an id.
- ``addresses``: platform message id -> session id, both sides (the owner's
  messages and Hermes' sent messages), recorded from now on. This is the
  reply-routing index; the transcript's own ``platform_message_id`` rows are
  the fallback for messages recorded before this index existed.
- ``deleted``: fork session ids known deleted, so a reply to one of their
  messages injects the quoted pair into the active session instead of
  routing nowhere.

Everything here is plain data helpers; the gateway behaviour lives in
``gateway/slash_commands_ffh.py``.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

# Address index bound per chat: reply routing only needs recent messages, and
# an unbounded index would grow the state record forever. Oldest entries drop
# first; the transcript fallback still covers inbound messages past the cap.
MAX_ADDRESSES = 4000


def ffh_state_key(source: Any) -> str:
    """``state_meta`` key for one chat lane. The thread is part of the lane: a
    forum topic / DM topic is its own session lane, so its forks are its own."""
    platform = str(getattr(getattr(source, "platform", None), "value", "") or "")
    chat_id = str(getattr(source, "chat_id", "") or "")
    thread_id = str(getattr(source, "thread_id", "") or "")
    return f"ffh:chat:{platform}:{chat_id}:{thread_id}"


def empty_state() -> dict[str, Any]:
    return {"main": None, "active": None, "forks": {}, "addresses": {}, "deleted": []}


def load_state(store: Any, source: Any) -> dict[str, Any]:
    """The chat's ffh state, or an empty state when none is recorded yet.
    Never raises: a bad record reads as no forks, so routing falls back to
    the chat's bound session exactly as before this feature."""
    if store is None:
        return empty_state()
    try:
        raw = store.state_meta.get(ffh_state_key(source))
    except Exception:
        logger.debug("ffh: state read failed", exc_info=True)
        return empty_state()
    if not raw:
        return empty_state()
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("ffh: unparseable state for %s; starting empty", ffh_state_key(source))
        return empty_state()
    if not isinstance(data, dict):
        return empty_state()
    state = empty_state()
    state["main"] = data.get("main") or None
    state["active"] = data.get("active") or None
    if isinstance(data.get("forks"), dict):
        state["forks"] = {
            str(sid): {"parent": str(info.get("parent") or ""), "label": str(info.get("label") or "")}
            for sid, info in data["forks"].items() if isinstance(info, dict)
        }
    if isinstance(data.get("addresses"), dict):
        state["addresses"] = {str(k): str(v) for k, v in data["addresses"].items() if v}
    if isinstance(data.get("deleted"), list):
        state["deleted"] = [str(sid) for sid in data["deleted"] if sid]
    return state


def save_state(store: Any, source: Any, state: dict[str, Any]) -> None:
    """Persist *state* for the chat lane. Best-effort: a failed write keeps
    the in-turn behaviour and loses only the durable pointer."""
    if store is None:
        return
    addresses = state.get("addresses") or {}
    if len(addresses) > MAX_ADDRESSES:
        state["addresses"] = dict(list(addresses.items())[-MAX_ADDRESSES:])
    try:
        store.state_meta.set(ffh_state_key(source), json.dumps(state))
    except Exception:
        logger.warning("ffh: state write failed for %s", ffh_state_key(source), exc_info=True)


def record_address(state: dict[str, Any], message_id: Any, session_id: Optional[str]) -> bool:
    """Point one platform message id at its session. True when changed."""
    mid = str(message_id or "").strip()
    sid = str(session_id or "").strip()
    if not mid or not sid:
        return False
    if state["addresses"].get(mid) == sid:
        return False
    # Re-insert so the cap drops by last-recorded order, not first-seen.
    state["addresses"].pop(mid, None)
    state["addresses"][mid] = sid
    return True


def fork_label(state: dict[str, Any], parent_session_id: str, turn_index: int) -> str:
    """Lineage label for a new fork of *parent_session_id* taken at user-turn
    *turn_index* of the parent: ``9.1`` for the first fork at turn 9 of the
    main session, ``9.1.1`` for a fork of that fork. Label only — it names
    the fork in listings and titles, never a message."""
    siblings = sum(1 for info in state["forks"].values() if info.get("parent") == parent_session_id)
    parent_info = state["forks"].get(parent_session_id) or {}
    parent_label = str(parent_info.get("label") or "")
    if parent_label:
        return f"{parent_label}.{siblings + 1}"
    return f"{max(1, int(turn_index or 1))}.{siblings + 1}"
