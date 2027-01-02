"""Inline/reply keyboard note for inbound Telegram messages.

Buttons live in ``reply_markup``, never in the text: without this note
the agent is blind to bot menus, link buttons and callback choices on
the message (and on the replied-to message). Forwarded messages lose
their buttons in Telegram itself, so this fires wherever the payload
still carries them.
"""

from __future__ import annotations

from typing import Any


def _callback_data(raw: Any) -> str:
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "replace")
    else:
        text = str(raw or "")
    text = " ".join(text.split())
    return text[:64] + ("…" if len(text) > 64 else "")


def _button_label(button: Any) -> str:
    text = str(getattr(button, "text", "") or "").strip() or "(button)"
    kind = type(getattr(button, "type", None)).__name__
    btype = getattr(button, "type", None)
    url = str(getattr(btype, "url", "") or "").strip()
    if kind == "InlineButtonTypeUrl" and url:
        label = f"[{text}]({url})"
    elif kind in {"InlineButtonTypeWebView", "ButtonTypeSimpleWebView"} and url:
        label = f"[{text}]({url}) (web app)"
    elif kind == "InlineButtonTypeUrlAuth" and url:
        label = f"[{text}]({url}) (login)"
    elif kind == "InlineButtonTypeCallback":
        data = _callback_data(getattr(btype, "data", b""))
        label = f"{text} (callback: {data})" if data else f"{text} (callback)"
        if getattr(btype, "requires_password", False):
            label += " (password required)"
    elif kind == "InlineButtonTypeCopy":
        label = f'{text} (copy: "{getattr(btype, "copy_text", "")}")'
    elif kind == "InlineButtonTypeSwitchInline":
        query = str(getattr(btype, "query", "") or "")
        label = f'{text} (switch inline: "{query}")' if query else f"{text} (switch inline)"
    elif kind == "InlineButtonTypeUserProfile":
        label = f"[{text}](tg://user?id={getattr(btype, 'user_id', '')})"
    elif kind == "InlineButtonTypeBuy":
        label = f"{text} (buy)"
    elif kind == "InlineButtonTypeGame":
        label = f"{text} (game)"
    elif kind == "InlineButtonTypeDisabled":
        label = f"{text} (disabled)"
    elif kind == "ButtonTypeRequestPhone":
        label = f"{text} (requests phone number)"
    elif kind == "ButtonTypeRequestGeoLocation":
        label = f"{text} (requests location)"
    elif kind == "ButtonTypeRequestPoll":
        label = f"{text} (requests a poll)"
    elif kind in {"ButtonTypeRequestPeer", "InputButtonTypeRequestPeer"}:
        label = f"{text} (requests a chat/user pick)"
    else:
        label = text
    style = getattr(button, "style", None)
    for flag, word in (("bg_primary", "primary"), ("bg_danger", "danger"),
                       ("bg_success", "success")):
        if getattr(style, flag, False):
            label += f" ({word})"
            break
    return label


def buttons_note(message: Any) -> str:
    """``[Buttons: …]`` for one message, "" when it carries no keyboard."""
    markup = getattr(message, "reply_markup", None)
    rows = getattr(markup, "rows", None)
    if not rows:
        return ""
    rendered_rows = []
    for row in rows:
        buttons = getattr(row, "buttons", None) or []
        labels = [_button_label(button) for button in buttons]
        if labels:
            rendered_rows.append(" | ".join(labels))
    if not rendered_rows:
        return ""
    kind = "Reply keyboard" if type(markup).__name__ == "ReplyKeyboardMarkup" else "Buttons"
    return f"[{kind}: " + "; ".join(rendered_rows) + "]"


def append_buttons_notes(messages: list, model_text: str) -> str:
    """Button note(s) under the agent-visible text, deduped for albums."""
    notes: list[str] = []
    for message in messages or []:
        note = buttons_note(message)
        if note and note not in notes:
            notes.append(note)
    if not notes:
        return model_text
    return "\n".join([model_text, *notes]).strip()
