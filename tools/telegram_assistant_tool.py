"""Assistant-account Telegram tools: press buttons, read chats, start bots.

These run on the saved *user* (assistant) account session — the same
session Live Voice uses — never on the gateway bot session. Pressing an
inline callback button is a user-account operation
(``telethon.tl.functions.messages.GetBotCallbackAnswerRequest``,
installed Telethon layer 237); a bot account
cannot press its own buttons.

Gating (owner design 2026-12-27): the tools are deferred (toolset is
neither core nor a direct surface, so tool_search carries them) and
``check_fn`` admits them only when the assistant account is activated:
a saved session (string or file) plus TELEGRAM_API_ID/API_HASH present.
Until then they do not appear in any request. The handler re-checks
activation and authorization before acting.
"""
from __future__ import annotations

import json
from typing import Any

from tools.registry import registry


def assistant_activation() -> dict[str, Any]:
    """Full activation state, so Hermes can know exactly what is missing."""
    try:
        from plugins.platforms.telegram.live_voice import manager as lv

        cfg = lv._config()
        has_string = bool(lv.session_string(cfg))
        path = lv.session_path(lv.global_home(), cfg)
        has_file = path.exists() or path.with_suffix(".session").exists()
        api_id = (lv._global_secret("TELEGRAM_API_ID") or "").strip()
        api_hash = (lv._global_secret("TELEGRAM_API_HASH") or "").strip()
    except Exception as exc:  # config unreadable == not activated
        return {"activated": False, "reason": f"config unreadable: {exc}"}
    missing = []
    if not (has_string or has_file):
        missing.append("assistant session (TELEGRAM_ASSISTANT_SESSION_STRING "
                       "or voice/assistant.session)")
    if not api_id.isdigit():
        missing.append("TELEGRAM_API_ID")
    if not api_hash:
        missing.append("TELEGRAM_API_HASH")
    return {
        "activated": not missing,
        "session_source": "string" if has_string else ("file" if has_file else None),
        "missing": missing,
    }


def _check() -> bool:
    return bool(assistant_activation()["activated"])


