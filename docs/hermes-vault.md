# Vault for Hermes · Telegram Mini App

Vault is optional and private. There are no Hermes slash commands, automatic invocations, menu changes, model-visible launch links, or system prompt changes. Provider credentials and existing `.env` files are untouched.

## Use Vault

In a new, unquoted DM to Hermes, say **“Open Vault”**, **“Save a new service token in Vault”**, **“Use Vault to check my account”**, or **“Rotate my token in Vault.”** Name the item and, for use, the configured consumer if needed. Do not put the value in the DM. Clear, single-intent wording is deliberate: forwarded messages, quoted replies, edited/scheduled turns and text copied into another tool do not authorize Vault. The model may clarify non-secret details if needed; a clarification's reply should restate the explicit Vault request in a fresh DM.

The agent invokes a turn-local `vault` function. A private Telegram message then offers a native **Open Vault** button and the linked word **Vault**. Either opens the same previously requested operation. Telegram verifies the current owner before the Mini App displays anything private. Add/paste the real value only in this Mini App. Secrets, browser sessions, raw launch data, and credentialed response bodies never become model tool results. If you paste a real value into Telegram chat anyway, this integration cannot remove it from Telegram history, recall it from a model, or make it safe; revoke/rotate it separately.

An **Add** request opens one password field for an item alias; supported kinds are bearer token and HTTP Basic login. The pending action is not stored as a secret until you explicitly submit. A **Use** request shows the exact operator-configured HTTPS origin, GET/HEAD path, method and purpose. You must tap **Allow once** on every credentialed request. The broker never follows redirects, uses arbitrary caller URLs or shell commands, or returns destination response content. A 2xx proves that HTTP accepted the request, not that a business operation succeeded. **Rotate** generates a different local value, invalidates older approvals, and offers one copy within the current authenticated Mini App. It does not change a credential on the remote service. If that session closes or expires before copy, rotate again. No payment/card/note storage, arbitrary credential export, clipboard bridge, remote password changing, or model-facing raw-value API.

Metadata-only list, audit and allowed consumer discovery require their own explicit requests. An unknown send or remote-use outcome is not retried automatically.

## Installation (automated provisioning; owner steps named)

Provision and doctor automate config, unit, gateway env and store init; BotFather Mini App, DNS/TLS and the Android test remain owner/host steps. Full design `plugins/hermes_vault/VAULT-BIBLE.md`, usage `plugins/hermes_vault/HOW-TO-USE.md`. Mediated HTTPS use (`vault_https`) and config-defined programs (`vault_exec`) let the agent use secrets anywhere; the value never reaches the agent.

Use one non-multiplexed Hermes profile and a Linux Vault process running under a distinct, non-root OS account. Use the repo's pinned `cryptography` and `aiohttp`; no separate encryption implementation or bot token is installed in the sidecar. Give neither the model nor its shell, browser, worker, sudo/container capabilities or plugins access to the gateway UID, private Unix socket, database, key, or service environment. The gateway UID and its code are trusted. Never set the isolation flag on an installation where model tools can directly act as that UID. The service cannot prove how a host is configured.

Initialize once, under the Vault identity:

```sh
python -m plugins.hermes_vault.service init /var/lib/hermes-vault
```

The encrypted DB is mode 0600, the key file 0400, and the safe directory 0700. Keep them outside the web root and backup/access tiers separate. The operator sets the control socket parent to owner Vault plus dedicated gateway group (0710 or 0750); the Vault account needs permission to set that group on the socket. Root/service-owned config is not group/world-writable. Example, illustrative values only:

```json
{
  "origin":"https://vault.example.org",
  "listen_host":"0.0.0.0","listen_port":443,
  "data_dir":"/var/lib/hermes-vault",
  "socket":"/run/hermes-vault/control.sock",
  "gateway_uid":1201,"gateway_gid":1202,
  "telegram_owner_id":"111","telegram_bot_id":"222",
  "server_cert":"/etc/hermes-vault/server-chain.pem",
  "server_key":"/etc/hermes-vault/server.key",
  "isolated_gateway_confirmed":true,
  "consumers":{
    "forge-check":{
      "secret":"forge-status","kind":"token","auth":"bearer",
      "method":"GET","url":"https://api.example.org/account/status",
      "purpose":"Check service account status"
    }
  }
}
```

Use the exact canonical HTTPS origin with no trailing slash (omit the default port). The web listener terminates TLS; if necessary, use unprivileged internal port with TLS pass-through. Do not expose the Unix control socket through HTTP. Restrict egress to configured trusted destinations, and disable request/response tracing, access paths in telemetry, key logging and core dumps. Existing release settings remain unchanged.

Register a named Telegram Mini App for the existing Hermes bot in BotFather. Use display title **Vault**, short name **vault** if accepted (or another registered short name), and URL **https://vault.example.org/mini-app**. Use that same origin for the inline button. In the trusted, isolated gateway environment, set `HERMES_VAULT_SOCKET`, `HERMES_VAULT_PROFILE_HOME`, `HERMES_VAULT_ORIGIN`, and `HERMES_VAULT_APP_NAME` (registered short name). Missing values, mismatched profile/owner, and unsupported environments fail closed.

Start the isolated owner service only after reviewing the candidate:

```sh
python -m plugins.hermes_vault.service serve /etc/hermes-vault/config.json
```

## Boundary and verification

The service verifies Telegram's documented Ed25519 signature and pinned production public key, owner ID, bot binding, 120-second launch timestamp and unique signed payload. Native WebView requires a signed query ID; the linked word requires the signed start parameter and a private launch context. The random operation identifier is tied to an original owner DM and usable only once; it is opaque, not itself authority. A browser gets an HttpOnly/Secure/SameSite cookie and a per-session form token after successful verification. Browser sessions are bounded to fifteen minutes, equal to the use-request expiry. Fill requests expire after seven days; a use request expires after 15 minutes. Reopening an already-bound action requires a fresh request. The owner bootstrap and secret entry pages are same-origin. No third-party script or Telegram sendData bridge exists; the secret form is a first-party HTTPS POST directly to Vault. Browser and OS clipboard behavior are outside the server's control.

Sources: [Telegram Mini Apps](https://core.telegram.org/bots/webapps), [MTProto Mini Apps](https://core.telegram.org/api/bots/webapps), [Telegram third-party initData verification](https://core.telegram.org/bots/webapps#validating-data-for-third-party-use).

Use disposable values to test: `python -m unittest discover -s tests/vault -v`. The suite can serialize and decode the pinned Telethon request and run a TLS-local integration. It is not a Telegram server or a physical Android WebView; before real secret use verify both entry points from the intended Android Telegram account, registration/origin, current signed payload, hardware keyboard/paste behavior, and local socket peer UID/host isolation. The managed development sandbox doubles AF_UNIX only in tests. Provisioning is automated with named owner steps; production enablement is the host deploy plus owner BotFather/Android proof.
