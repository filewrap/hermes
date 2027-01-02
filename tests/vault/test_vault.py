"""All credentials, destinations, and certificates are disposable; no live service calls."""

import base64
import json
import asyncio
import os
import socket
import ssl
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from threading import Barrier, Event, Thread
from urllib.parse import urlencode
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from agent import vault_turn

import aiohttp
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from plugins.hermes_vault.broker import Broker
from plugins.hermes_vault.service import applications, peer_uid as actual_peer_uid
from plugins.hermes_vault.store import Store, VaultError, initialize, WEEK
from plugins.platforms.telegram import vault_ui


def setUpModule():
    if not sys.platform.startswith("linux"):
        raise unittest.SkipTest(
            "Vault sidecar uses Linux peer credentials and permissions."
        )


FAKE = "fixture-$'backtick`-NOT-A-REAL-KEY"
# No filewrap/Hermes state, environment credentials or public network used anywhere.


class StoreChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        initialize(self.base)
        self.clock = 1000
        self.s = Store(self.base, now=lambda: self.clock)

    def fill(self, name="sample", value=FAKE):
        link = self.s.new(name, "token")
        return self.s.action(*link.split("#"), "fill", value)

    def test_value_and_capability_not_persisted_in_plaintext(self):
        ident, token = self.s.new("sample", "token").split("#")
        self.s.action(ident, token, "fill", FAKE)
        self.assertNotIn(FAKE.encode(), self.s.db.read_bytes())
        self.assertNotIn(token.encode(), self.s.db.read_bytes())
        self.assertNotIn(FAKE, str(self.s.history()) + str(self.s.meta()))
        self.assertEqual(self.s.receipt(ident), "filled")
        self.assertEqual(self.s.db.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.base / "master.key").stat().st_mode & 0o777, 0o400)

    def test_expiry_and_lockout(self):
        ident, t = self.s.new("demo", "login").split("#")
        for _ in range(5):
            with self.assertRaises(VaultError):
                self.s.action(ident, "wrong", "info")
        with self.assertRaises(VaultError):
            self.s.action(ident, t, "fill", "value")
        fresh = self.s.new("demo", "login").split("#")
        self.clock += WEEK
        with self.assertRaises(VaultError):
            self.s.action(*fresh, "fill", "value")

    def test_approval_and_mini_session_both_expire_at_fifteen_minutes(self):
        self.fill()
        ident = self.s.use(
            "sample", "route", "https://first.example", "purpose", "token"
        )["approval"].split("#")[0]
        sid = self.s.mini_login(ident, b"replay-digest")
        self.clock += 601
        self.assertEqual(self.s.mini_request(sid)["op"], "approve")
        self.clock += 299
        with self.assertRaises(VaultError):
            self.s.mini_request(sid)

    def test_atomic_fill_race_and_name_binding(self):
        req = self.s.new("sample", "token").split("#")

        def go(i):
            try:
                return self.s.action(*req, "fill", f"fixture-{i}")["status"]
            except VaultError:
                return "unavailable"

        with ThreadPoolExecutor(5) as pool:
            outcomes = list(pool.map(go, range(5)))
        self.assertEqual(outcomes.count("filled"), 1)
        self.assertEqual(self.s.meta()[0]["allowed_sites"], [])
        self.assertEqual(self.s.meta()[0]["kind"], "token")

    def test_duplicate_pending_fill_cannot_overwrite(self):
        old = self.s.new("sample", "login").split("#")
        newer = self.s.new("sample", "token").split("#")
        self.s.action(*newer, "fill", "first")
        self.assertEqual(
            self.s.action(*old, "fill", "second"), {"status": "unavailable"}
        )

    def test_approval_bound_to_route_purpose_and_rotation(self):
        self.fill()
        req = self.s.use(
            "sample", "route", "https://first.example", "purpose", "token"
        )["approval"].split("#")
        self.s.action(*req, "repeat")
        for column, new in (
            (1, "other"),
            (2, "https://other.example"),
            (3, "other purpose"),
        ):
            args = ["sample", "route", "https://first.example", "purpose", "token"]
            args[column] = new
            self.assertIn("approval", self.s.use(*args))
        self.assertIn(
            "claim",
            self.s.use("sample", "route", "https://first.example", "purpose", "token"),
        )
        r = self.s.rotate("sample").split("#")
        c = self.s.action(*r, "rotate")["copy"].split("#")
        v = self.s.action(*c, "copy")["owner_value"]
        self.assertNotEqual(v, FAKE)
        with self.assertRaises(VaultError):
            self.s.action(*c, "copy")
        self.assertEqual(self.s.meta()[0]["allowed_sites"], [])

    def test_rotation_invalidates_previous_copy(self):
        self.fill()

        def rotate():
            return self.s.action(*self.s.rotate("sample").split("#"), "rotate")[
                "copy"
            ].split("#")

        old = rotate()
        rotate()
        with self.assertRaises(VaultError):
            self.s.action(*old, "copy")

    def test_deny_does_not_grant(self):
        self.fill()
        req = self.s.use("sample", "r", "https://site.example", "purpose", "token")[
            "approval"
        ].split("#")
        self.assertEqual(self.s.action(*req, "deny"), {"status": "denied"})
        self.assertIn(
            "approval",
            self.s.use("sample", "r", "https://site.example", "purpose", "token"),
        )

    def test_ambiguous_claim_cannot_emit_again(self):
        self.fill()
        req = self.s.use("sample", "r", "https://site.example", "purpose", "token")[
            "approval"
        ].split("#")
        claim = self.s.action(*req, "once")["claim"]
        self.assertEqual(self.s.value_for_claim(claim), FAKE)
        with self.assertRaises(VaultError):
            self.s.value_for_claim(claim)
        self.assertEqual(self.s.history()[0]["outcome"], "in-flight-unknown")

    def test_key_permissions_fail_closed(self):
        (self.base / "master.key").chmod(0o644)
        with self.assertRaises(VaultError):
            Store(self.base)
        with self.assertRaises(VaultError):
            initialize(self.base)


