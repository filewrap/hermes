"""Message edits (beta): an edited Telegram message asks before it turns.

When ``platforms.telegram.message_edits`` is on for the active profile, an edit
of a user message does not start a turn directly: the adapter holds the built
event (the pending store below) and sends one Yes/No prompt. Yes runs the edit
as a new turn carrying the corrected text (the event carries ``edit_revision``
and the edit metadata the runner's turn prep reads; the turn corrects the
previous reply when the correction changes the answer — see
``gateway/message_edits.py``). No deletes the prompt and nothing runs. There is
no timeout auto-action; an unanswered prompt's held event simply expires from
the store. A second edit of the same message supersedes the held one.

The reply cache below remembers, per (chat, user message), the Telegram id of
the turn response that answered it — the id the final send edits when a later
edit corrects that answer. Only turn responses are recorded (the
``telegram_threaded_reply`` marker the final send sets); status messages,
cards and the prompt itself never land here. TTL 600s, 128 entries, same shape
as the threaded-replies chain store: an edit lands seconds after the original,
so a short-lived cache is enough, and a miss just means the correction goes
out as a new message.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Optional

from gateway.message_edits import (
    EDIT_METADATA_CORRECTS_REPLY_ID,
    EDIT_METADATA_IS_EDIT,
    EDIT_METADATA_MESSAGE_ID,
)

__all__ = [
    "EDIT_METADATA_CORRECTS_REPLY_ID",
    "EDIT_METADATA_IS_EDIT",
    "EDIT_METADATA_MESSAGE_ID",
    "PROMPT_TEXT",
    "clear_reply",
    "edit_revision_for",
    "message_edits_enabled",
    "pending_edit_for",
    "previous_reply_id_for",
    "record_reply",
    "stash_pending_edit",
    "take_pending_edit",
]

_CONFIG_KEY = "message_edits"
_RUNTIME_ATTR = "_message_edits_runtime"
_REPLY_TTL_S = 600.0
_REPLY_MAX_ENTRIES = 128

#: The one prompt the adapter sends for an admitted edit (Yes/No buttons).
PROMPT_TEXT = "Edit detected. Send it as a new turn?"
#: Held edits expire unanswered after this long (cleanup only; no auto-action).
_PENDING_TTL_S = 3600.0
_PENDING_MAX_ENTRIES = 128


def message_edits_enabled(adapter: Any) -> bool:
    """Profile-wide ``platforms.telegram.message_edits``; False when unset.

    The live runtime attr (set by the /settings toggle) wins over the
    persisted config value, exactly like the threaded-replies reader.
    """
    runtime = getattr(adapter, _RUNTIME_ATTR, None)
    if runtime is not None:
        return bool(runtime)
    extra = getattr(getattr(adapter, "config", None), "extra", None)
    if isinstance(extra, dict):
        return bool(extra.get(_CONFIG_KEY, False))
    return False


def _reply_store(adapter: Any) -> dict:
    store = getattr(adapter, "_message_edit_replies", None)
    if not isinstance(store, dict):
        store = {}
        adapter._message_edit_replies = store
    return store


def _prune_reply_store(store: dict) -> None:
    now = time.monotonic()
    for key in [key for key, (_, stamp) in store.items() if now - stamp > _REPLY_TTL_S]:
        del store[key]
    while len(store) > _REPLY_MAX_ENTRIES:
        del store[min(store, key=lambda key: store[key][1])]


def record_reply(adapter: Any, chat_id: Any, user_message_id: Any, reply_message_id: Any) -> None:
    """Remember a turn response's id as the reply to (chat, user message)."""
    if not user_message_id or not reply_message_id:
        return
    store = _reply_store(adapter)
    store[(str(chat_id), str(user_message_id))] = (str(reply_message_id), time.monotonic())
    _prune_reply_store(store)


def clear_reply(adapter: Any, chat_id: Any, user_message_id: Any) -> None:
    """Drop the recorded reply for (chat, user message); a failed send has none."""
    if not user_message_id:
        return
    _reply_store(adapter).pop((str(chat_id), str(user_message_id)), None)


def previous_reply_id_for(adapter: Any, chat_id: Any, user_message_id: Any) -> Optional[str]:
    """The recorded reply id for (chat, user message), or None when cold."""
    if not user_message_id:
        return None
    store = _reply_store(adapter)
    entry = store.get((str(chat_id), str(user_message_id)))
    if entry is None:
        return None
    reply_id, stamp = entry
    if time.monotonic() - stamp > _REPLY_TTL_S:
        del store[(str(chat_id), str(user_message_id))]
        return None
    return str(reply_id)


def edit_revision_for(message: Any) -> str:
    """Identity of one edit: ``"<message id>:<edit epoch>"``.

    Telethon's MessageEdited event keeps only the edited message (no update
    id), so the revision is derived from the message id and its edit date —
    each edit bumps the date, so each revision is unique. Falls back to the
    current time when the message carries no edit date.
    """
    message_id = str(getattr(message, "id", "") or "")
    edit_date = getattr(message, "edit_date", None)
    stamp = None
    if isinstance(edit_date, datetime):
        try:
            stamp = int(edit_date.timestamp())
        except (ValueError, OverflowError, OSError):
            stamp = None
    if stamp is None:
        stamp = int(time.time())
    return f"{message_id}:{stamp}"


def _pending_store(adapter: Any) -> dict:
    store = getattr(adapter, "_pending_message_edits", None)
    if not isinstance(store, dict):
        store = {}
        adapter._pending_message_edits = store
    return store


def _prune_pending(store: dict) -> None:
    now = time.monotonic()
    for token in [t for t, r in store.items() if now - r.get("created_at", 0) > _PENDING_TTL_S]:
        del store[token]
    while len(store) > _PENDING_MAX_ENTRIES:
        del store[min(store, key=lambda t: store[t].get("created_at", 0))]


def stash_pending_edit(adapter: Any, token: str, record: dict) -> Optional[dict]:
    """Hold one edit event behind its prompt token. A second edit of the same
    (chat, user, message) supersedes the held one; the superseded record is
    returned so the caller can delete its prompt message."""
    store = _pending_store(adapter)
    _prune_pending(store)
    superseded = None
    for old_token, old in list(store.items()):
        if old.get("key") == record.get("key"):
            superseded = store.pop(old_token)
    record.setdefault("created_at", time.monotonic())
    store[token] = record
    _prune_pending(store)
    return superseded


def pending_edit_for(adapter: Any, token: str) -> Optional[dict]:
    """The held edit for a prompt token, or None when expired/answered."""
    store = _pending_store(adapter)
    _prune_pending(store)
    return store.get(token)


def take_pending_edit(adapter: Any, token: str) -> Optional[dict]:
    """Pop the held edit for a prompt token (answered prompts are one-shot)."""
    store = _pending_store(adapter)
    _prune_pending(store)
    return store.pop(token, None)
