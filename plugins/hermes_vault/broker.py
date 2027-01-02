"""Only operator-defined requests. Neither URLs, headers, methods, nor bodies are agent inputs."""

import base64
import hashlib
import json
import re
import ssl
from urllib.parse import urlsplit

import aiohttp

from .store import VaultError, fail, valid_name


def fixed_https(value, *, origin_only=False):
    try:
        url = urlsplit(value)
        if (
            not isinstance(value, str)
            or not value.isascii()
            or re.search(r"[\x00-\x20\x7f\\]", value)
            or url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or not re.fullmatch(r"[a-z0-9.-]+(?::[0-9]+)?", url.netloc)
            or (origin_only and url.path not in ("", "/"))
        ):
            fail()
        _ = url.port
    except (ValueError, TypeError):
        fail()
    return "https://" + url.netloc


class Broker:
    def __init__(self, store, origin, routes, ssl_context=None):
        self.store = store
        self.origin = fixed_https(origin, origin_only=True)
        self.ssl_context = ssl_context or ssl.create_default_context()
        self.routes = {}
        for name, route in routes.items():
            valid_name(name)
            if not isinstance(route, dict) or set(route) - {
                "url",
                "method",
                "purpose",
                "auth",
                "username",
                "secret",
                "kind",
            }:
                fail()
            cfg = dict(route)
            dest = fixed_https(cfg["url"])
            if cfg["method"] not in {"GET", "HEAD"} or cfg["auth"] not in {
                "bearer",
                "basic",
            }:
                fail()
            valid_name(cfg["secret"])
            if (cfg.get("kind"), cfg["auth"]) not in (
                ("token", "bearer"),
                ("login", "basic"),
            ):
                fail()
            if cfg["auth"] == "basic":
                valid_name(cfg["username"])
            elif "username" in cfg:
                fail()
            if not re.fullmatch(r"[A-Za-z0-9 _.,()-]{1,120}", cfg["purpose"]):
                fail()
            binding = hashlib.sha256(
                json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            cfg.update(
                origin=dest,
                bound=name + ":" + binding,
                display=f"{cfg['method']} {urlsplit(cfg['url']).path or '/'} | {cfg['purpose']}",
            )
            self.routes[name] = cfg

    @staticmethod
    def mini(tail):
        return tail.split("#", 1)[0]

    async def dispatch(self, data):
        if not isinstance(data, dict) or set(data) - {
            "op",
            "name",
            "kind",
            "consumer",
            "receipt",
        }:
            fail()
        op = data.get("op")
        if op == "receipt" and set(data) == {"op", "receipt"}:
            stored = self.store.take_pending("result:" + str(data["receipt"]))
            if stored is not None:
                return stored
            return {"status": self.store.receipt(data["receipt"])}
        if op == "open" and set(data) == {"op"}:
            return {"mini_app": self.mini(self.store.open_app())}
        if op == "list" and set(data) == {"op"}:
            return {"items": self.store.meta()}
        if op == "audit" and set(data) == {"op"}:
            return {"uses": self.store.history()}
        if op == "consumers" and set(data) == {"op"}:
            return {
                "consumers": [
                    {"name": n, "site": v["origin"], "purpose": v["display"]}
                    for n, v in self.routes.items()
                ]
            }
        if op == "fill" and set(data) == {"op", "name", "kind"}:
            return {
                "mini_app": self.mini(self.store.new(data["name"], data["kind"])),
                "status": "awaiting fill",
            }
        if op == "rotate" and set(data) == {"op", "name"}:
            return {
                "mini_app": self.mini(self.store.rotate(data["name"])),
                "status": "awaiting owner rotation",
            }
        if op == "use" and set(data) == {"op", "name", "consumer"}:
            name, alias = valid_name(data["name"]), valid_name(data["consumer"])
            cfg = self.routes.get(alias)
            if not cfg or name != cfg["secret"]:
                with self.store.tx() as c:
                    self.store.log(c, name, alias, "", "", "rejected-route")
                return {"status": "rejected"}
            result = self.store.use(
                name,
                cfg["bound"],
                cfg["origin"],
                cfg["display"],
                cfg["kind"],
                force_approval=True,
            )
            if "approval" in result:
                return {
                    "mini_app": self.mini(result["approval"]),
                    "status": "approval needed",
                }
            if "claim" in result:
                return await self.consume(result["claim"])
            return {"status": "rejected"}
        fail()

    async def consume(self, claim):
        _, name, _, bound, origin, purpose = claim[:6]
        cfg = self.routes.get(bound.split(":", 1)[0])
        if not cfg or (cfg["secret"], cfg["bound"], cfg["origin"], cfg["display"]) != (
            name,
            bound,
            origin,
            purpose,
        ):
            with self.store.tx() as c:
                c.execute(
                    "UPDATE audit SET outcome='rejected-route-change' WHERE id=? AND outcome='started-unknown'",
                    (claim[0],),
                )
            return {"status": "rejected"}
        try:
            value = self.store.value_for_claim(claim)
        except VaultError:
            return {"status": "unavailable"}
        if cfg["auth"] == "bearer":
            if not re.fullmatch(r"[\x21-\x7e]{1,4096}", value):
                self.store.finish(claim, "unsuitable-value")
                return {"status": "rejected"}
            authorization = "Bearer " + value
        else:
            authorization = (
                "Basic "
                + base64.b64encode((cfg["username"] + ":" + value).encode()).decode()
            )
        outcome = "uncertain"
        try:
            async with aiohttp.ClientSession(
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=False,
                timeout=aiohttp.ClientTimeout(total=12),
            ) as client:
                # aiohttp can retry idempotent requests once on stale pooled connections.
                # Each dispatch gets a fresh session/connection; opt out as well when supported.
                if hasattr(client, "_retry_connection"):
                    client._retry_connection = False
                async with client.request(
                    cfg["method"],
                    cfg["url"],
                    headers={"Authorization": authorization},
                    ssl=self.ssl_context,
                    allow_redirects=False,
                ) as response:
                    # No response body, headers, exception text or address reaches Telegram.
                    outcome = "accepted" if 200 <= response.status < 300 else "refused"
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
            pass
        finally:
            self.store.finish(claim, outcome)
        return {"status": outcome}


# -- A-Z mediated consumption ----------------------------------------------
# Appended as Broker methods via subclass-free monkeypatch-free design:
# dispatch_az/consume_az are plain functions the service wires in.
import asyncio as _asyncio
import os as _os

from .consumer import (auth_headers, check_resolved_public, redact,
                       validate_args, validate_https_use, validate_program)

SITE_PURPOSE = "mediated https use"
PROGRAM_PURPOSE = "program use"


class MediatedBroker(Broker):
    """Broker + use-anywhere: mediated HTTPS and config-defined programs."""

    def __init__(self, store, origin, routes, programs=None, ssl_context=None,
                 allow_private=(), exec_user=None, allow_same_uid_exec=False):
        super().__init__(store, origin, routes, ssl_context)
        self.programs = {n: validate_program(n, c)
                         for n, c in (programs or {}).items()}
        self.allow_private = tuple(allow_private)
        self.exec_user = exec_user
        self.allow_same_uid_exec = allow_same_uid_exec
        self._az_calls = []

    async def dispatch(self, data):
        if isinstance(data, dict) and data.get("op") in ("https_use", "exec", "programs"):
            return await self.dispatch_az(data)
        return await super().dispatch(data)

    async def dispatch_az(self, data):
        import time as _time
        now = _time.monotonic()
        self._az_calls = [t for t in self._az_calls if t > now - 60]
        if len(self._az_calls) >= 30:
            return {"status": "rate-limited"}
        self._az_calls.append(now)
        op = data["op"]
        if op == "programs" and set(data) == {"op"}:
            return {"programs": [{"name": n, "purpose": p["purpose"],
                                  "secrets": p["secrets"]}
                                 for n, p in self.programs.items()]}
        if op == "https_use":
            use = validate_https_use({k: v for k, v in data.items() if k != "op"})
            kinds = {"login"} if use.auth == "basic" else {"token"}
            display = f"{use.method} {urlsplit(use.url).path or '/'} {use.purpose}"[:160]
            result = self.store.request_use(use.secret, "https", use.origin,
                                            SITE_PURPOSE + ":" + use.method,
                                            kinds=kinds)
            payload = {"kind": "https", "use": {k: getattr(use, k) for k in
                       ("secret", "url", "method", "purpose", "auth",
                        "username", "body", "content_type")}}
            return await self._pending_or_run(result, payload)
        if op == "exec" and set(data) <= {"op", "program", "args"}:
            name = valid_name(data.get("program"))
            prog = self.programs.get(name)
            if not prog:
                return {"status": "rejected", "detail": "unknown program"}
            args = validate_args(data.get("args"))
            if args and not prog["args"]:
                return {"status": "rejected", "detail": "program takes no args"}
            if not prog["secrets"]:
                return {"status": "rejected", "detail": "program uses no secret"}
            result = None
            for secret in prog["secrets"]:
                result = self.store.request_use(secret, "exec", name,
                                                PROGRAM_PURPOSE)
                if "approval" in result or result.get("status") == "rejected":
                    break
            payload = {"kind": "exec", "program": name, "args": args}
            return await self._pending_or_run(result, payload)
        fail()

    async def _pending_or_run(self, result, payload):
        if "approval" in result:
            ident = result["approval"].split("#", 1)[0]
            self.store.put_pending(ident, payload)
            return {"mini_app": self.mini(result["approval"]),
                    "status": "approval needed"}
        if "claim" in result:
            self.store.put_pending(str(result["claim"][0]), payload)
            return await self.consume(result["claim"])
        return {"status": "rejected"}

    async def consume(self, claim):
        key = claim[6] if len(claim) > 6 else str(claim[0])
        payload = self.store.take_pending(key)
        if payload is None:
            return await super().consume(claim)
        if payload["kind"] == "https":
            return await self._consume_https(claim, payload["use"])
        return await self._consume_exec(claim, payload)

    async def _consume_https(self, claim, raw):
        use = validate_https_use(raw)
        try:
            await check_resolved_public(urlsplit(use.url).hostname,
                                        self.allow_private)
            value = self.store.value_for_claim(claim)
        except VaultError:
            self.store.finish(claim, "rejected-destination")
            return {"status": "rejected"}
        headers = auth_headers(use, value)
        outcome, status, body = "uncertain", None, ""
        try:
            async with aiohttp.ClientSession(
                trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                timeout=aiohttp.ClientTimeout(total=30), auto_decompress=False) as client:
                if hasattr(client, "_retry_connection"):
                    client._retry_connection = False
                async with client.request(
                        use.method, use.url,
                        headers={**headers, "Content-Type": use.content_type},
                        data=use.body.encode() if use.body else None,
                        ssl=self.ssl_context, allow_redirects=False) as resp:
                    status = resp.status
                    body = (await resp.content.read(65536 + 8192)).decode(
                        "utf-8", "replace")
                    outcome = "accepted" if 200 <= status < 300 else "refused"
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
            pass
        finally:
            self.store.finish(claim, outcome)
        extra = []
        if use.auth == "basic":
            extra = [base64.b64encode((use.username + ":" + value).encode()).decode()]
        return {"status": outcome, "http_status": status,
                "body": redact(body, [value], extra)}

    async def _consume_exec(self, claim, payload):
        prog = self.programs.get(payload["program"])
        if not prog:
            self.store.finish(claim, "rejected-route-change")
            return {"status": "rejected"}
        # Claim value is the first secret; other secrets open by name inside
        # the sidecar only. value_for_claim enforces exactly-once delivery.
        values = {}
        try:
            first = self.store.value_for_claim(claim)
            values[prog["secrets"][0]] = first
            for name in prog["secrets"][1:]:
                with self.store.tx() as c:
                    row = c.execute("SELECT * FROM items WHERE name=?",
                                    (name,)).fetchone()
                    if not row:
                        fail()
                    values[name] = self.store._open(row)
        except VaultError:
            self.store.finish(claim, "unavailable")
            return {"status": "unavailable"}
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/nonexistent",
               "LANG": "C.UTF-8"}
        for var, spec in prog["env"].items():
            m = re.fullmatch(r"\{\{vault:([a-zA-Z0-9_.-]+)\}\}", spec)
            env[var] = values[m.group(1)] if m else spec
        argv = prog["argv"] + payload.get("args", [])
        if self.exec_user:
            argv = ["/usr/bin/systemd-run", "--wait", "--pipe", "--collect",
                    f"--uid={self.exec_user}"] + \
                   [f"--setenv={k}" for k in env] + argv
        elif not self.allow_same_uid_exec:
            self.store.finish(claim, "rejected-exec-identity")
            return {"status": "rejected",
                    "detail": "exec_user not configured; refusing same-UID exec"}
        outcome = "uncertain"
        try:
            proc = await _asyncio.create_subprocess_exec(
                *argv, env=env, cwd=prog["cwd"],
                stdout=_asyncio.subprocess.PIPE,
                stderr=_asyncio.subprocess.STDOUT, start_new_session=True)
            out, _ = await _asyncio.wait_for(proc.communicate(),
                                             prog["timeout"])
            outcome = "accepted" if proc.returncode == 0 else "refused"
            text = out.decode("utf-8", "replace")
            code = proc.returncode
        except (OSError, TimeoutError):
            text, code = "", None
            try:
                _os.killpg(proc.pid, 9)
            except Exception:
                pass
        finally:
            self.store.finish(claim, outcome)
        return {"status": outcome, "exit_code": code,
                "output": redact(text, list(values.values()))}
