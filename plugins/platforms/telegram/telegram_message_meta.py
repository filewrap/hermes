"""Small leftover facts on inbound Telegram messages.

Channel-post views/forwards/signature, via-bot origin, message
effect, edited stamp, and replies that point into another chat —
each said in one short bracketed line, only when the payload
carries it.
"""

from __future__ import annotations

from typing import Any

from .telegram_forward import _peer_label, _resolve, prepend_forward_notes


def _count(value: Any) -> str:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return ""
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if number >= 1_000:
        return f"{number / 1_000:.1f}k"
    return str(number)


async def message_meta_note(client: Any, message: Any) -> str:
    parts: list[str] = []
    views = _count(getattr(message, "views", None))
    forwards = _count(getattr(message, "forwards", None))
    if views:
        parts.append(f"{views} views")
    if forwards:
        parts.append(f"{forwards} forwards")
    post_author = str(getattr(message, "post_author", "") or "").strip()
    if post_author and not getattr(message, "fwd_from", None):
        parts.append(f'signed "{post_author}"')
    via_bot_id = getattr(message, "via_bot_id", None)
    if via_bot_id:
        entity = await _resolve(client, via_bot_id)
        username = str(getattr(entity, "username", "") or "").strip()
        parts.append(f"via @{username}" if username else f"via bot {via_bot_id}")
    if getattr(message, "effect_id", None):
        parts.append("with message effect")
    edit_date = getattr(message, "edit_date", None)
    if hasattr(edit_date, "strftime"):
        parts.append(f"edited {edit_date.strftime('%d %b %Y')}")
    reply_to = getattr(message, "reply_to", None)
    reply_peer = getattr(reply_to, "reply_to_peer_id", None)
    if reply_peer is not None:
        label = await _peer_label(client, reply_peer)
        parts.append(f"replying to a message in {label}" if label
                     else "replying to a message in another chat")
    if not parts:
        return ""
    return "[" + ", ".join(parts) + "]"


async def append_meta_notes(client: Any, messages: list, model_text: str) -> str:
    notes: list[str] = []
    for message in messages or []:
        note = await message_meta_note(client, message)
        if note and note not in notes:
            notes.append(note)
    if not notes:
        return model_text
    return "\n".join([model_text, *notes]).strip()


async def prepend_inbound_headers(client: Any, messages: list, model_text: str) -> str:
    """Forward-origin header above, meta facts below the text."""
    model_text = await prepend_forward_notes(client, messages, model_text)
    return await append_meta_notes(client, messages, model_text)
