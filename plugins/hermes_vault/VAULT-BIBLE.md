# Hermes Vault Bible

The complete design, inside the code it describes. If code and this file
disagree, that is a defect in one of them; fix both in the same change.

## 0. Limits first (read before anything else)

Intentional gaps and limits, stated before any claim:

1. **Code cannot create the owner's BotFather Mini App.** Registering a
   Mini App for the bot is an owner action in Telegram. Code prepares the
   URL, serves it, and verifies launches; the registration click is his.
2. **Code cannot create DNS or TLS for a domain the owner does not
   control.** Vault needs one canonical HTTPS origin. Instinct prepares
   the subdomain/redirect and certificate on the host; ownership of the
   domain is the owner's.
3. **A single-UID host cannot be made isolated by code.** If agent tools
   (shell, browser, workers) can act as the gateway UID, and the gateway
   UID can read the Vault store, the boundary does not exist. Vault
   refuses to start unless gateway and Vault are distinct non-root
   identities and isolation is confirmed; provisioning reports the
   requirement, it does not manufacture the attestation from two
   different username strings (doctor compares resolved UIDs).
4. **Redaction is not a boundary against a hostile destination or
   program.** Exact value, base64/base64url forms, `Bearer <value>`, and
   the Basic token are removed from returned output. A destination that
   transforms the value (hex, reversal, split halves, encryption) can
   return it in a form redaction cannot recognise. The boundary is that
   the agent never holds the value and every new destination needs owner
   approval — not that output filtering is perfect.
5. **DNS rebinding is mitigated, not eliminated.** Resolved addresses are
   checked public before connect; aiohttp resolves again at connect.
   Owner approval of the exact origin is the primary gate.
6. **Exec programs are config-defined and trusted.** A program template
   is operator configuration. With `exec_user` set, the child runs under
   a third identity via systemd-run and cannot read the store. Without
   it, exec is refused unless `allow_same_uid_exec` is explicitly set —
   same-UID exec can read every secret, and the config must say so out
   loud.
7. **Granted sites/programs are reusable by the agent without asking
   again.** That is the owner's "use anywhere" order. Grants are scoped
   (secret revision + route + origin/program + method class), audited,
   and cleared by rotation. There is no expiry and no revoke surface yet;
   rotation is the revoke.
8. **Short secrets are weak secrets.** A PIN-length value is recoverable
   from oracles no matter the design. Vault accepts 1–4096 bytes; the
   owner should store real tokens/passwords.
9. **Phone proof is the owner's.** Sandbox tests prove mechanism, not
   Android WebView behaviour. Disposable value first, both entry points.
10. **Vault does not change credentials on remote services.** Rotate
    changes the local value and offers one owner copy; changing the
    password at the service is a separate act.

## 1. What Vault is

A real vault: fit a secret in, take it out only into the thing that
consumes it, use it anywhere — while the agent never knows the value and
cannot take the key itself.

- **Fit/store:** owner pastes the value into the Telegram Mini App, never
  in chat. Agent asked for the item by name; agent receives "filled".
- **Take/use anywhere, two consumer paths:**
  - *Mediated HTTPS:* agent names secret + URL + method + purpose +
    auth style (bearer / basic / named header). Vault performs the
    request itself with the credential injected and returns status plus
    redacted body. Any HTTPS API works — Context.dev, GitHub, a bank
    status endpoint — with no per-service code.
  - *Program:* operator config defines a program template (absolute
    argv, env slots `{{vault:name}}`, cwd, timeout). Vault spawns it
    with secrets in the child's environment and returns exit code plus
    redacted output. This is how a key feeds a process (REA-Web's
    Context.dev key, git, curl wrappers) without the agent holding it.
  - *Operator consumers* (original design): fixed GET/HEAD routes in
    config, approval every time, status only. Still supported.
- **Agent never knows:** no tool, operation, endpoint, error, log line or
  audit row contains a value. Metadata only: name, kind, allowed sites,
  last used, use count.
- **Agent cannot take it itself:** decryption lives in a sidecar process
  under a distinct OS user. The agent/gateway reaches it only through a
  Unix socket with peer-credential check. There is no "show", "export",
  "copy to agent" or raw-value operation in the protocol — not gated,
  absent.

## 2. Why the agent cannot take the key (mechanism, not promise)

