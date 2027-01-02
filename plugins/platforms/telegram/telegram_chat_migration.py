"""A basic group that became a supergroup keeps working under the chat id Hermes knows it by.

Telegram replaces the group's chat id when the owner turns on topics, visible history, a public link
or some admin rights. Messages then arrive under the new id, while the home channel, cron targets and
session keys hold the old one, so the pair is remembered (``gateway.telegram_identity``): deliveries
to the old id go to the new chat, and a message from the new chat goes on in the old conversation.
The message itself keeps the chat id Telegram gave it, because its message ids are only valid there.
Who may use the bot does not change: allowlists, profile routes and per-chat settings never follow.

Telethon/MTProto only (layer 237, ``telethon_generator/data/api.tl``). The pair is learned from
Telegram's own statement about the OLD chat:

* the service message posted there — ``messageService`` whose action is
  ``messageActionChatMigrateTo#e1037f92 channel_id:long`` and whose ``peer_id`` is
  ``peerChat#36c6019a chat_id:long``;
* the old chat object itself — ``chat#41cbf256`` carries ``migrated_to:flags.6?InputChannel``
  (``inputChannel#f35aec28 channel_id:long access_hash:long``) once it has moved.

``messageActionChannelMigrateFrom#ea3948e9 title:string chat_id:long``, posted in the NEW chat, is a
claim made there and is ignored, exactly as upstream ignores its counterpart.

Chat ids here are the marked ids the fork uses everywhere (Telethon ``get_peer_id``): a basic group
is ``-chat_id`` and a supergroup/channel is ``-(1000000000000 + channel_id)``.
"""

from __future__ import annotations

from typing import Any, Optional

from gateway.telegram_identity import MovedMessageId, migrated_chats, remember_migration

_CHANNEL_MARK = 1000000000000


def basic_group_id(chat_id: Any) -> int:
    """Marked id of a basic group from its raw ``peerChat`` id."""
    return -abs(int(chat_id))


def supergroup_id(channel_id: Any) -> int:
    """Marked id of a supergroup from its raw ``peerChannel`` id."""
    return -(_CHANNEL_MARK + abs(int(channel_id)))


def _marked_peer_id(peer: Any) -> Optional[int]:
    """Marked id of a Telethon peer object, or ``None`` when it is not a group/channel peer."""
    kind = type(peer).__name__
    if kind == "PeerChat":
        return basic_group_id(peer.chat_id)
    if kind == "PeerChannel":
        return supergroup_id(peer.channel_id)
    if kind in {"InputPeerChat"}:
        return basic_group_id(peer.chat_id)
    if kind in {"InputPeerChannel", "InputChannel"}:
        return supergroup_id(peer.channel_id)
    return None


def learn_from_service_message(message: Any) -> Optional[tuple[int, int]]:
    """Remember the pair from the migrate service message in the old chat; return it, else ``None``."""
    action = getattr(message, "action", None)
    if type(action).__name__ != "MessageActionChatMigrateTo":
        return None
    old = _marked_peer_id(getattr(message, "peer_id", None))
    if old is None:
        chat_id = getattr(message, "chat_id", None)  # Telethon Message.chat_id is already marked
        old = int(chat_id) if isinstance(chat_id, int) and chat_id < 0 else None
    channel_id = getattr(action, "channel_id", None)
    if old is None or not channel_id:
        return None
    new = supergroup_id(channel_id)
    remember_migration(old, new)
    return old, new


def learn_from_chat(chat: Any) -> Optional[tuple[int, int]]:
    """Remember the pair from a basic-group chat object carrying ``migrated_to``, else ``None``."""
    migrated_to = getattr(chat, "migrated_to", None)
    channel_id = getattr(migrated_to, "channel_id", None)
    chat_id = getattr(chat, "id", None)
    if not channel_id or not chat_id:
        return None
    old, new = basic_group_id(chat_id), supergroup_id(channel_id)
    remember_migration(old, new)
    return old, new


def learn_chat_migration(update_or_message: Any) -> Optional[tuple[int, int]]:
    """Learn from a Telethon update (``.message``) or a bare service message, on arrival."""
    message = getattr(update_or_message, "message", None)
    if message is None or isinstance(message, str):
        message = update_or_message
    return learn_from_service_message(message)


def delivery_chat_id(chat_id: Any) -> Any:
    """The chat a NEW delivery to ``chat_id`` goes to: the supergroup when the group moved.

    Only deliveries follow. A call naming an existing message (edit, delete, reaction, pin) must
    not use this — that message stayed in the chat it was issued in, and the new chat numbers its
    own messages separately. Those go through ``gateway.telegram_identity.message_chat`` instead.
    """
    if not str(chat_id or "").startswith("-"):
        return chat_id
    return str(migrated_chats().get(str(chat_id), chat_id))


def moved_to(chat_id: Any) -> Optional[str]:
    """The new id when ``chat_id`` is a group that moved, else ``None``."""
    if not str(chat_id or "").startswith("-"):
        return None
    new = migrated_chats().get(str(chat_id))
    return str(new) if new is not None else None


def moved_message_id(message_id: Any, chat_id: Any) -> str:
    """``message_id`` tied to ``chat_id`` when that chat is a supergroup a group moved to.

    Callers copy ids with ``str()`` and may still name the old chat; the tied id keeps the chat the
    message is actually in, so a later edit/delete/reaction reaches it — and only it.
    """
    if message_id is None:
        return ""
    if isinstance(message_id, MovedMessageId):
        return message_id
    if str(chat_id or "").startswith("-") and int(chat_id) in migrated_chats().values():
        return MovedMessageId(message_id, chat_id)
    return str(message_id)


def sent_message_id(msg: Any, chat_id: Any = None) -> str:
    """The id of a message we sent, tied to its chat in a group that moved.

    Accepts a Telethon ``Message`` (``id`` + ``chat_id``/``peer_id``), a raw result dict, or the
    ``message_id``/``chat_id`` shape the retained helper modules pass. ``chat_id`` names the chat
    the caller addressed when the message object does not carry it.
    """
    if isinstance(msg, dict):
        msg = msg.get("result") or msg
        message_id = msg.get("message_id", msg.get("id"))
        chat_id = (msg.get("chat") or {}).get("id", chat_id)
    else:
        message_id = getattr(msg, "message_id", None)
        if message_id is None:
            message_id = getattr(msg, "id", None)
        if chat_id is None:
            chat_id = getattr(msg, "chat_id", None)
        if chat_id is None:
            chat_id = _marked_peer_id(getattr(msg, "peer_id", None))
    return moved_message_id(message_id, chat_id)


def stale_message_refusal(chat_id: Any, message_id: Any) -> dict:
    """``SendResult`` fields for a message-scoped call that cannot follow the group.

    A plain id addressed to the old chat names a message that stayed behind: what it showed does
    not count as shown in the new chat (``chat_moved`` tells the stream consumer to send the whole
    answer there). A tied id (``MovedMessageId``) names its real chat and is never refused here.
    """
    if isinstance(message_id, MovedMessageId):
        return {}
    return {"raw_response": {"chat_moved": True}} if moved_to(chat_id) else {}


def edit_refusal(exc: Exception) -> dict:
    """``SendResult`` fields for a failed edit in a group that moved (see ``stale_message_refusal``)."""
    if getattr(exc, "chat_moved", None) or getattr(exc, "new_chat_id", None):
        return {"raw_response": {"chat_moved": True}}
    return {}
