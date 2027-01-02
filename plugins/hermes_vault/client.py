"""Gateway-side Vault client over the Unix control socket.

The gateway (and therefore the agent) can only request operations. No
response from the sidecar ever contains a secret value.
"""

import http.client
import json
import os
import socket
from pathlib import Path

KEYS = ("HERMES_VAULT_SOCKET", "HERMES_VAULT_ORIGIN",
        "HERMES_VAULT_APP_NAME", "HERMES_VAULT_OWNER_ID",
        "HERMES_VAULT_BOT_ID", "HERMES_VAULT_PROFILE_HOME")
DEFAULT_GATEWAY_ENV = "/etc/hermes-vault/gateway.env"


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout=30):
        super().__init__("vault", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def _read_env_file(path):
    values = {}
    try:
        lines = Path(path).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key in KEYS:
            values[key] = value.strip().strip('"').strip("'")
    return values


def configured(env=None, gateway_env_path=None):
    """Resolve Vault wiring without a manual gateway-env step.

    Precedence: explicit/process environment, then the gateway profile
    ``.env`` provisioning writes, then the canonical provisioned
    ``/etc/hermes-vault/gateway.env``. Blank values never shadow a
    provisioned value. These are identifiers/paths, never secret values.
    """
    source = os.environ if env is None else env
    values = {k: "" for k in KEYS}
    values.update(_read_env_file(gateway_env_path or DEFAULT_GATEWAY_ENV))
    hermes_home = source.get("HERMES_HOME") or values.get(
        "HERMES_VAULT_PROFILE_HOME", "")
    if hermes_home:
        values.update(_read_env_file(Path(hermes_home) / ".env"))
    for key in KEYS:
        if source.get(key):
            values[key] = source[key]
    return values


def call(action, timeout=30):
    env = configured()
    missing = [k for k, v in env.items() if not v]
    if missing:
        return {"status": "not-configured", "missing": missing}
    body = json.dumps({"actor": env["HERMES_VAULT_OWNER_ID"],
                       "bot": env["HERMES_VAULT_BOT_ID"],
                       "action": action, "intent": action.get("op")}).encode()
    conn = _UnixHTTP(env["HERMES_VAULT_SOCKET"], timeout=timeout)
    try:
        conn.request("POST", "/command", body,
                     {"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = resp.read(65536)
        if resp.status != 200:
            return {"status": "unavailable", "http": resp.status}
        return json.loads(data)
    except (OSError, ValueError):
        return {"status": "unavailable",
                "detail": "sidecar not reachable on control socket"}
    finally:
        conn.close()
