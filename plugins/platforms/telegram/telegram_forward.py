"""Forward-origin note for inbound Telegram messages.

A forwarded message's origin lives in ``fwd_from``, never in the text:
without this note the agent cannot tell a forward from an original, nor
where it came from. The note says exactly what the payload carries —
peer type and id always, name/username when the entity resolves, and
plainly "hidden" when Telegram's privacy settings removed the sender
(``from_id`` absent, only a name string left, or nothing at all).
"""

from __future__ import annotations

import asyncio
from typing import Any


def _peer_kind(peer: Any) -> tuple[str, Any]:
    """(kind, raw id) for a TL peer: user / channel / group."""
    name = type(peer).__name__
    if name == "PeerUser":
        return "user", getattr(peer, "user_id", None)
    if name == "PeerChannel":
        return "channel", getattr(peer, "channel_id", None)
    if name == "PeerChat":
        return "group", getattr(peer, "chat_id", None)
    return "", None


def _marked_id(kind: str, raw_id: Any) -> str:
    if raw_id is None:
        return ""
    if kind == "channel":
        return f"-100{raw_id}"
    if kind == "group":
        return f"-{raw_id}"
    return str(raw_id)


def _entity_label(kind: str, entity: Any) -> str:
    """Human label for a resolved origin entity."""
    if entity is None:
        return ""
    title = str(getattr(entity, "title", "") or "").strip()
    username = str(getattr(entity, "username", "") or "").strip().lstrip("@")
    if kind == "user":
        name = " ".join(part for part in (
            str(getattr(entity, "first_name", "") or "").strip(),
            str(getattr(entity, "last_name", "") or "").strip()) if part)
        label = name or (f"@{username}" if username else "")
        if username and name:
            label = f"{name} (@{username})"
        if getattr(entity, "bot", False):
            label = f"bot {label}".strip()
        return label
    if getattr(entity, "megagroup", False) or getattr(entity, "gigagroup", False):
        kind = "supergroup"
    label = f'{kind} "{title}"' if title else kind
    if username:
        label += f" (@{username})"
    return label


async def _resolve(client: Any, peer: Any) -> Any:
    if client is None or peer is None:
        return None
    try:
        return await asyncio.wait_for(client.get_entity(peer), timeout=3)
    except Exception:  # health: allow BLE001 -- unresolvable origin falls back to type+id
        return None


async def _peer_label(client: Any, peer: Any) -> str:
    kind, raw_id = _peer_kind(peer)
    if not kind:
        return ""
    entity = await _resolve(client, peer)
    label = _entity_label(kind, entity)
    if label:
        return label
    return f"{kind} {_marked_id(kind, raw_id)}".strip()


def _date_label(value: Any) -> str:
    return value.strftime("%d %b %Y") if hasattr(value, "strftime") else ""


async def forward_origin_note(client: Any, message: Any) -> str:
    """``[Forwarded from …]`` for one message, "" when it is not a forward."""
    fwd = getattr(message, "fwd_from", None)
    if fwd is None:
        return ""
    parts: list[str] = []
    saved_peer = getattr(fwd, "saved_from_peer", None)
    if saved_peer is not None:
        saved_label = await _peer_label(client, saved_peer)
        saved_id = getattr(fwd, "saved_from_msg_id", None)
        origin = saved_label or "another chat"
        if saved_id:
            origin += f", message {saved_id}"
        parts.append(f"Forwarded from Saved Messages, originally from {origin}")
    else:
        from_id = getattr(fwd, "from_id", None)
        from_name = str(getattr(fwd, "from_name", "") or "").strip()
        if from_id is not None:
            label = await _peer_label(client, from_id)
            parts.append(f"Forwarded from {label}" if label else "Forwarded")
        elif from_name:
            parts.append(f'Forwarded from a hidden sender "{from_name}"')
        else:
            parts.append("Forwarded — origin hidden by Telegram")
    channel_post = getattr(fwd, "channel_post", None)
    if channel_post:
        parts.append(f"post {channel_post}")
    post_author = str(getattr(fwd, "post_author", "") or "").strip()
    if post_author:
        parts.append(f'signed "{post_author}"')
    date = _date_label(getattr(fwd, "date", None))
    if date:
        parts.append(date)
    if getattr(fwd, "imported", False):
        parts.append("imported chat history")
    psa = str(getattr(fwd, "psa_type", "") or "").strip()
    if psa:
        parts.append(f"public service announcement: {psa}")
    return "[" + ", ".join(parts) + "]"


async def prepend_forward_notes(client: Any, messages: list, model_text: str) -> str:
    """Forward-origin header(s) above the agent-visible text, deduped for
    albums forwarded together."""
    notes: list[str] = []
    for message in messages or []:
        note = await forward_origin_note(client, message)
        if note and note not in notes:
            notes.append(note)
    if not notes:
        return model_text
    return "\n".join([*notes, model_text]).strip()
