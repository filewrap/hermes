"""Store-mediated consumption: the value moves Vault -> destination/process.

The agent names a secret, a destination and a purpose. It never receives the
value, cannot read it back, and cannot take it itself: there is no operation
in this module (or anywhere in Vault) that returns a value to a caller.
HTTPS use is performed by the broker with the credential injected; program
use spawns a config-defined template with the credential in the child's
environment. Both return only status plus exact-value-redacted output.
"""

import base64
import ipaddress
import re
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

from .store import VaultError, fail, valid_name

METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}
HEADER = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}\Z")
PURPOSE = re.compile(r"[A-Za-z0-9 _.,()/:+-]{1,160}\Z")
MAX_BODY = 32768
MAX_OUT = 16384


def redact(text, values, extra_forms=()):
    """Remove exact values and their base64 forms from consumer output."""
    if not isinstance(text, str):
        text = str(text)
    for form in extra_forms:
        if form:
            text = text.replace(form, '[vault]')
    for value in values:
        if not value:
            continue
        forms = {value}
        raw = value.encode()
        forms.add(base64.b64encode(raw).decode())
        forms.add(base64.urlsafe_b64encode(raw).decode())
        forms.add("Bearer " + value)
        forms.add(base64.b64encode(("x:" + value).encode()).decode())
        for form in sorted(forms, key=len, reverse=True):
            text = text.replace(form, "[vault]")
    return text[:MAX_OUT]


def _public_host(host):
    """Reject literal private/loopback/link-local/reserved destinations."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return  # hostname: resolved-address check happens at connect time
    if not ip.is_global:
        fail()


async def check_resolved_public(host, allow_private=()):
    """Resolve and reject non-global addresses (SSRF guard).

    Honest limit: DNS can rebind between this check and connect; owner
    approval of the exact origin is the primary gate, this is defence in
    depth against agent-named internal destinations.
    """
    if host in allow_private:
        return
    import asyncio

    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    if not infos:
        fail()
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            fail()


@dataclass(frozen=True)
class HttpsUse:
    secret: str
    url: str
    origin: str
    method: str
    purpose: str
    auth: str  # bearer | basic | header:<Name>
    username: str = ""
    body: str = ""
    content_type: str = "application/json"


def validate_https_use(data):
    if not isinstance(data, dict) or set(data) - {
        "secret", "url", "method", "purpose", "auth", "username", "body",
        "content_type",
    }:
        fail()
    secret = valid_name(data.get("secret"))
    url = data.get("url")
    method = data.get("method", "GET")
    purpose = data.get("purpose", "")
    auth = data.get("auth", "bearer")
    if (
        not isinstance(url, str) or not url.isascii() or len(url) > 2048
        or re.search(r"[\x00-\x20\x7f\\]", url)
        or method not in METHODS
        or not isinstance(purpose, str) or not PURPOSE.fullmatch(purpose)
    ):
        fail()
    parts = urlsplit(url)
    if (
        parts.scheme != "https" or not parts.hostname
        or parts.username is not None or parts.password is not None
        or parts.query or parts.fragment
        or not re.fullmatch(r"[a-z0-9.-]+(?::[0-9]+)?", parts.netloc)
    ):
        fail()
    _public_host(parts.hostname)
    if auth not in ("bearer", "basic") and not (
        isinstance(auth, str) and auth.startswith("header:")
        and HEADER.fullmatch(auth[7:]) and auth[7:].lower() not in
        {"host", "content-length", "transfer-encoding", "connection", "cookie", "proxy-authorization", "x-forwarded-for", "x-forwarded-host", "x-real-ip"}
    ):
        fail()
    username = data.get("username", "")
    if auth == "basic":
        valid_name(username)
    elif username:
        fail()
    body = data.get("body", "")
    if not isinstance(body, str) or len(body.encode()) > MAX_BODY:
        fail()
    if body and method in ("GET", "HEAD"):
        fail()
    content_type = data.get("content_type", "application/json")
    if not re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", content_type or ""):
        fail()
    return HttpsUse(secret, url, "https://" + parts.netloc, method, purpose,
                    auth, username, body, content_type)


def auth_headers(use, value):
    if use.auth == "bearer":
        if not re.fullmatch(r"[\x21-\x7e]{1,4096}", value):
            fail()
        return {"Authorization": "Bearer " + value}
    if use.auth == "basic":
        token = base64.b64encode((use.username + ":" + value).encode()).decode()
        return {"Authorization": "Basic " + token}
    if not re.fullmatch(r"[\x21-\x7e ]{1,4096}", value):
        fail()
    return {use.auth[7:]: value}


def validate_program(name, cfg):
    """Config-defined program template; agent supplies only trailing args."""
    valid_name(name)
    if not isinstance(cfg, dict) or set(cfg) - {
        "argv", "env", "cwd", "timeout", "purpose", "args",
    }:
        fail()
    argv = cfg.get("argv")
    if (
        not isinstance(argv, list) or not argv or len(argv) > 32
        or any(not isinstance(a, str) or not a or "\x00" in a for a in argv)
        or not argv[0].startswith("/")
    ):
        fail()
    env = cfg.get("env", {})
    if not isinstance(env, dict) or len(env) > 16:
        fail()
    secrets = []
    for var, spec in env.items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", var):
            fail()
        m = re.fullmatch(r"\{\{vault:([a-zA-Z0-9][a-zA-Z0-9_.-]{0,47})\}\}", spec or "")
        if m:
            secrets.append(m.group(1))
        elif not isinstance(spec, str) or "{{vault" in spec or len(spec) > 512:
            fail()
    timeout = cfg.get("timeout", 120)
    if type(timeout) is not int or not 1 <= timeout <= 900:
        fail()
    purpose = cfg.get("purpose", name)
    if not PURPOSE.fullmatch(purpose or ""):
        fail()
    return {"argv": argv, "env": env, "cwd": cfg.get("cwd"),
            "timeout": timeout, "purpose": purpose, "secrets": secrets,
            "args": bool(cfg.get("args"))}


def validate_args(args):
    if args is None:
        return []
    if (
        not isinstance(args, list) or len(args) > 32
        or any(not isinstance(a, str) or len(a) > 1024 or "\x00" in a
               or "{{vault" in a for a in args)
    ):
        fail()
    return args