async def _client() -> Any:
    from plugins.platforms.telegram.live_voice import manager as lv
    from plugins.platforms.telegram.port80 import install_if_enabled

    cfg = lv._config()
    string = lv.session_string(cfg)
    path = lv.session_path(lv.global_home(), cfg)
    api_id = (lv._global_secret("TELEGRAM_API_ID") or "").strip()
    api_hash = (lv._global_secret("TELEGRAM_API_HASH") or "").strip()
    install_if_enabled()
    from telethon import TelegramClient

    if string:
        from telethon.sessions import StringSession

        client = TelegramClient(StringSession(string), int(api_id), api_hash)
    else:
        client = TelegramClient(str(path.with_suffix("")), int(api_id), api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError(
            "Assistant session is not authorized. Re-save a logged-in user "
            "session; button tools stay unavailable until then.")
    return client


def _buttons(message: Any) -> list[dict[str, Any]]:
    out = []
    for row in (getattr(message, "buttons", None) or []):
        for btn in row:
            raw = getattr(btn, "data", None)
            out.append({
                "text": getattr(btn, "text", ""),
                "data": (raw.decode("utf-8", "replace") if raw else None),
                "url": getattr(btn, "url", None),
                "_data_bytes": raw,
            })
    return out


async def _press(args: dict[str, Any]) -> dict[str, Any]:
    from telethon.tl.functions.messages import GetBotCallbackAnswerRequest

    client = await _client()
    try:
        entity = await client.get_entity(args["chat"])
        message = await client.get_messages(entity, ids=int(args["message_id"]))
        if message is None:
            return {"error": "message not found in that chat"}
        buttons = _buttons(message)
        wanted_text = (args.get("button_text") or "").strip()
        wanted_data = args.get("button_data")
        index = args.get("button_index")
        chosen = None
        for i, btn in enumerate(buttons):
            if index is not None and i == int(index):
                chosen = btn
            elif wanted_text and btn["text"] == wanted_text:
                chosen = btn
            elif wanted_data is not None and btn["data"] == wanted_data:
                chosen = btn
        if chosen is None:
            return {"error": "no matching button",
                    "buttons": [{k: v for k, v in b.items()
                                 if not k.startswith("_")} for b in buttons]}
        if chosen["url"] and not chosen["data"]:
            # URL button: opening is the caller's choice, never automatic.
            return {"ok": True, "kind": "url", "url": chosen["url"],
                    "opened": False,
                    "note": "URL button not opened; open it only if asked."}
        if not chosen["_data_bytes"]:
            return {"error": "button has no callback data; only "
                             "InlineButtonTypeCallback buttons can be pressed",
                    "button": chosen["text"]}
        answer = await client(GetBotCallbackAnswerRequest(
            peer=entity, msg_id=int(args["message_id"]),
            data=chosen["_data_bytes"]))
        return {
            "ok": True, "kind": "callback", "button": chosen["text"],
            "alert": bool(getattr(answer, "alert", False)),
            "message": getattr(answer, "message", None),
            "url": getattr(answer, "url", None),
        }
    finally:
        await client.disconnect()


async def _read(args: dict[str, Any]) -> dict[str, Any]:
    client = await _client()
    try:
        entity = await client.get_entity(args["chat"])
        limit = max(1, min(int(args.get("limit") or 20), 100))
        rows = []
        async for msg in client.iter_messages(entity, limit=limit):
            rows.append({
                "id": msg.id,
                "date": msg.date.isoformat() if msg.date else None,
                "sender_id": msg.sender_id,
                "text": (msg.message or "")[:2000],
                "buttons": [{k: v for k, v in b.items() if not k.startswith("_")} for b in _buttons(msg)],
            })
        return {"ok": True, "messages": rows}
    finally:
        await client.disconnect()


async def _start(args: dict[str, Any]) -> dict[str, Any]:
    client = await _client()
    try:
        entity = await client.get_entity(args["chat"])
        text = (args.get("text") or "/start").strip() or "/start"
        sent = await client.send_message(entity, text)
        return {"ok": True, "sent_message_id": sent.id, "text": text}
    finally:
        await client.disconnect()


def _run(coro_fn: Any, args: dict[str, Any]) -> str:
    state = assistant_activation()
    if not state["activated"]:
        return json.dumps({"error": "assistant account not activated",
                           "missing": state["missing"]})
    from model_tools import _run_async

    try:
        return json.dumps(_run_async(coro_fn(args)), ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


PRESS_SCHEMA = {
    "name": "assistant_press_button",
    "description": (
        "Press an inline button on a Telegram message using the assistant "
        "user account. Identify the button by exact text, callback data, or "
        "index (use assistant_read_chat first to see buttons). URL buttons "
        "are never opened automatically; their URL is returned."),
    "parameters": {"type": "object", "properties": {
        "chat": {"type": "string", "description": "Chat username, id, or link the assistant account can see."},
        "message_id": {"type": "integer"},
        "button_text": {"type": "string"},
        "button_data": {"type": "string"},
        "button_index": {"type": "integer"},
    }, "required": ["chat", "message_id"]},
}
READ_SCHEMA = {
    "name": "assistant_read_chat",
    "description": (
        "Read recent messages from a Telegram chat as the assistant account. "
        "Includes each message's inline buttons (text, data, url)."),
    "parameters": {"type": "object", "properties": {
        "chat": {"type": "string"},
        "limit": {"type": "integer", "description": "1-100, default 20."},
    }, "required": ["chat"]},
}
START_SCHEMA = {
    "name": "assistant_start_chat",
    "description": (
        "Send /start (or a given text) as the assistant user account. "
        "Targets a bot/chat, to start or run it."),
    "parameters": {"type": "object", "properties": {
        "chat": {"type": "string"},
        "text": {"type": "string", "description": "Default /start."},
    }, "required": ["chat"]},
}

registry.register(name="assistant_press_button", toolset="telegram_assistant",
                  schema=PRESS_SCHEMA, check_fn=_check,
                  handler=lambda args, **_kw: _run(_press, args))
registry.register(name="assistant_read_chat", toolset="telegram_assistant",
                  schema=READ_SCHEMA, check_fn=_check,
                  handler=lambda args, **_kw: _run(_read, args))
registry.register(name="assistant_start_chat", toolset="telegram_assistant",
                  schema=START_SCHEMA, check_fn=_check,
                  handler=lambda args, **_kw: _run(_start, args))
