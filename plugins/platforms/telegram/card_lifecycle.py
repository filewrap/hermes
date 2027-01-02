"""Shared Telegram card lifecycle: 45-minute soft expiry and Close rules.

One rule set for every buttoned card that adopts it:

- A card soft-expires after ``CARD_TTL_SECONDS`` (45 minutes). Expiry is
  never a refusal: the next tap first re-checks current status, adjusts
  (re-renders) the card to that status, re-arms the TTL, and only then
  does the user act on the fresh card. A stale tap never executes blind.
- Close always deletes the card message, even when the card is expired
  or its in-memory state is already gone (restart, prune). In a DM the
  delete is instant; in a group only the profile owner or an allowed
  user may close, and anyone else gets the exact reason.
- State is hard-pruned only after ``CARD_HARD_TTL_SECONDS`` so an expired
  card can still be status-checked and adjusted instead of refused.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

CARD_TTL_SECONDS = 45 * 60
CARD_HARD_TTL_SECONDS = 24 * 60 * 60

_DM_TYPES = {"dm", "private", "direct"}
_GROUP_TYPES = {"group", "supergroup", "forum", "channel"}

CLOSE_GROUP_REASON = (
    "Only the profile owner or an allowed user can close this card in a group."
)
CLOSE_OTHER_ACCOUNT_REASON = (
    "This card belongs to another account; only that account can close it "
    "in a private chat."
)
CLOSE_UNKNOWN_CHAT_REASON = (
    "This card can only be closed in a private chat, or by the profile "
    "owner or an allowed user in a group."
)
REFRESHED_NOTICE = "Card refreshed with current status."


def card_expired(created_at: Any, *, now: Optional[float] = None) -> bool:
    """True when a card state is past the 45-minute soft expiry."""
    try:
        created = float(created_at)
    except (TypeError, ValueError):
        return True
    return (time.monotonic() if now is None else now) - created > CARD_TTL_SECONDS


def card_hard_expired(created_at: Any, *, now: Optional[float] = None) -> bool:
    """True when a card state may be pruned from memory entirely."""
    try:
        created = float(created_at)
    except (TypeError, ValueError):
        return True
    return (time.monotonic() if now is None else now) - created > CARD_HARD_TTL_SECONDS


def rearm(state: dict[str, Any], key: str = "created_at") -> None:
    """Restart a card's soft-expiry clock after a status refresh."""
    state[key] = time.monotonic()


def is_dm(source: Any) -> bool:
    return str(getattr(source, "chat_type", "") or "") in _DM_TYPES


def is_group(source: Any) -> bool:
    return str(getattr(source, "chat_type", "") or "") in _GROUP_TYPES


def close_refusal_reason(
    source: Any,
    *,
    card_user_id: Any = None,
    is_owner: bool = False,
    is_allowed: bool = False,
) -> Optional[str]:
    """Exact reason Close must refuse, or None when Close may delete now.

    DM: instant, unless the card is known to belong to another account.
    Group: profile owner or allowed user only. Expiry never refuses.
    """
    if is_dm(source):
        owner_id = str(card_user_id or "")
        if owner_id and owner_id != str(getattr(source, "user_id", "") or ""):
            return CLOSE_OTHER_ACCOUNT_REASON
        return None
    if is_group(source):
        return None if (is_owner or is_allowed) else CLOSE_GROUP_REASON
    return CLOSE_UNKNOWN_CHAT_REASON


def owner_or_allowed(adapter: Any, source: Any) -> tuple[bool, bool]:
    """(is_owner, is_allowed) from the adapter's checks, failing closed."""
    is_owner = False
    owner_check = getattr(adapter, "_is_owner_user", None)
    if callable(owner_check):
        try:
            is_owner = bool(owner_check(getattr(source, "user_id", None), source))
        except TypeError:
            try:
                is_owner = bool(owner_check(getattr(source, "user_id", None)))
            except Exception:
                is_owner = False
        except Exception:
            is_owner = False
    is_allowed = False
    authorized = getattr(adapter, "_authorized", None)
    if callable(authorized):
        try:
            is_allowed = bool(authorized(source))
        except Exception:
            is_allowed = False
    return is_owner, is_allowed


async def delete_card_message(
    adapter: Any, chat_id: Any, message_id: Any,
    extra_message_ids: Any = (),
) -> bool:
    """Delete a card message (plus tracked extras); True when deletion ran.

    Prefers the adapter's ``delete_message``; falls back to the Telethon
    client's ``delete_messages``. Failure is logged, never raised: Close
    must not turn into an error card.
    """
    ids: list[str] = []
    for value in (message_id, *(extra_message_ids or ())):
        text = str(value or "")
        if text and text not in ids:
            ids.append(text)
    if not ids or not str(chat_id or ""):
        return False
    delete = getattr(adapter, "delete_message", None)
    if callable(delete):
        try:
            for mid in ids:
                await delete(str(chat_id), mid)
            return True
        except Exception:
            logger.debug("Card delete via adapter failed", exc_info=True)
    client = getattr(adapter, "_client", None)
    delete_messages = getattr(client, "delete_messages", None)
    if callable(delete_messages):
        try:
            numeric = [int(mid) for mid in ids if int(mid) > 0]
            peer_for = getattr(adapter, "_peer_for", None)
            peer = peer_for(chat_id) if callable(peer_for) else chat_id
            await delete_messages(peer, numeric)
            return True
        except Exception:
            logger.debug("Card delete via client failed", exc_info=True)
    return False
