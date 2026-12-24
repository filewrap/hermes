"""Standalone Vault sidecar on a distinct Unix identity with a TLS-only Mini App."""

import argparse
import asyncio
import html
import json
import logging
import os
import re
import secrets
import signal
import socket
import ssl
import stat
import struct
import time
from pathlib import Path

from aiohttp import web

from .broker import Broker
from .store import Store, VaultError, fail, initialize
from .telegram_auth import PRODUCTION_KEY, SELECTOR, verify


COOKIE = "__Host-hermes-vault"


def peer_uid(request):
    sock = request.transport.get_extra_info("socket")
    return struct.unpack(
        "3i",
        sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")),
    )[1]


def applications(broker, *, gateway_uid, owner_id, bot_id, telegram_key=PRODUCTION_KEY):
    if not all(re.fullmatch(r"[1-9][0-9]*", v) for v in (owner_id, bot_id)):
        fail()

    @web.middleware
    async def errors(request, handler):
        try:
            return await handler(request)
        except (
            ValueError,
            TypeError,
            KeyError,
            VaultError,
            UnicodeError,
            web.HTTPException,
        ):
            return web.Response(
                status=400,
                text="Vault request unavailable. Ask for a fresh private Vault action.",
            )
        except Exception:
            return web.Response(status=503, text="Vault unavailable.")

    async def control(request):
        if (
            peer_uid(request) != gateway_uid
            or request.query
            or request.content_type != "application/json"
        ):
            fail()
        data = await request.json()
        if (
            not isinstance(data, dict)
            or set(data) != {"actor", "bot", "action", "intent"}
            or data["actor"] != owner_id
            or data["bot"] != bot_id
            or not isinstance(data["action"], dict)
            or data["action"].get("op") != data["intent"]
        ):
            fail()
        return web.json_response(
            await broker.dispatch(data["action"]), headers={"Cache-Control": "no-store"}
        )

    rpc = web.Application(middlewares=[errors], client_max_size=8192)
    rpc.router.add_post("/command", control)
    attempts = []

    @web.middleware
    async def browser(request, handler):
        if "https://" + request.host != broker.origin:
            fail()
        if request.method == "POST":
            origin = request.headers.get("Origin")
            local = origin == broker.origin or (
                origin == "null"
                and request.headers.get("Sec-Fetch-Site") == "same-origin"
            )
            if not local or request.query:
                return web.Response(
                    status=403, text="Vault requires same-origin HTTPS."
                )
        if request.method == "POST" and request.path == "/mini-app/login":
            now = time.monotonic()
            attempts[:] = [t for t in attempts if t > now - 60]
            if len(attempts) >= 120:
                return web.Response(status=429, text="Please wait a minute.")
            attempts.append(now)
        return await handler(request)

    async def headers(request, response):
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Pragma": "no-cache",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Strict-Transport-Security": "max-age=31536000",
                "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
            }
        )
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )

    def page(title, body, js=""):
        nonce = secrets.token_urlsafe(18)
        doc = (
            '<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
            "<title>"
            + html.escape(title)
            + ' · Vault</title><style nonce="'
            + nonce
            + '">'
            ":root{color-scheme:light dark;font:17px system-ui}body{margin:max(10vh,env(safe-area-inset-top)) auto;"
            "padding:0 max(1.25rem,env(safe-area-inset-right)) 1rem max(1.25rem,env(safe-area-inset-left));max-width:32rem}"
            "small{letter-spacing:.14em}input,button{font:inherit;padding:.6rem;max-width:100%;margin:.4rem 0}"
            "code{overflow-wrap:anywhere}</style><small>VAULT</small><h1>"
            + html.escape(title)
            + "</h1>"
            + body
            + ('<script nonce="' + nonce + '">' + js + "</script>" if js else "")
            + "</html>"
        )
        policy = (
            "default-src 'none'; style-src 'nonce-"
            + nonce
            + "'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        if js:
            policy += "; script-src 'nonce-" + nonce + "'; connect-src 'self'"
        return web.Response(
            text=doc,
            content_type="text/html",
            headers={"Content-Security-Policy": policy},
        )

    def field(k, v):
        return (
            '<input type="hidden" name="'
            + k
            + '" value="'
            + html.escape(str(v), quote=True)
            + '">'
        )

    async def bootstrap(request):
        ident = request.match_info.get("ident", "")
        if ident and not SELECTOR.fullmatch(ident):
            fail()
        # Only public Telegram launch parameters are processed here. No SDK,
        # remote script, WebView data bridge, clipboard, or form with a secret.
        prefix = json.dumps(ident)
        return page(
            "Vault",
            '<p id="status">Opening your authenticated Telegram Vault…</p>',
            "const init=new URLSearchParams(location.hash.slice(1)).get('tgWebAppData');"
            "history.replaceState(null,'',location.pathname);"
            "if(!init){document.getElementById('status').textContent='Open Vault from the private Hermes Telegram card.';}"
            "else fetch('/mini-app/login',{method:'POST',credentials:'same-origin',"
            "headers:{'Content-Type':'application/json'},body:JSON.stringify({init,button:"
            + prefix
            + "})})"
            ".then(r=>{if(!r.ok)throw Error(); location.replace('/owner/');})"
            ".catch(()=>{document.getElementById('status').textContent='Vault could not verify your Telegram launch. Ask for a new Vault card.';});",
        )

    async def login(request):
        if request.content_type != "application/json":
            fail()
        data = await request.json()
        if (
            not isinstance(data, dict)
            or set(data) != {"init", "button"}
            or not isinstance(data["button"], str)
        ):
            fail()
        ident, replay = verify(
            data["init"], bot_id, owner_id, data["button"], key=telegram_key
        )
        sid = broker.store.mini_login(ident, replay)
        response = web.Response(status=204)
        response.set_cookie(
            COOKIE,
            sid,
            secure=True,
            httponly=True,
            samesite="Strict",
            path="/",
            max_age=600,
        )
        return response

    async def owner_page(request):
        if request.query:
            fail()
        sid = request.cookies.get(COOKIE, "")
        if request.method == "GET":
            result = broker.store.mini_request(sid)
            op = result["op"]
            if op == "open":
                rows = broker.store.meta()
                body = (
                    "<ul>"
                    + "".join(
                        "<li>"
                        + html.escape(r["name"])
                        + " · "
                        + html.escape(r["kind"])
                        + "</li>"
                        for r in rows
                    )
                    + "</ul>"
                    if rows
                    else "<p>No items yet.</p>"
                )
                return page(
                    "Your Vault",
                    body
                    + "<p>Ask Hermes in your private chat to add, use or rotate an item. Never paste values there.</p>",
                )
            title = {
                "fill": "Add secret",
                "approve": "Review credential use",
                "rotate": "Rotate local value",
                "copy": "One-time copy",
            }[op]
            body = (
                "<p>Item: <strong>"
                + html.escape(result["name"])
                + "</strong> ("
                + html.escape(result["kind"])
                + ")</p>"
            )
            form = '<form method="post" autocomplete="off">' + field(
                "csrf", result["csrf"]
            )
            if op == "fill":
                form += '<label>Value <input name="value" type="password" required maxlength="4096" autocomplete="new-password"></label><br>'
                choices = [("fill", "Store in Vault")]
            elif op == "approve":
                body += (
                    "<p>Consumer: "
                    + html.escape(result["route"].split(":")[0])
                    + "<br>Site: <code>"
                    + html.escape(result["origin"])
                    + "</code><br>Action: "
                    + html.escape(result["purpose"])
                    + "</p>"
                )
                choices = [("once", "Allow once")]
            elif op == "rotate":
                body += "<p>Changes only the local Vault value. It does not change the password on the external service.</p>"
                choices = [("rotate", "Generate and replace local value")]
            else:
                body += "<p>Shown once here. Never sent to chat.</p>"
                choices = [("copy", "Show once")]
            for key, label in choices + [("deny", "Deny")]:
                form += (
                    '<button name="choice" value="' + key + '">' + label + "</button> "
                )
            return page(title, body + form + "</form>")
        if request.content_type != "application/x-www-form-urlencoded":
            fail()
        data = await request.post()
        if not {"choice", "csrf"} <= set(data) <= {"choice", "csrf", "value"} or any(
            len(data.getall(k)) != 1 for k in data
        ):
            fail()
        result = broker.store.mini_request(
            sid, data["choice"], data["csrf"], data.get("value")
        )
        if "claim" in result:
            result = await broker.consume(result["claim"])
        if "copy_pending" in result:
            # Stay in the authenticated Mini App; response has no copy token.
            return web.Response(status=303, headers={"Location": "/owner/"})
        if "owner_value" in result:
            return page(
                "One-time value",
                '<label>Copy now <input readonly autocomplete="off" value="'
                + html.escape(result["owner_value"], quote=True)
                + '"></label>',
            )
        return page("Vault receipt", "<p>" + html.escape(result["status"]) + "</p>")

    ui = web.Application(middlewares=[errors, browser], client_max_size=32768)
    ui.on_response_prepare.append(headers)
    ui.router.add_get("/mini-app", bootstrap, allow_head=False)
    ui.router.add_get("/mini-app/{ident}", bootstrap, allow_head=False)
    ui.router.add_post("/mini-app/login", login)
    ui.router.add_get("/owner/", owner_page, allow_head=False)
    ui.router.add_post("/owner/", owner_page)
    return rpc, ui


async def serve(cfg):
    if cfg.get("isolated_gateway_confirmed") is not True:
        raise VaultError(
            "An isolated gateway socket inaccessible to model tools is required."
        )
    if (
        type(cfg["gateway_uid"]) is not int
        or type(cfg["gateway_gid"]) is not int
        or min(cfg["gateway_uid"], cfg["gateway_gid"]) <= 0
        or os.geteuid() in {0, cfg["gateway_uid"]}
    ):
        raise VaultError("Run Vault and gateway under distinct non-root identities.")
    broker = Broker(Store(cfg["data_dir"]), cfg["origin"], cfg["consumers"])
    rpc, ui = applications(
        broker,
        gateway_uid=cfg["gateway_uid"],
        owner_id=cfg["telegram_owner_id"],
        bot_id=cfg["telegram_bot_id"],
    )
    path = Path(cfg["socket"])
    parent = path.parent.lstat()
    if (
        not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != os.geteuid()
        or stat.S_IMODE(parent.st_mode) not in {0o710, 0o750}
        or parent.st_gid != cfg["gateway_gid"]
    ):
        raise VaultError("Unsafe socket directory.")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(cfg["server_cert"], cfg["server_key"])
    rr = web.AppRunner(rpc, access_log=None)
    ur = web.AppRunner(ui, access_log=None)
    try:
        await rr.setup()
        await ur.setup()
        await web.UnixSite(rr, str(path)).start()
        os.chown(path, -1, cfg["gateway_gid"])
        os.chmod(path, 0o660)
        await web.TCPSite(
            ur, host=cfg["listen_host"], port=cfg["listen_port"], ssl_context=tls
        ).start()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await stop.wait()
    finally:
        await rr.cleanup()
        await ur.cleanup()


def main():
    os.umask(0o077)
    for channel in ("aiohttp", "asyncio"):
        log = logging.getLogger(channel)
        log.handlers[:] = [logging.NullHandler()]
        log.propagate = False
    p = argparse.ArgumentParser(description="Vault (separate identity)")
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("init").add_argument("directory")
    sub.add_parser("serve").add_argument("config")
    a = p.parse_args()
    if a.action == "init":
        initialize(a.directory)
    else:
        config = Path(a.config)
        mode = config.lstat()
        if (
            not stat.S_ISREG(mode.st_mode)
            or mode.st_uid not in (0, os.geteuid())
            or mode.st_mode & 0o022
        ):
            raise SystemExit("Use an owner-controlled Vault configuration.")
        try:
            asyncio.run(serve(json.loads(config.read_text(encoding="utf-8"))))
        except (OSError, ValueError, KeyError, VaultError):
            raise SystemExit(
                "Vault could not start; check owner-only configuration."
            ) from None


if __name__ == "__main__":
    main()
