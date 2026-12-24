"""Telegram's documented third-party Mini App init-data verification."""

import base64
import hashlib
import json
import re
import time
from urllib.parse import parse_qsl

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .store import fail


# https://core.telegram.org/bots/webapps#validating-data-for-third-party-use
PRODUCTION_KEY = bytes.fromhex(
    "e7bf03a2fa4602af4580703d88dda5bb59f32ed8b02a56c187fe7d34caed242d"
)
SELECTOR = re.compile(r"[0-9a-f]{32}\Z")


def verify(
    init, bot_id, owner_id, button_selector, *, key=PRODUCTION_KEY, now=time.time
):
    if not isinstance(init, str) or not 1 <= len(init) <= 10000:
        fail()
    pairs = parse_qsl(
        init,
        keep_blank_values=True,
        strict_parsing=True,
        encoding="utf-8",
        errors="strict",
        max_num_fields=30,
    )
    fields = dict(pairs)
    if len(fields) != len(pairs) or any(
        not re.fullmatch(r"[a-zA-Z0-9_]+", k) or re.search(r"[\r\n\x00]", v)
        for k, v in pairs
    ):
        fail()
    signature = fields.get("signature", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{86}(?:==)?", signature):
        fail()
    body = f"{bot_id}:WebAppData\n" + "\n".join(
        f"{k}={v}" for k, v in sorted(fields.items()) if k not in {"signature", "hash"}
    )
    try:
        sig = base64.urlsafe_b64decode(signature.rstrip("=") + "==")
        Ed25519PublicKey.from_public_bytes(key).verify(sig, body.encode("utf-8"))
    except (InvalidSignature, ValueError):
        fail()
    uid = json.loads(fields["user"])
    ts = fields["auth_date"]
    if (
        not isinstance(uid, dict)
        or type(uid.get("id")) is not int
        or str(uid["id"]) != owner_id
        or uid.get("is_bot")
        or not re.fullmatch(r"[0-9]{1,12}", ts)
        or not -10 <= now() - int(ts) <= 120
    ):
        fail()
    direct_selector = fields.get("start_param")
    if button_selector:
        # Native inline WebView has query_id and no direct-link chat claims.
        if direct_selector or fields.get("chat_type") or not fields.get("query_id"):
            fail()
        selector = button_selector
    else:
        # A direct link may be opened from other chats. Reject non-private launch
        # contexts and bind only the authenticated signed start_param, never a GET hint.
        if fields.get("chat_type") not in {"sender", "private"} or not fields.get(
            "chat_instance"
        ):
            fail()
        selector = direct_selector
    if not isinstance(selector, str) or not SELECTOR.fullmatch(selector):
        fail()
    # Canonical signed bytes prevent replays via reordered fields or modified hash.
    return selector, hashlib.sha256(body.encode("utf-8")).digest()