1. **Separate identity.** Sidecar runs as `hermes-vault`; gateway/agent
   as another user. Store directory 0700, DB 0600, master key 0400, all
   owned by the Vault user. The agent's shell cannot read them.
2. **No value-returning operation exists.** The control protocol ops are
   open/list/audit/consumers/fill/rotate/use/https_use/exec/programs/
   receipt. Every response is metadata, status, or redacted output.
   A prompt injection cannot invoke an operation that does not exist.
3. **Value moves Vault → destination/process only.** HTTPS: injected
   into the request inside the sidecar. Program: injected into the
   child's environment by the sidecar. The gateway socket response
   never carries it.
4. **Owner approval binds new destinations.** First use at an origin
   (per method) or program needs the owner in the Mini App: Allow once,
   Allow this site/program, or Deny. Approval binds secret revision;
   rotation invalidates every grant.
5. **Exactly-once claim.** A claim delivers the value to one consume
   attempt; replaying a claim fails in the audit transition.
6. **Audit without values.** Every fill, approval, denial, use and
   outcome is logged with name/route/origin/purpose — never the value.

What the agent *can* do: ask for a fill, list names, request a use,
collect a receipt. What it *cannot* do: read, print, copy, export,
guess-check offline, or widen a grant. Why: the value is not in its
process, its filesystem reach, or its protocol.

## 3. Encryption — is it needed, what exactly

Yes, and here is the honest scope. Encryption at rest protects the DB
file if it leaks (backup, disk image, copied file): without the master
key it is ciphertext. It does not protect against a live sidecar
compromise — nothing at rest can.

- **Envelope encryption:** per-item random 256-bit DEK encrypts the
  value with AES-256-GCM; the master key wraps the DEK, also
  AES-256-GCM. AAD binds name+kind+revision, so ciphertext cannot be
  transplanted between items or revisions.
- **Master key:** 32 random bytes, file mode 0400, Vault-user owned,
  outside any web root, generated at `init`, never transmitted.
- **Tokens in links:** only SHA-256 hashes stored; raw token exists
  only in the one-time link. Five wrong tries lock the request.
- **Telegram launch:** Ed25519 initData signature verified against
  Telegram's pinned production key, owner ID, bot binding, 120-second
  timestamp, replay digest unique in DB.
- **Sessions:** HttpOnly/Secure/SameSite=Strict cookie, per-session
  CSRF token, 15-minute bound equal to the approval request, no third-party script, CSP
  `default-src 'none'`, `Cache-Control: no-store` everywhere.
- **No home-grown crypto:** `cryptography` AESGCM and aiohttp TLS only.

User-needed encryption decisions: none for normal use. The owner never
handles keys. The one owner decision is backup: DB without master key
is useless, master key without DB is useless; back them up separately
or accept that host loss means re-filling every secret (recommended:
re-fill, secrets are revocable at their services).

## 4. Flows A–Z

### 4.1 Provision (automatic, with named owner steps)
One root command from the checkout —
`python -m plugins.hermes_vault.service provision --origin
https://vault.<domain> --owner-id … --bot-id …` (add
`--behind-tls-proxy` on Instabox) — creates Vault/exec users if missing,
initializes the store as the Vault user, repairs stale sidecar config and
gateway env to the exact origin/owner/bot, merges exact wiring into the
gateway profile `.env`, enables the plugin (removing a stale disabled
entry), writes/installs/starts the systemd unit, restarts the gateway,
then prints doctor. Re-running is idempotent; operator programs/consumers
and unrelated profile env lines survive. The plugin client and Telegram
card fall back to the provisioned gateway env file, so process-env absence
alone cannot un-wire Vault. `doctor` with no flags derives its inputs from
the provisioned files and verifies exact values. Owner steps remaining:
BotFather Mini App, DNS/TLS ownership, Android test.

### 4.2 Fill
Owner DM "Save a new service token in Vault" → turn-local tool → private
card with Open Vault button + linked word → Mini App verifies owner →
one password field → value POSTs same-origin to Vault → encrypted,
link consumed, agent sees "filled". Fill requests expire in 7 days.

