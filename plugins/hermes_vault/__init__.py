"""Hermes Vault plugin: a real vault the agent can use but never read.

The agent stores secrets by name (owner fills the value in the Telegram
Mini App, never in chat), then uses them anywhere through store-mediated
HTTPS requests or config-defined programs. The value moves Vault ->
destination/process only. There is no tool, operation or endpoint that
returns a value to the agent, and the agent cannot take a key itself:
the store, master key and decryption live in a sidecar under a distinct
OS user, reachable only through a peer-credential-checked Unix socket.

Full design: VAULT-BIBLE.md in this folder. How to use: HOW-TO-USE.md.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .client import call, configured

_CTX = None


def vault_status():
    """Exists always; configured only when every named piece is present."""
    env = configured()
    missing = [k for k, v in env.items() if not v]
    socket_path = env.get("HERMES_VAULT_SOCKET", "")
    live = bool(socket_path) and Path(socket_path).exists()
    if socket_path and not live:
        missing.append("sidecar socket (service not running)")
    return {"exists": True, "configured": not missing and live,
            "missing": missing, "origin": env.get("HERMES_VAULT_ORIGIN", ""),
            "note": "Vault exists in code; missing pieces are host setup, "
                    "see plugins/hermes_vault/HOW-TO-USE.md"}


def _json(result):
    return json.dumps(result)


def _status_tool(args, **kw):
    return _json(vault_status())


def _list_tool(args, **kw):
    return _json(call({"op": "list"}))


def _https_tool(args, **kw):
    action = {"op": "https_use"}
    for k in ("secret", "url", "method", "purpose", "auth", "username",
              "body", "content_type"):
        if args.get(k) not in (None, ""):
            action[k] = args[k]
    return _json(call(action, timeout=60))


def _exec_tool(args, **kw):
    return _json(call({"op": "exec", "program": args.get("program", ""),
                       "args": args.get("args") or []}, timeout=960))


def _receipt_tool(args, **kw):
    return _json(call({"op": "receipt", "receipt": args.get("receipt", "")}))


def _programs_tool(args, **kw):
    return _json(call({"op": "programs"}))


TOOLS = [
    ("vault_status", {}, _status_tool,
     "Vault exists/configured status with named missing setup pieces."),
    ("vault_list", {}, _list_tool,
     "List Vault secret names, kinds, allowed sites, last used. Never values."),
    ("vault_https", {
        "secret": {"type": "string"}, "url": {"type": "string"},
        "method": {"type": "string"}, "purpose": {"type": "string"},
        "auth": {"type": "string",
                 "description": "bearer | basic | header:<Name>"},
        "username": {"type": "string"}, "body": {"type": "string"},
        "content_type": {"type": "string"}},
     _https_tool,
     "Use a Vault secret in an HTTPS request performed by Vault itself. "
     "Owner approves each new origin in the Mini App. Returns status and "
     "redacted body; the value never reaches the agent."),
    ("vault_exec", {
        "program": {"type": "string"},
        "args": {"type": "array", "items": {"type": "string"}}},
     _exec_tool,
     "Run a config-defined program with Vault secrets injected into its "
     "environment by the sidecar. Returns exit code and redacted output."),
    ("vault_receipt", {"receipt": {"type": "string"}}, _receipt_tool,
     "Collect the result of an owner-approved Vault use by receipt id."),
    ("vault_programs", {}, _programs_tool,
     "List config-defined Vault programs and their purposes."),
]


def register(ctx) -> None:
    global _CTX
    _CTX = ctx
    for name, props, handler, desc in TOOLS:
        ctx.register_tool(
            name=name, toolset="vault",
            schema={"name": name, "description": desc,
                    "parameters": {"type": "object", "properties": props}},
            handler=handler, description=desc, emoji="\U0001f510",
        )
