"""A-Z vault: mediated HTTPS use, exec programs, provisioning, status.

Agent never receives a value: every path returns status/redacted output only.
"""
import base64
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from plugins.hermes_vault.consumer import redact, validate_https_use, VaultError
from plugins.hermes_vault.provision import doctor, provision_plan
from plugins.hermes_vault import vault_status


class TestAz(unittest.TestCase):
    def test_redact_exact_and_base64(self):
        v = "sk-live-SECRET123"
        out = redact(f"key={v} b64={base64.b64encode(v.encode()).decode()}", [v])
        self.assertNotIn(v, out)
        self.assertNotIn("SECRET123", out)
        self.assertIn("[vault]", out)

    def test_https_use_validation(self):
        ok = validate_https_use({"secret": "ctx", "url": "https://api.example.org/v1/x",
                                 "method": "POST", "purpose": "capture", "auth": "bearer"})
        self.assertEqual(ok.origin, "https://api.example.org")
        for bad in [
            {"secret": "ctx", "url": "http://api.example.org/", "method": "GET", "purpose": "x"},
            {"secret": "ctx", "url": "https://127.0.0.1/admin", "method": "GET", "purpose": "x"},
            {"secret": "ctx", "url": "https://169.254.169.254/latest", "method": "GET", "purpose": "x"},
            {"secret": "ctx", "url": "https://api.example.org/?k=1", "method": "GET", "purpose": "x"},
            {"secret": "bad name!", "url": "https://api.example.org/", "method": "GET", "purpose": "x"},
        ]:
            with self.assertRaises(VaultError):
                validate_https_use(bad)

    def test_provision_plan_and_doctor(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = provision_plan(origin="https://vault.example.org", owner_id="111",
                                  bot_id="222", gateway_user="hermes",
                                  vault_user="hermes-vault", base=tmp)
            self.assertEqual(plan["config"]["origin"], "https://vault.example.org")
            self.assertIn("hermes-vault.service", plan["units"])
            self.assertEqual(plan["gateway_env"]["HERMES_VAULT_ORIGIN"],
                             "https://vault.example.org")
            names = {c["name"]: c["ok"] for c in doctor(plan, env={})}
            self.assertIs(names["config_written"], False)

    def test_status_unconfigured_is_explicit(self):
        saved = {k: os.environ.pop(k) for k in list(os.environ)
                 if k.startswith("HERMES_VAULT_")}
        try:
            s = vault_status()
        finally:
            os.environ.update(saved)
        self.assertTrue(s["exists"])
        self.assertFalse(s["configured"])
        self.assertTrue(s["missing"])


if __name__ == "__main__":
    unittest.main()


class TestMediatedExec(unittest.TestCase):
    def test_exec_approval_then_repeat_value_never_returned(self):
        import asyncio
        from plugins.hermes_vault.broker import MediatedBroker
        from plugins.hermes_vault.store import Store, initialize
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            initialize(tmp)
            store = Store(tmp)
            link = store.new("ctx-key", "token")
            ident, token = link.split("#")
            store.action(ident, token, "fill", "sk-SECRET-value-123")
            broker = MediatedBroker(store, "https://vault.example.org", {},
                {"echoer": {"argv": ["/bin/sh", "-c", "echo got:$MYKEY"],
                            "env": {"MYKEY": "{{vault:ctx-key}}"},
                            "purpose": "prove redaction"}}, allow_same_uid_exec=True)
            first = asyncio.run(broker.dispatch(
                {"op": "exec", "program": "echoer", "args": []}))
            self.assertEqual(first["status"], "approval needed")
            # owner approves in Mini App (repeat = allow this program)
            with store.tx() as c:
                row = c.execute("SELECT id FROM requests WHERE op='approve' "
                                "AND done IS NULL").fetchone()
            # token is only in the link; recover via issue path is impossible,
            # so approve through mini session is covered by existing suite.
            # Here: grant directly as repeat-approval would, then re-dispatch.
            with store.tx() as c:
                c.execute("INSERT OR IGNORE INTO grants VALUES (?,?,?,?,?)",
                          ("ctx-key", 1, "exec", "echoer", "program use"))
            second = asyncio.run(broker.dispatch(
                {"op": "exec", "program": "echoer", "args": []}))
            self.assertEqual(second["status"], "accepted")
            self.assertNotIn("sk-SECRET-value-123", second["output"])
            self.assertIn("[vault]", second["output"])


class TestProvisionEnablesPlugin(unittest.TestCase):
    """Provisioning must enable the hermes_vault plugin in the gateway
    profile config, or the gateway never loads the vault_* tools and the
    agent truthfully says no Vault tool exists."""

    def _plan(self, tmp, home):
        return provision_plan(origin="https://vault.example.org", owner_id="111",
                              bot_id="222", gateway_user="hermes",
                              vault_user="hermes-vault", base=tmp,
                              hermes_home=str(home))

    def test_apply_plan_enables_plugin_and_doctor_sees_it(self):
        from pathlib import Path

        from plugins.hermes_vault.provision import apply_plan

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            (home / "config.yaml").write_text(
                "plugins:\n  enabled:\n    - critique\n", encoding="utf-8")
            plan = self._plan(tmp, home)
            names = {c["name"]: c["ok"] for c in doctor(plan, env={})}
            self.assertIs(names["plugin_enabled"], False)
            done = apply_plan(plan)
            self.assertTrue(any("plugin enabled" in line for line in done), done)
            text = (home / "config.yaml").read_text(encoding="utf-8")
            self.assertIn("hermes_vault", text)
            self.assertIn("critique", text)  # existing enables preserved
            names = {c["name"]: c["ok"] for c in doctor(plan, env={})}
            self.assertIs(names["plugin_enabled"], True)
            # Idempotent: second apply does not duplicate the entry.
            apply_plan(plan)
            text = (home / "config.yaml").read_text(encoding="utf-8")
            self.assertEqual(text.count("hermes_vault"), 1)

    def test_apply_plan_respects_disabled_list(self):
        from pathlib import Path

        from plugins.hermes_vault.provision import apply_plan

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            (home / "config.yaml").write_text(
                "plugins:\n  disabled:\n    - hermes_vault\n", encoding="utf-8")
            plan = self._plan(tmp, home)
            done = apply_plan(plan, manage_system=False)
            self.assertTrue(any("plugin enabled" in line for line in done), done)
            names = {c["name"]: c["ok"] for c in doctor(plan, env={})}
            self.assertIs(names["plugin_enabled"], True)


class TestProvisionOnePass(unittest.TestCase):
    def test_apply_repairs_stale_wiring_and_doctor_verifies_exact_values(self):
        import json
        from pathlib import Path

        from plugins.hermes_vault.provision import apply_plan

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "profile"
            home.mkdir()
            (home / "config.yaml").write_text(
                "plugins:\n  enabled:\n    - critique\n  disabled:\n    - hermes_vault\n",
                encoding="utf-8")
            (home / ".env").write_text(
                "KEEP_ME=1\nHERMES_VAULT_ORIGIN=https://stale.example.org\n",
                encoding="utf-8")
            etc = root / "etc/hermes-vault"
            etc.mkdir(parents=True)
            (etc / "config.json").write_text(json.dumps({
                "origin": "https://stale.example.org",
                "telegram_owner_id": "999", "telegram_bot_id": "888",
                "programs": {"rea": {"argv": ["/bin/true"]}},
                "consumers": {"x": {"route": "GET"}},
            }), encoding="utf-8")
            (etc / "gateway.env").write_text(
                "HERMES_VAULT_ORIGIN=https://stale.example.org\n", encoding="utf-8")
            plan = provision_plan(
                origin="https://9120-example.instabox.tech", owner_id="111",
                bot_id="222", gateway_user="hermes", vault_user="hermes-vault",
                base=tmp, hermes_home=str(home), behind_tls_proxy=True,
                listen_host="127.0.0.1", listen_port=9120)
            done = apply_plan(plan, manage_system=False)
            cfg = json.loads((etc / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["origin"], "https://9120-example.instabox.tech")
            self.assertEqual(cfg["telegram_owner_id"], "111")
            self.assertEqual(cfg["telegram_bot_id"], "222")
            self.assertTrue(cfg["behind_tls_proxy"])
            self.assertEqual(cfg["listen_host"], "127.0.0.1")
            self.assertEqual(cfg["listen_port"], 9120)
            self.assertIn("rea", cfg["programs"])
            self.assertIn("x", cfg["consumers"])
            profile_env = (home / ".env").read_text(encoding="utf-8")
            self.assertIn("KEEP_ME=1", profile_env)
            self.assertIn("HERMES_VAULT_ORIGIN=https://9120-example.instabox.tech", profile_env)
            self.assertIn("HERMES_VAULT_OWNER_ID=111", profile_env)
            self.assertIn("HERMES_VAULT_BOT_ID=222", profile_env)
            self.assertIn(f"HERMES_VAULT_PROFILE_HOME={home}", profile_env)
            self.assertNotIn("stale.example.org", profile_env)
            self.assertTrue((root / "etc/systemd/system/hermes-vault.service").exists())
            self.assertTrue(any("gateway profile env" in line for line in done), done)
            checks = {c["name"]: c["ok"] for c in doctor(plan, env={})}
            for name in ("config_values", "gateway_env_file", "gateway_profile_env",
                         "plugin_enabled", "tls_proxy_loopback"):
                self.assertIs(checks[name], True, name)
            self.assertNotIn("tls_cert", checks)

    def test_client_config_falls_back_to_provisioned_gateway_env(self):
        from pathlib import Path

        from plugins.hermes_vault.client import configured

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "gateway.env"
            env_file.write_text(
                "HERMES_VAULT_SOCKET=/run/hermes-vault/control.sock\n"
                "HERMES_VAULT_ORIGIN=https://vault.example.org\n"
                "HERMES_VAULT_APP_NAME=vault\n"
                "HERMES_VAULT_OWNER_ID=111\n"
                "HERMES_VAULT_BOT_ID=222\n"
                "HERMES_VAULT_PROFILE_HOME=/home/hermes/.hermes\n",
                encoding="utf-8")
            values = configured(env={}, gateway_env_path=str(env_file))
            self.assertEqual(values["HERMES_VAULT_ORIGIN"], "https://vault.example.org")
            self.assertEqual(values["HERMES_VAULT_PROFILE_HOME"], "/home/hermes/.hermes")