### 4.3 Mediated HTTPS use
Agent calls `vault_https` (any chat/task, not only owner DM — approval
is the gate). New origin+method → approval card path: Mini App shows
secret name, site, action; owner Allow once / Allow this site / Deny.
Allow-once result is stored as a receipt the agent collects with
`vault_receipt`. Granted origin+method → runs immediately, audited.
SSRF guard: https only, no query/fragment/userinfo, literal and
resolved private addresses rejected, redirects never followed, header
names validated (Cookie/forwarding headers banned), body ≤32 KiB,
response read bounded, `auto_decompress=False`, output redacted.

### 4.4 Program use
Config `programs` templates only; agent supplies program name and, if
the template allows, trailing args (validated, no vault placeholders).
Every secret in the template needs its own grant/approval — adding a
secret to a template does not ride an old grant. Child env is minimal
(PATH/HOME/LANG plus template slots), own session/process group,
timeout kills the group, output redacted. `exec_user` runs the child
as a third identity via systemd-run with env passed by name, never in
argv. No `exec_user` and no explicit `allow_same_uid_exec` → refused.

### 4.5 Rotate / copy
Rotate generates a new local value, bumps revision, deletes grants,
invalidates pending requests, offers one owner copy inside the Mini
App session. After that: change-only, never show again.

### 4.6 Status / list / audit
`vault_status` always answers: exists, configured, named missing
pieces. Vault never again "does not exist" — unconfigured is a list,
not an absence. `vault_list` metadata; audit last 30 uses.

## 5. Agent surface (what Hermes sees)

Plugin `hermes_vault` registers: `vault_status`, `vault_list`,
`vault_https`, `vault_exec`, `vault_programs`, `vault_receipt`.
Fill/rotate/open stay on the owner-DM turn-local path (the value entry
point must be owner-initiated in a fresh private DM). Rate limit:
30 mediated calls/minute in the sidecar. Existence oracle note: a
rejected vs approval-needed response reveals whether a named secret
exists to a caller already able to call the gateway socket; names are
metadata the agent is allowed to list anyway.

## 6. Instabox requirements (owner's host, specific)

- Host is Instabox (free plan, inactivity cooldowns freeze the box;
  messages safe). The sidecar must be supervised: systemd unit with
  `Restart=always`, enabled, so cooldown thaw restarts Vault with the
  gateway. Provision writes exactly that unit.
- Disk was 90% (~2 GB free): Vault footprint is a small SQLite DB plus
  key; no media, no cache growth. Audit/pending rows expire/prune on
  issue; audit table itself grows one row per use — negligible.
- Distinct users on Instabox: if the box gives only one usable UID,
  Vault cannot honestly run there until a second identity exists.
  Doctor says so by name instead of starting insecurely.
- Port 443 binding by non-root unit uses
  `AmbientCapabilities=CAP_NET_BIND_SERVICE`; or terminate TLS at the
  existing reverse proxy and listen on an unprivileged internal port
  with TLS pass-through. Socket parent is `RuntimeDirectory=` so it
  survives reboot/cooldown.
- Domain: a subdomain of the owner's existing domain pointed at the
  box, cert via the host's existing TLS route; BotFather Mini App URL
  `https://vault.<domain>/mini-app`.
- Gateway env: socket, origin, app name, owner/bot IDs, profile home;
  restart gateway after setting. Single non-multiplexed profile.

## 7. Security rules (non-negotiable)

- Value never in chat, argv, logs, errors, audit, tool results, or
  Telegram messages. Env/stdin delivery only; temp files never.
- No show/export operation for anyone through the agent path. Owner
  copy exists only inside the authenticated Mini App, once, after
  rotate.
- Approval per new origin+method and per program, per secret revision.
- Fill/approval links single-use, TTL-bound, hash-stored, lockout at 5.
- Consumer output redacted (exact + base64 forms + Basic token) and
  truncated; redaction limits stated in §0.
- Config is operator-owned, not group/world-writable; programs and
  consumers in config are trusted operator definitions.
- Rate limits: login attempts, mediated calls.
- Unknown send/use outcome is never auto-retried.

## 8. Verification

`python -m unittest discover -s tests/vault` — store, wire, Mini App,
mediated exec approval+redaction, validation, provisioning, status.
Critic seated on the A-Z design 2027-01-01; findings fixed in the same
change (exec identity refusal, multi-secret approval, repeat choice,
method-scoped grants, receipt result, rate limit, kind check, header
bans, provision unit capabilities, doctor UID comparison) or recorded
as limits in §0. Live proof remains: host deploy, BotFather, Android
disposable-value test, then real secret.
