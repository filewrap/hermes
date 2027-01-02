"""Standalone Vault sidecar on a distinct Unix identity with a TLS-only Mini App."""

import argparse
import asyncio
import html
import json
import logging
import os
import pwd
import re
import secrets
import signal
import socket
import ssl
import stat
import sys
import struct
import time
from pathlib import Path

from aiohttp import web

from .broker import Broker, MediatedBroker
from .store import SESSION_TTL, Store, VaultError, fail, initialize
from .telegram_auth import PRODUCTION_KEY, SELECTOR, verify


COOKIE = "__Host-hermes-vault"


def peer_uid(request):
    sock = request.transport.get_extra_info("socket")
    return struct.unpack(
        "3i",
        sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")),
    )[1]


def applications(broker, *, gateway_uid, owner_id, bot_id,
                 telegram_key=PRODUCTION_KEY, behind_tls_proxy=False):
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

    rpc = web.Application(middlewares=[errors], client_max_size=65536)
    rpc.router.add_post("/command", control)
    attempts = []

    @web.middleware
    async def browser(request, handler):
        canonical_host = broker.origin.removeprefix("https://")
        if behind_tls_proxy:
            # TLS terminates at the host proxy (Instabox): it may rewrite
            # Host to loopback. Accept only canonical host, or loopback
            # host with an explicit forwarded-HTTPS assertion. The
            # sidecar itself binds loopback only in this mode.
            loopback = request.host.split(":")[0] in {
                "127.0.0.1", "localhost", "::1"}
            forwarded_https = request.headers.get(
                "X-Forwarded-Proto", "").split(",")[0].strip() == "https"
            forwarded_host = request.headers.get(
                "X-Forwarded-Host", "").split(",")[0].strip()
            if not (
                request.host == canonical_host
                or (loopback and forwarded_https
                    and forwarded_host in {"", canonical_host})
            ):
                fail()
        elif "https://" + request.host != broker.origin:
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
            max_age=SESSION_TTL,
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
                choices = [("once", "Allow once"), ("repeat", "Allow this site/program")]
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
            claim = result["claim"]
            result = await broker.consume(claim)
            if len(claim) > 6:
                broker.store.put_pending("result:" + claim[6], result)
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
    broker = MediatedBroker(Store(cfg["data_dir"]), cfg["origin"], cfg.get("consumers", {}), cfg.get("programs", {}), allow_private=cfg.get("allow_private_hosts", ()), exec_user=cfg.get("exec_user"), allow_same_uid_exec=cfg.get("allow_same_uid_exec", False))
    behind_tls_proxy = cfg.get("behind_tls_proxy") is True
    if behind_tls_proxy and cfg.get("listen_host") not in {
            "127.0.0.1", "::1", "localhost"}:
        raise VaultError("TLS-proxy mode must listen on loopback only.")
    rpc, ui = applications(
        broker,
        gateway_uid=cfg["gateway_uid"],
        owner_id=cfg["telegram_owner_id"],
        bot_id=cfg["telegram_bot_id"],
        behind_tls_proxy=behind_tls_proxy,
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
    tls = None
    if not behind_tls_proxy:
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


def _user_for_uid(uid):
    try:
        return pwd.getpwuid(int(uid)).pw_name
    except (KeyError, TypeError, ValueError):
        return None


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
    prov = sub.add_parser("provision")
    for flag in ("origin", "owner-id", "bot-id"):
        prov.add_argument("--" + flag, required=True)
    prov.add_argument("--gateway-user", default=None)
    prov.add_argument("--vault-user", default="hermes-vault")
    prov.add_argument("--exec-user", default="hermes-vault-exec")
    prov.add_argument("--base", default="/")
    prov.add_argument("--repo", default=os.getcwd())
    prov.add_argument("--python", default=sys.executable)
    prov.add_argument("--app-name", default="vault")
    prov.add_argument("--hermes-home",
                      default=os.environ.get("HERMES_HOME") or None,
                      help="gateway profile home; inferred from gateway "
                           "user when omitted")
    prov.add_argument("--behind-tls-proxy", action="store_true",
                      help="TLS terminates at host proxy; sidecar loopback HTTP")
    prov.add_argument("--listen-host", default=None)
    prov.add_argument("--listen-port", type=int, default=None)
    prov.add_argument("--gateway-service", default=None)
    prov.add_argument("--no-restart-gateway", action="store_true")
    prov.add_argument("--no-manage-system", action="store_true")
    prov.add_argument("--units-to", default=None)
    doc = sub.add_parser("doctor")
    for flag in ("origin", "owner-id", "bot-id", "gateway-user", "vault-user",
                 "exec-user", "app-name", "gateway-service"):
        doc.add_argument("--" + flag, default=None)
    doc.add_argument("--base", default="/")
    doc.add_argument("--repo", default=os.getcwd())
    doc.add_argument("--python", default=sys.executable)
    doc.add_argument("--hermes-home",
                     default=os.environ.get("HERMES_HOME") or None)
    doc.add_argument("--behind-tls-proxy", action="store_true")
    doc.add_argument("--listen-host", default=None)
    doc.add_argument("--listen-port", type=int, default=None)
    a = p.parse_args()
    if a.action in ("provision", "doctor"):
        from .provision import apply_plan, doctor, existing_values, provision_plan

        existing = existing_values(a.base, a.hermes_home)
        origin = a.origin or existing.get("origin")
        owner_id = a.owner_id or existing.get("owner_id")
        bot_id = a.bot_id or existing.get("bot_id")
        if not origin or not owner_id or not bot_id:
            raise SystemExit(
                "Vault is not provisioned yet: run provision with "
                "--origin --owner-id --bot-id once.")
        plan = provision_plan(
            origin=origin, owner_id=owner_id, bot_id=bot_id,
            gateway_user=(a.gateway_user or existing.get("gateway_user")
                          or _user_for_uid(existing.get("gateway_uid"))
                          or os.environ.get("SUDO_USER") or "hermes"),
            vault_user=a.vault_user or existing.get("vault_user") or "hermes-vault",
            exec_user=a.exec_user or existing.get("exec_user") or "hermes-vault-exec",
            base=a.base, repo=a.repo, python=a.python,
            app_name=a.app_name or existing.get("app_name") or existing.get("HERMES_VAULT_APP_NAME") or "vault",
            hermes_home=a.hermes_home or existing.get("hermes_home"),
            behind_tls_proxy=a.behind_tls_proxy or bool(existing.get("behind_tls_proxy")),
            listen_host=a.listen_host or existing.get("listen_host"),
            listen_port=a.listen_port or existing.get("listen_port"),
            gateway_service=getattr(a, "gateway_service", None),
            restart_gateway=not getattr(a, "no_restart_gateway", False))
        if a.action == "provision":
            for line in apply_plan(
                    plan, write_units_to=a.units_to,
                    manage_system=not a.no_manage_system):
                print(line)
        misses = 0
        for check in doctor(plan):
            print(("OK  " if check["ok"] else "MISS"), check["name"],
                  "-", check["detail"])
            misses += 0 if check["ok"] else 1
        if misses:
            raise SystemExit(1)
    elif a.action == "init":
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