def certs(directory):
    now = datetime.now(timezone.utc)

    def issue(name, usage, issuer=None):
        k = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        b = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer[0].subject if issuer else subject)
            .public_key(k.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(
                x509.BasicConstraints(ca=not bool(issuer), path_length=None),
                critical=True,
            )
        )
        if usage:
            b = b.add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
            if usage == ExtendedKeyUsageOID.SERVER_AUTH:
                b = b.add_extension(
                    x509.SubjectAlternativeName([x509.DNSName("localhost")]),
                    critical=False,
                )
        c = b.sign(issuer[1] if issuer else k, hashes.SHA256())
        (directory / (name + ".pem")).write_bytes(
            c.public_bytes(serialization.Encoding.PEM)
        )
        (directory / (name + ".key")).write_bytes(
            k.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        return c, k

    ca = issue("ca", None)
    owner = issue("owner", ExtendedKeyUsageOID.CLIENT_AUTH, ca)[0]
    issue("other", ExtendedKeyUsageOID.CLIENT_AUTH, ca)
    issue("srv", ExtendedKeyUsageOID.SERVER_AUTH, ca)

    def server(require=False):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(directory / "srv.pem", directory / "srv.key")
        if require:
            ctx.load_verify_locations(directory / "ca.pem")
            ctx.verify_mode = ssl.CERT_REQUIRED
        return ctx

    def client(name=None):
        ctx = ssl.create_default_context(cafile=str(directory / "ca.pem"))
        if name:
            ctx.load_cert_chain(
                directory / (name + ".pem"), directory / (name + ".key")
            )
        return ctx

    return owner.fingerprint(hashes.SHA256()).hex(), server, client


class WireChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        initialize(self.base)
        self.store = Store(self.base)
        _, tls, client = certs(self.base)
        self.ssl = client()
        self.signer = Ed25519PrivateKey.generate()
        self.seen = []
        self.status = 200
        self.config = (
            "/fixture.sock",
            "https://localhost",
            "vault",
            "Hermes_test_bot",
            "92",
        )

        async def target(req):
            self.seen.append((req.path, req.headers.get("Authorization")))
            return web.Response(
                status=self.status,
                text=req.headers.get("Authorization"),
                headers={"Location": "/elsewhere"},
            )

        consumer = web.Application()
        consumer.router.add_get("/{path:.*}", target)
        self.dest = await self.listen(consumer, tls())
        route = {
            "url": self.dest + "/check",
            "method": "GET",
            "purpose": "Verify account status",
            "auth": "bearer",
            "kind": "token",
            "secret": "sample",
        }
        self.b = Broker(self.store, "https://localhost", {"check": route}, self.ssl)
        self.rpc, ui = applications(
            self.b,
            gateway_uid=os.geteuid(),
            owner_id="71",
            bot_id="92",
            telegram_key=self.signer.public_key().public_bytes_raw(),
        )
        self.origin = await self.listen(ui, tls())
        self.b.origin = self.origin
        self.config = ("/fixture.sock", self.origin, "vault", "Hermes_test_bot", "92")
        self.http = aiohttp.ClientSession()
        self.addAsyncCleanup(self.http.close)
        self.rpc_origin = await self.listen(self.rpc, tls())
        uid = patch("plugins.hermes_vault.service.peer_uid", return_value=os.geteuid())
        uid.start()
        self.addCleanup(uid.stop)

    async def listen(self, app, tls):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        rr = web.AppRunner(app, access_log=None)
        await rr.setup()
        self.addAsyncCleanup(rr.cleanup)
        await web.SockSite(rr, s, ssl_context=tls).start()
        return f"https://localhost:{port}"

    def signed(
        self,
        selector=None,
        *,
        uid=71,
        bot=92,
        chat="private",
        stale=False,
        shared_query=None,
    ):
        params = {
            "user": json.dumps({"id": uid, "first_name": "Fixture"}),
            "auth_date": str(int(time.time()) - (200 if stale else 0)),
        }
        if selector is not None:
            params.update(start_param=selector, chat_type=chat, chat_instance="42")
        else:
            params["query_id"] = shared_query or os.urandom(12).hex()
        msg = f"{bot}:WebAppData\n" + "\n".join(
            f"{k}={v}" for k, v in sorted(params.items())
        )
        params["signature"] = (
            base64.urlsafe_b64encode(self.signer.sign(msg.encode()))
            .decode()
            .rstrip("=")
        )
        params["hash"] = "f" * 64
        return urlencode(params)

    async def rpc_call(self, op, **kw):
        async with self.http.post(
            self.rpc_origin + "/command",
            ssl=self.ssl,
            json={"actor": "71", "bot": "92", "intent": op, "action": {"op": op, **kw}},
        ) as res:
            self.assertEqual(res.status, 200)
            return await res.json()

    async def login(self, *, init, button="", status=204):
        async with self.http.post(
            self.origin + "/mini-app/login",
            ssl=self.ssl,
            headers={"Origin": self.origin},
            json={"init": init, "button": button},
        ) as res:
            self.assertEqual(res.status, status)
            if status == 204:
                c = res.cookies["__Host-hermes-vault"]
                self.assertTrue(c["secure"] and c["httponly"])
                self.assertEqual(c["samesite"], "Strict")
                return c.value

    async def post(self, cookie, choice, csrf, **extra):
        async with self.http.post(
            self.origin + "/owner/",
            ssl=self.ssl,
            allow_redirects=False,
            cookies={"__Host-hermes-vault": cookie},
            headers={"Origin": self.origin},
            data={"choice": choice, "csrf": csrf, **extra},
        ) as res:
            return res.status, await res.text()

    def csrf(self, cookie):
        return self.store.mini_request(cookie)["csrf"]

    async def test_native_launch_fill_and_direct_launch_use(self):
        try:
            from telethon.tl import types
            from telethon.extensions.binaryreader import BinaryReader
        except ImportError:
            self.skipTest(
                "Native serialization needs the optional Telegram dependencies."
            )
        fill = (await self.rpc_call("fill", name="sample", kind="token"))["mini_app"]
        frame = vault_ui.native_request(
            types.InputPeerUser(71, 42), self.config, fill, 27, 9
        )
        decoded = BinaryReader(bytes(frame)).tgread_object()
        self.assertEqual(decoded.message, "Continue securely in Vault.")
        self.assertTrue(decoded.noforwards)
        self.assertEqual(decoded.reply_to.top_msg_id, 9)
        entity = decoded.entities[0]
        self.assertEqual(
            decoded.message[entity.offset : entity.offset + entity.length], "Vault"
        )
        self.assertIn("/vault?startapp=" + fill, entity.url)
        button = decoded.reply_markup.rows[0].buttons[0]
        self.assertIsInstance(button.type, types.InlineButtonTypeWebView)
        self.assertEqual(button.text, "Open Vault")
        self.assertEqual(button.type.url, self.origin + "/mini-app/" + fill)
        async with self.http.get(button.type.url, ssl=self.ssl) as res:
            markup = await res.text()
            self.assertIn("tgWebAppData", markup)
            self.assertNotIn('name="value"', markup)
            self.assertEqual(res.headers["Referrer-Policy"], "no-referrer")
        cookie = await self.login(init=self.signed(), button=fill)
        async with self.http.get(
            self.origin + "/owner/",
            ssl=self.ssl,
            cookies={"__Host-hermes-vault": cookie},
        ) as res:
            self.assertIn('type="password"', await res.text())
            self.assertNotIn("script-src", res.headers["Content-Security-Policy"])
            self.assertEqual(res.headers["Cache-Control"], "no-store")
        self.assertEqual(
            (await self.post(cookie, "fill", "invalid", value=FAKE))[0], 400
        )
        self.assertIn(
            "filled",
            (await self.post(cookie, "fill", self.csrf(cookie), value=FAKE))[1],
        )
        self.assertNotIn(FAKE.encode(), self.store.db.read_bytes())
        use = (await self.rpc_call("use", name="sample", consumer="check"))["mini_app"]
        self.assertEqual(self.seen, [])
        signed = self.signed(use)
        c2 = await self.login(init=signed)
        await self.login(init=signed, status=400)
        self.assertIn("accepted", (await self.post(c2, "once", self.csrf(c2)))[1])
        self.assertEqual(self.seen, [("/check", "Bearer " + FAKE)])
        audit = await self.rpc_call("audit")
        self.assertNotIn(FAKE, repr(audit))
        again = (await self.rpc_call("use", name="sample", consumer="check"))[
            "mini_app"
        ]
        self.assertEqual(len(self.seen), 1)
        self.status = 302
        c3 = await self.login(init=self.signed(again))
        self.assertIn("refused", (await self.post(c3, "once", self.csrf(c3)))[1])
        self.assertEqual([p for p, _ in self.seen], ["/check", "/check"])

    async def test_login_rejects_bad_provenance_and_replay_different_request(self):
        one = (await self.rpc_call("open"))["mini_app"]
        two = (await self.rpc_call("open"))["mini_app"]
        for data, button in (
            (self.signed(uid=72), one),
            (self.signed(bot=93), one),
            (self.signed(stale=True), one),
            (self.signed(one, chat="group"), ""),
            (self.signed(one), two),
            (self.signed().replace("auth_date=", "duplicate=1&auth_date="), one),
        ):
            await self.login(init=data, button=button, status=400)
        native = self.signed()
        await self.login(init=native, button=one)
        await self.login(
            init=native.replace("f" * 64, "e" * 64), button=two, status=400
        )
        await self.login(init=self.signed(), button=one, status=400)
        async with self.http.post(
            self.origin + "/mini-app/login",
            ssl=self.ssl,
            headers={"Origin": "https://wrong.example"},
            json={"init": self.signed(two), "button": ""},
        ) as res:
            self.assertEqual(res.status, 403)

    async def test_rotation_copy_is_exactly_once_in_active_webview(self):
        a = (await self.rpc_call("fill", name="sample", kind="token"))["mini_app"]
        c = await self.login(init=self.signed(a))
        await self.post(c, "fill", self.csrf(c), value=FAKE)
        b = (await self.rpc_call("rotate", name="sample"))["mini_app"]
        c = await self.login(init=self.signed(b))
        self.assertEqual((await self.post(c, "rotate", self.csrf(c)))[0], 303)
        csrf = self.csrf(c)
        status, page = await self.post(c, "copy", csrf)
        self.assertEqual(status, 200)
        self.assertIn("Copy now", page)
        self.assertNotIn(FAKE, page)
        self.assertEqual((await self.post(c, "copy", csrf))[0], 400)

    async def test_actual_unix_peer_or_skip(self):
        path = str(self.base / "socket")
        runner = web.AppRunner(self.rpc, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        try:
            await web.UnixSite(runner, path).start()
        except PermissionError:
            self.skipTest(
                "Host prevents AF_UNIX; control peer identity is otherwise doubled."
            )
        with patch("plugins.hermes_vault.service.peer_uid", wraps=actual_peer_uid):
            result = await vault_ui.call(
                (path, self.origin, "vault", "Hermes_test_bot", "92"),
                "71",
                {"op": "list"},
                "list",
            )
        self.assertEqual(result, {"items": []})


class SourceIntegrationChecks(unittest.TestCase):
    def test_actual_inbound_api_validation_and_executor_seams(self):
        import ast

        files = {
            "plugins/platforms/telegram/telethon_adapter.py": (
                "_process_inbound_event",
                "mark_vault_intent(",
            ),
            "gateway/run_turn_runner.py": (
                "_run_conversation_with_approval",
                "with bind_vault_turn(self, agent):",
            ),
            "agent/turn_api_request.py": (
                "build_api_request",
                "offer_vault(agent, tools_for_api)",
            ),
        }
        for path, (name, marker) in files.items():
            with self.subTest(path=path):
                s = Path(path).read_text(encoding="utf-8")
                fn = next(
                    n
                    for n in ast.walk(ast.parse(s))
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == name
                )
                body = ast.get_source_segment(s, fn)
                self.assertIn(marker, body)
                self.assertNotIn('command.group(1).lower() == "vault"', body)


class ScopeChecks(unittest.TestCase):
    def test_timeout_cancels_pending_card_and_reports_uncertain_delivery(self):
        actor = NS(user_id=71)
        agent = object()
        config = ("/fixture", "https://vault.example.org", "vault", "fixture_bot", "9")
        loop = asyncio.new_event_loop()
        worker = Thread(target=loop.run_forever)
        worker.start()
        self.addCleanup(lambda: (loop.call_soon_threadsafe(loop.stop), worker.join(), loop.close()))
        scope = vault_turn.Scope(agent, "open", loop, object(), actor, config, 1)
        started, cancelled = Event(), Event()
        submit = asyncio.run_coroutine_threadsafe

        class ShortWait:
            def __init__(self, future):
                self.future = future

            def result(self, timeout=None):
                if not started.wait(2):
                    raise RuntimeError("Fixture coroutine did not start")
                return self.future.result(timeout=0.02)

            def cancel(self):
                return self.future.cancel()

        async def pending_rpc(*_args):
            started.set()
            try:
                await asyncio.sleep(0.10)
                return {"mini_app": "a" * 32}
            finally:
                cancelled.set()

        token = vault_turn._scope.set(scope)
        try:
            with (
                patch.object(vault_ui, "configuration", return_value=config),
                patch.object(vault_ui, "call", side_effect=pending_rpc),
                patch.object(vault_ui, "deliver", new_callable=AsyncMock) as deliver,
                patch.object(
                    vault_turn.asyncio,
                    "run_coroutine_threadsafe",
                    side_effect=lambda coro, target_loop: ShortWait(submit(coro, target_loop)),
                ),
            ):
                result = json.loads(vault_turn.execute(agent, {"action": "open"}))
                self.assertTrue(cancelled.wait(2))
                self.assertIn("delivery uncertain", result["status"])
                deliver.assert_not_awaited()
                self.assertEqual(
                    json.loads(vault_turn.execute(agent, {"action": "open"}))["status"],
                    "already requested",
                )
        finally:
            scope.active = False
            vault_turn._scope.reset(token)

    def test_unmarked_owner_or_child_cannot_offer_or_dispatch(self):
        a = NS(tools=[])
        self.assertIsNone(vault_turn.offer(a, None))
        self.assertIn("not authorized", vault_turn.execute(a, {"action": "open"}))
        self.assertEqual(vault_turn.intent("Can you open my Vault?"), "open")
        self.assertEqual(
            vault_turn.intent("Please save a new API key in Vault"), "fill"
        )
        for text in (
            "/vault open",
            "Explain Vault",
            "Please don't use the Vault",
            "About Vault",
            "anything without it",
        ):
            self.assertIsNone(vault_turn.intent(text))

    def test_parallel_owner_turns_keep_registry_slots_and_cached_agents_separate(self):
        from tools.registry import registry

        source = NS(
            platform="telegram",
            user_id=71,
            chat_id=71,
            chat_type="dm",
            thread_id=9,
            is_bot=False,
        )
        adapter = NS()
        barrier = Barrier(3)
        config = (
            "/fixture.sock",
            "https://vault.example.org",
            "vault",
            "Hermes_test_bot",
            "92",
        )

        def owner_turn(msgid, op):
            a = NS(tools=[], valid_tool_names=set())
            mark = vault_turn.Marker(
                origin=vault_turn.origin(source, msgid), op=op, claimed=False
            )
            ctx = NS(
                event_metadata={vault_turn.KEY: mark},
                source=source,
                inbound_message_id=msgid,
                _loop_for_step=object(),
            )
            turn = NS(_ctx=ctx, _runner=NS(_delivery_adapter_for=lambda s: adapter))
            with vault_turn.bind(turn, a):
                schema = vault_turn.offer(a, None)[0]["function"]
                barrier.wait(timeout=4)
                entry = registry.get_entry("vault")
                barrier.wait(timeout=4)
                self.assertEqual(entry.schema, schema)
                self.assertEqual(
                    schema["parameters"]["properties"]["action"]["enum"], [op]
                )
                self.assertEqual(a.valid_tool_names, {"vault"})
                self.assertEqual(
                    entry.handler({"action": op}), {"status": "not authorized"}
                )
            self.assertEqual(a.valid_tool_names, set())
            self.assertIsNone(registry.get_entry("vault"))

        with (
            patch.object(vault_ui, "configuration", return_value=config),
            ThreadPoolExecutor(2) as pool,
        ):
            left = pool.submit(owner_turn, 18, "list")
            right = pool.submit(owner_turn, 19, "open")
            barrier.wait(timeout=4)
            try:
                self.assertIsNone(registry.get_entry("vault"))
            finally:
                barrier.wait(timeout=4)
            left.result()
            right.result()

    def test_one_turn_agent_schema_cleanup_and_no_prompt_or_launch_payload(self):
        source = NS(
            platform="telegram",
            user_id=71,
            chat_id=71,
            chat_type="dm",
            thread_id=9,
            is_bot=False,
        )
        msg = NS(id=27, sender_id=71, message="Please add a key to Vault.")
        a = NS(
            tools=[{"type": "function", "function": {"name": "read_file"}}],
            valid_tool_names={"read_file"},
        )
        child = NS(tools=[])
        adapter = NS(_authorized=lambda s: True, _is_owner_user=lambda a, s: True)
        loop = asyncio.new_event_loop()
        t = Thread(target=loop.run_forever)
        t.start()
        self.addCleanup(
            lambda: (loop.call_soon_threadsafe(loop.stop), t.join(), loop.close())
        )
        meta = {}
        turn = NS(
            _runner=NS(_delivery_adapter_for=lambda s: adapter),
            _ctx=NS(
                event_metadata=meta,
                source=source,
                inbound_message_id=27,
                _loop_for_step=loop,
            ),
        )
        config = (
            "/fixture.sock",
            "https://vault.example.org",
            "vault",
            "Hermes_test_bot",
            "92",
        )
        with patch.object(vault_ui, "configuration", return_value=config):
            for bad in (
                NS(**(vars(msg) | {"fwd_from": "yes"})),
                NS(**(vars(msg) | {"edit_date": "yes"})),
            ):
                vault_turn.mark_inbound(meta, adapter, source, bad, [bad], None)
                self.assertEqual(meta, {})
            vault_turn.mark_inbound(meta, adapter, source, msg, [msg], None)
            with (
                vault_turn.bind(turn, a),
                patch.object(
                    vault_ui,
                    "call",
                    new=AsyncMock(
                        return_value={
                            "mini_app": "a" * 32,
                            "untrusted": "not projected",
                        }
                    ),
                ),
                patch.object(
                    vault_ui, "deliver", new=AsyncMock(return_value="opened in chat")
                ) as delivered,
            ):
                offer = vault_turn.offer(a, None)
                self.assertEqual(vault_turn.offer(a, offer), offer)
                schema = offer[-1]["function"]
                self.assertEqual(schema["name"], "vault")
                self.assertNotIn("value", schema["parameters"]["properties"])
                self.assertNotIn("a" * 32, repr(offer))
                from tools.registry import registry

                entry = registry.get_entry("vault")
                self.assertIsNotNone(entry)
                self.assertFalse(entry.check_fn())
                self.assertEqual(a.valid_tool_names, {"vault", "read_file"})
                self.assertIsNone(vault_turn.offer(child, None))
                self.assertEqual(
                    entry.handler({"action": "fill"}, parent_agent=child),
                    {"status": "not authorized"},
                )
                self.assertEqual(
                    entry.handler({"action": "fill"}), {"status": "not authorized"}
                )
                self.assertIn(
                    "not authorized",
                    vault_turn.execute(
                        child, {"action": "fill", "name": "sample", "kind": "token"}
                    ),
                )
                self.assertIn(
                    "not authorized", vault_turn.execute(a, {"action": "open"})
                )
                self.assertEqual(
                    json.loads(
                        vault_turn.execute(
                            a, {"action": "fill", "name": "sample", "kind": "token"}
                        )
                    ),
                    {"status": "opened in chat"},
                )
                self.assertEqual(delivered.await_count, 1)
                self.assertIn(
                    "already requested",
                    vault_turn.execute(
                        a, {"action": "fill", "name": "sample", "kind": "token"}
                    ),
                )
            self.assertIsNone(vault_turn.offer(a, None))
            self.assertIsNone(registry.get_entry("vault"))
            self.assertEqual(a.valid_tool_names, {"read_file"})
            self.assertEqual(
                entry.handler({"action": "fill"}, parent_agent=a),
                {"status": "not authorized"},
            )
            self.assertEqual(vault_turn.offer(a, offer), a.tools)
            with vault_turn.bind(turn, a):
                self.assertIsNone(vault_turn.offer(a, None))
            turn._ctx.event_metadata = json.loads(json.dumps(meta))
            with vault_turn.bind(turn, a):
                self.assertIsNone(vault_turn.offer(a, None))


if __name__ == "__main__":
    unittest.main()
