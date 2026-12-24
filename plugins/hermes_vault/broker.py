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
        _, name, _, bound, origin, purpose = claim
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
