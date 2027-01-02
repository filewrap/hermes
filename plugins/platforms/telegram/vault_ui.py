"""Gateway transport for a private out-of-band Vault Mini App card."""

import re
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp


def owner(adapter, source):
    actor = str(getattr(source, "user_id", "") or "")
    platform = getattr(source, "platform", None)
    if (
        getattr(platform, "value", platform) != "telegram"
        or getattr(source, "chat_type", "") not in {"dm", "private", "direct"}
        or actor != str(getattr(source, "chat_id", ""))
        or not re.fullmatch(r"[1-9][0-9]*", actor)
        or getattr(source, "is_bot", False)
        or getattr(source, "profile_route_rejected", False)
    ):
        return False
    try:
        return (
            adapter._authorized(source) is True
            and adapter._is_owner_user(actor, source) is True
        )
    except Exception:
        return False


def configuration(adapter, source):
    try:
        from agent.secret_scope import serves_routed_profile
        from hermes_constants import get_hermes_home
        from plugins.hermes_vault.client import configured

        env = configured()
        path = env["HERMES_VAULT_SOCKET"]
        origin = env["HERMES_VAULT_ORIGIN"]
        short = env["HERMES_VAULT_APP_NAME"]
        profile = Path(env["HERMES_VAULT_PROFILE_HOME"])
        actual = Path(adapter._settings_home(source) or get_hermes_home())
        bot_id = str(adapter._bot_id)
        username = str(adapter._bot_username or "").lstrip("@")
        u = urlsplit(origin)
        if (
            not owner(adapter, source)
            or env["HERMES_VAULT_OWNER_ID"] != str(source.user_id)
            or env["HERMES_VAULT_BOT_ID"] != bot_id
            or serves_routed_profile()
            or not path.startswith("/")
            or not profile.is_absolute()
            or actual.resolve(True) != profile.resolve(True)
            or not re.fullmatch(r"[1-9][0-9]*", bot_id)
            or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username)
            or not re.fullmatch(r"[A-Za-z0-9_]{3,30}", short)
            or u.scheme != "https"
            or not re.fullmatch(r"[a-z0-9.-]+(?::[0-9]+)?", u.netloc)
            or origin != "https://" + u.netloc
        ):
            return None
        return path, origin, short, username, bot_id
    except Exception:
        return None


async def call(config, actor, action, expected_action=None):
    path, origin, short, username, bot = config
    async with aiohttp.ClientSession(
        connector=aiohttp.UnixConnector(path=path),
        trust_env=False,
        timeout=aiohttp.ClientTimeout(total=10),
    ) as client:
        async with client.post(
            "http://localhost/command",
            allow_redirects=False,
            json={
                "actor": actor,
                "bot": bot,
                "action": action,
                "intent": expected_action,
            },
        ) as response:
            if response.status != 200:
                return {"status": "unavailable"}
            return await response.json()


def native_request(peer, config, selector, message_id, thread_id=None):
    from telethon.tl import functions, types

    _, origin, short, username, _ = config
    if not re.fullmatch(r"[0-9a-f]{32}", selector):
        raise ValueError("Invalid Vault request.")
    dest = f"{origin}/mini-app/{selector}"
    deep = f"https://t.me/{username}/{short}?startapp={selector}"
    paragraph = "Continue securely in Vault."
    # Hermes pins Telethon layer 237: the old keyboardButtonWebView is
    # represented by KeyboardInlineButton + InlineButtonTypeWebView.
    markup = types.ReplyInlineMarkup(
        rows=[
            types.KeyboardInlineButtonRow(
                buttons=[
                    types.KeyboardInlineButton(
                        text="Open Vault", type=types.InlineButtonTypeWebView(url=dest)
                    )
                ]
            )
        ]
    )
    kwargs = {
        "peer": peer,
        "message": paragraph,
        "reply_markup": markup,
        "no_webpage": True,
        "noforwards": True,
        "entities": [types.MessageEntityTextUrl(offset=21, length=5, url=deep)],
    }
    if message_id:
        kwargs["reply_to"] = types.InputReplyToMessage(
            reply_to_msg_id=int(message_id),
            top_msg_id=int(thread_id) if thread_id else None,
        )
    return functions.messages.SendMessageRequest(**kwargs)


async def deliver(adapter, source, config, selector, message_id):
    if configuration(adapter, source) != config:
        return "unavailable"
    try:
        peer = await adapter._input_peer_for(str(source.chat_id))
        request = native_request(
            peer, config, selector, message_id, getattr(source, "thread_id", None)
        )
        await adapter._client(request)
    except Exception:
        # Do not log payload, link, or Telegram error text. No blind resend.
        return "delivery uncertain"
    return "opened in chat"
