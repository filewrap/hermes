# Hermes Vault — How to Use

Limits first: Vault code is complete; three things only you/host can do —
(1) BotFather Mini App registration, (2) DNS + TLS for the Vault origin,
(3) Android test with a disposable value. Everything else is automated
by the provision command. Full design: `VAULT-BIBLE.md` beside this file.

## Requirements (Instabox host specific)

- Instabox box with systemd supervision (`Restart=always` unit is
  generated; free-plan cooldown thaw must restart Vault with gateway).
- Two distinct non-root OS users: gateway user (agent) and vault user
  (sidecar). Optional third `exec_user` for program consumers.
  One-UID box = Vault refuses, doctor names it. No workaround claimed.
- One HTTPS origin, e.g. `https://vault.<your-domain>`, DNS to the box,
  TLS cert+key on host (or reverse-proxy TLS pass-through to an
  unprivileged internal port).
- BotFather: Mini App for the existing Hermes bot, title **Vault**,
  short name `vault`, URL `https://vault.<your-domain>/mini-app`.
- Disk: negligible (SQLite + key). Python deps already pinned:
  `cryptography`, `aiohttp`.
- Single non-multiplexed Hermes profile.

## Setup (host, once — one command)

Run as root from the Hermes checkout. Only origin, owner ID and bot ID are
required; gateway user defaults to `SUDO_USER`, profile home is inferred,
Vault/exec users are created if missing, the store is initialized as the
Vault user, stale config/env values are repaired, the gateway profile
`.env` and plugin enable are written, the systemd unit is installed and
started, and the gateway is restarted. Re-running is idempotent and
preserves operator programs/consumers and unrelated profile env lines.

Direct TLS:

```sh
python -m plugins.hermes_vault.service provision \
  --origin https://vault.example.org \
  --owner-id 6802929470 --bot-id <numeric bot id>
# TLS files must exist at /etc/hermes-vault/server-chain.pem + server.key
```

Behind a TLS-terminating host proxy (Instabox): no cert files, sidecar
listens plain HTTP on `127.0.0.1:9120` only, external origin stays HTTPS:

```sh
python -m plugins.hermes_vault.service provision \
  --origin https://9120-<host>.instabox.tech \
  --owner-id 6802929470 --bot-id <numeric bot id> \
  --behind-tls-proxy
```

Doctor afterwards needs no repeated flags — it derives origin/owner/bot
from the provisioned files and verifies exact config, gateway env,
profile env, plugin enable, users, store, socket and service:

```sh
python -m plugins.hermes_vault.service doctor
```

Doctor prints every requirement OK/MISS by name. `botfather_mini_app`
goes OK when `HERMES_VAULT_BOTFATHER_DONE=1` is set after registration.

## Daily use (owner)

- Store a secret: fresh private DM to Hermes — "Save a new service
  token in Vault", name it. Open Vault card → paste value in Mini App.
  Never paste values in chat.
- Approve use: Mini App shows secret, site/program, action →
  **Allow once**, **Allow this site/program**, or **Deny**.
- Rotate: "Rotate my token in Vault" → new local value, one copy in
  Mini App, all grants cleared. Change it at the real service yourself.
- See items: "Open Vault" or ask Hermes to list Vault items (names
  only, never values).

## Daily use (agent)

- `vault_status` — exists/configured/missing pieces.
- `vault_list` — names, kinds, allowed sites, last used.
- `vault_https` — `{secret, url, method, purpose, auth}` where auth is
  `bearer`, `basic` (+username), or `header:<Name>`. New origin needs
  owner approval; collect allow-once result via `vault_receipt`.
  Example Context.dev: secret `context-dev`, url
  `https://api.context.dev/...`, auth `bearer`.
- `vault_programs` / `vault_exec` — run config-defined programs with
  secrets injected into the child env. Example config:

```json
"programs": {
  "rea-capture": {
    "argv": ["/usr/bin/node", "/opt/hermes/plugins/uinalogy/rea_web/capture.mjs"],
    "env": {"CONTEXT_DEV_API_KEY": "{{vault:context-dev}}"},
    "args": true, "timeout": 300,
    "purpose": "REA-Web capture with Context.dev key"
  }
},
"exec_user": "hermes-vault-exec"
```

The agent never sees the key in any of these. If a destination echoes
it, output is redacted; transformed echoes are a stated limit in the
bible §0.

## Troubleshooting

- Agent says it has no Vault tool → re-run the one provision command
  (idempotent): it repairs plugin enable, profile env, canonical gateway
  env and service state together, then restarts the gateway. The plugin
  client and Telegram card also fall back to the provisioned gateway env
  file, so a gateway process env missing `HERMES_VAULT_*` no longer
  un-wires Vault by itself.
- Agent says Vault missing pieces → `vault_status` names them; run
  doctor on host. Vault exists in code always; unconfigured is a list.
- Approval card not opening → fresh DM request; links are single-use
  and expire (fill 7 days, use 15 minutes).
- Exec refused → set `exec_user` (recommended) or explicitly
  `allow_same_uid_exec: true` knowing same-UID child can read the store.
- HTTPS refused → private/loopback destinations and redirects are
  blocked by design; check origin approval and method grant.
