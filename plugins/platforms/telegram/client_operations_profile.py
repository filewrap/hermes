"""Bot self-profile operations for the Telegram client tool.

Own-profile reads and mutations: name/about/description (``bots.SetBotInfo``)
and the profile photo (``photos.UploadProfilePhoto`` / ``photos.GetUserPhotos`` /
``photos.DeletePhotos``). Kept in its own topic module so the dispatcher in
``client_operations.py`` stays under its complexity cap; the dispatcher calls
these helpers with the operations instance.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

PROFILE_PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png"}
MAX_PROFILE_PHOTO_BYTES = 10 * 1024 * 1024


def validate_bot_profile_update(p: dict[str, Any]) -> dict[str, Any]:
    fields = {k: str(p[k]) for k in ("name", "about", "description") if k in p}
    limits = {"name": 64, "about": 120, "description": 512}
    if not fields or any(len(v) > limits[k] for k, v in fields.items()):
        raise ValueError("Supply bot name (64), about (120), or description (512 characters max)")
    return fields


def validate_bot_profile_photo_set(p: dict[str, Any]) -> dict[str, Any]:
    raw = p.get("file")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("file is required: absolute path to a JPG or PNG image on the host")
    from gateway.platforms.base import validate_media_delivery_path
    safe = validate_media_delivery_path(raw.strip())
    if safe is None:
        raise ValueError("file must be an existing image on the host, outside credential and system paths")
    if Path(safe).suffix.lower() not in PROFILE_PHOTO_EXTENSIONS:
        raise ValueError("file must be a JPG or PNG image")
    if Path(safe).stat().st_size > MAX_PROFILE_PHOTO_BYTES:
        raise ValueError("file must be at most 10 MB")
    return {"file": safe}


def validate_bot_profile_photo_remove(p: dict[str, Any]) -> dict[str, Any]:
    return {}


async def read_bot_profile(ops: Any) -> dict[str, Any]:
    """Name/about/description plus whether a profile photo is set."""
    from telethon import functions, types
    result = await ops.adapter._mtproto_rich_request(functions.bots.GetBotInfoRequest(lang_code=""))
    bot_info = getattr(result, "bot", result)
    photos = await ops.adapter._mtproto_rich_request(
        functions.photos.GetUserPhotosRequest(
            user_id=types.InputUserSelf(), offset=0, max_id=0, limit=1))
    return {"name": getattr(bot_info, "name", None), "about": getattr(bot_info, "about", None),
            "description": getattr(bot_info, "description", None),
            "has_photo": bool(getattr(photos, "photos", []) or [])}


async def execute_bot_profile_update(ops: Any, p: dict[str, Any]) -> dict[str, Any]:
    from telethon import functions
    await ops.adapter._mtproto_rich_request(functions.bots.SetBotInfoRequest(lang_code="", **p))
    return {"updated_fields": sorted(p)}


async def execute_bot_profile_photo_set(ops: Any, p: dict[str, Any]) -> dict[str, Any]:
    from telethon import functions, types
    handle = await ops._client().upload_file(p["file"])
    await ops.adapter._mtproto_rich_request(
        functions.photos.UploadProfilePhotoRequest(bot=types.InputUserSelf(), file=handle))
    return {"photo_set": True}


async def execute_bot_profile_photo_remove(ops: Any, _p: dict[str, Any]) -> dict[str, Any]:
    from telethon import functions, types
    photos = await ops.adapter._mtproto_rich_request(
        functions.photos.GetUserPhotosRequest(
            user_id=types.InputUserSelf(), offset=0, max_id=0, limit=1))
    current = list(getattr(photos, "photos", []) or [])
    if not current:
        return {"removed": False, "photo_set": False}
    photo = current[0]
    await ops.adapter._mtproto_rich_request(
        functions.photos.DeletePhotosRequest(id=[types.InputPhoto(
            id=photo.id, access_hash=photo.access_hash,
            file_reference=getattr(photo, "file_reference", b"") or b"")]))
    return {"removed": True, "photo_set": False}
