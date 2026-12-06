"""Change the bot's own Telegram profile: name, about, description, photo.

A dedicated tool for the one thing the generic Telegram operations tool buries:
the bot's own profile. It can only ever touch the bot's own profile — there is
no peer or target parameter — and it reuses the trusted session route of the
Telegram operations tool, so the same actor, topic, profile and transport
checks apply.
"""
from __future__ import annotations

import json
from typing import Any

from tools.registry import registry, tool_error
from tools.telegram_client_tool import telegram_client

BOT_PROFILE_SCHEMA = {
    "name": "bot_profile",
    "description": (
        "Change your own Telegram profile: name, about, description and photo. "
        "Use action=get to see what is currently set, update to change name, about or description, "
        "set_photo to replace your profile photo with a JPG or PNG image already "
        "on the host, and remove_photo to delete your current photo. This only "
        "ever changes your own profile."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["get", "update", "set_photo", "remove_photo"],
                "description": "What to do with your own profile.",
            },
            "name": {"type": "string", "description": "New display name, at most 64 characters."},
            "about": {"type": "string", "description": "New short about line, at most 120 characters."},
            "description": {"type": "string", "description": "New profile description, at most 512 characters."},
            "file": {"type": "string", "description": "Absolute path to a JPG or PNG image already on the host, at most 10 MB."},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}

_ACTION_TO_OPERATION = {
    "get": "bot_profile",
    "update": "bot_profile_update",
    "set_photo": "bot_profile_photo_set",
    "remove_photo": "bot_profile_photo_remove",
}


def bot_profile(args: dict[str, Any], **kwargs: Any) -> str:
    """Map the dedicated profile call onto the Telegram operations tool."""
    action = str(args.get("action") or "").strip()
    if action not in _ACTION_TO_OPERATION:
        return tool_error("action must be one of get, update, set_photo, remove_photo.")
    params: dict[str, Any] = {}
    if action == "update":
        params = {k: args[k] for k in ("name", "about", "description") if args.get(k)}
        if not params:
            return tool_error("update needs at least one of name, about, description.")
    elif action == "set_photo":
        if not str(args.get("file") or "").strip():
            return tool_error("set_photo needs file: the absolute path to a JPG or PNG image on the host.")
        params = {"file": str(args["file"]).strip()}
    return telegram_client({"action": _ACTION_TO_OPERATION[action], "params": params}, **kwargs)


registry.register(name="bot_profile", toolset="telegram_admin", schema=BOT_PROFILE_SCHEMA,
                  handler=bot_profile)
