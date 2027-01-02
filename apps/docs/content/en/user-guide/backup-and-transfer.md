---
sidebar_position: 8
title: "Backup & Transfer"
description: "Back up your whole agent, or copy your agents into your Hermes Cloud machine, from Settings"
---

# Backup & Transfer

**Settings ▸ Backup & Transfer** in Hermes Desktop (and the Webapp) does two things:

- **Back up** saves your whole agent to one file.
- **Transfer to Hermes Cloud** copies this computer's agents into your Hermes Cloud machine, beside the agents already there. You can undo it.

On a Webapp that Hermes Cloud itself serves, the section is called **Backup** and has only the backup. That tab already is a cloud agent.

## Back up

**Back up** runs [`hermes backup`](../reference/cli-commands.md#hermes-backup) on the agent Settings is showing, then asks where to save the zip. The zip holds the whole Hermes home: every agent, memory, persona, skills, conversations, scheduled jobs, settings, and your keys and logins (`.env`, `auth.json`). Keep it private. To restore it, run `hermes import <zip>`.

## Transfer to Hermes Cloud

**Why move to Hermes Cloud?** The section opens with the short answer:

- Always on: your agents keep working, answering and running scheduled jobs when this computer is asleep or off.
- Seamless on the mobile app: chat with the same agents, history included, from your phone.
- Same agents everywhere: Desktop, web and mobile all talk to one place.
- Your computer stays as it is: the transfer copies your agents, it doesn't move them away.

1. Sign in to Nous Portal if the section asks you to. It then lists your Hermes Cloud machines.
2. Pick the cloud machine.
3. **Agents to copy** lists every agent (profile) on this computer, by its display name, all ticked. Untick any you want to leave here.
4. An agent whose name the cloud machine already uses gets a rename field, filled in with a free name: `<name>-<this computer>`, and for your default agent its display name (the cloud machine always has its own `default`). **Copy** stays off until every chosen name is free on the cloud machine and used only once.
5. Click **Copy N agents to &lt;cloud&gt;**.

Hermes checks the cloud machine can receive agents side by side (an older one says it needs a Hermes update, and is never replaced instead), packs the chosen agents on this computer, copies the pack a few megabytes at a time, and the cloud machine adds each one as a **new** agent under the name you chose. Nothing on the cloud machine is replaced or merged into, and nothing on this computer changes. The cloud machine checks each name again as it adds it: if another agent took the name meanwhile, that one agent is not added (nothing of it is written) and the done screen says so; the others still arrive.

**What comes with each agent:** its memory, persona (SOUL.md), skills, chats (its own `state.db`, copied consistently even while it is in use), scheduled jobs, settings and its API keys (`.env`). The cloud machine's own Nous sign-in, Tool Gateway and Hermes settings are never overwritten: those `.env` names are dropped from the copy.

**What stays here:** sign-ins (`auth.json`, OAuth logins). A sign-in's refresh token can be used only once, so a copy would break the sign-in on this computer. The done screen lists the providers each copied agent was signed in to, so you can sign in again on the cloud machine. Logs, caches and this computer's own machine state never come either.

**Messaging bots** (Telegram, Discord, Slack…) come with their tokens and settings, but switched off on the new agents: a bot token can only be used by one running Hermes at a time, so this computer keeps answering. When you're ready, switch each one over on the **Messaging** page: off here, on there.

**Scheduled jobs** arrive paused on the new agents, so each keeps running on this computer only. When you're ready, pause it here and resume it on the cloud machine. The cloud machine's own agents keep their bots and jobs as they are.

The cloud machine's running gateway starts serving each new agent as soon as it is added; it is not restarted.

**Undo** on the done screen removes exactly the agents this transfer added, and nothing else on the cloud machine. An agent you deleted and made again under the same name since is kept.

**One import at a time:** the cloud machine keeps a record of its own imports in its `backups/` folder. While one runs (a copy of agents, a whole-agent replace from `hermes cloud transfer --replace`, or an undo), it refuses another. A request retried after a lost answer finds the copy it already started instead of starting a second one.

**Signing in from the Webapp:** the Webapp uses this install's own Nous Portal sign-in (Settings ▸ Providers). If the browser is on another computer, the sign-in to the cloud machine ends on an address that computer can't open; paste that address into the field the section shows to finish.

**New cloud agent** opens Nous Portal, where you create one. Hermes Desktop cannot create agents yet; `hermes cloud transfer --new` can (below).

## From the command line

On a computer with no screen, such as a VPS, `hermes cloud` does the same over SSH. It uses this install's Nous Portal sign-in. If you signed in before this command existed, sign in once more with `hermes auth add nous` and keep **Open, create and start your Hermes Cloud machines** ticked on the Connect screen.

```bash
hermes cloud list                                   # your Hermes Cloud agents
hermes cloud transfer                               # pick a cloud machine, copy every agent into it
hermes cloud transfer --agent my-cloud              # copy every agent into this one
hermes cloud transfer --agent my-cloud --only work --only default=laptop   # only these, default renamed
hermes cloud transfer --new my-cloud                # create a cloud agent and copy into it
hermes cloud undo --agent my-cloud --transfer <id>  # remove the agents that transfer added
```

It lists each agent and the name it gets, and asks before copying. In a terminal, an agent whose name the cloud machine already uses is asked for a new name, with a free suggestion as the default. With `--yes` (or without a terminal) such a collision is refused until you name it with `--only NAME=NEWNAME`. When it finishes it prints where the agents went, which bots it switched off and jobs it paused, the sign-ins to redo on the cloud machine, and the exact `hermes cloud undo --transfer` line. If the cloud machine stops answering after the copy was sent, it prints `The transfer stopped: ... It may still have added agents.` and the same undo line all the same: the command chose the run's id before sending, so the undo finds that copy (and does nothing if it never arrived).

### Replacing the whole cloud agent

`hermes cloud transfer --replace` is the older transfer: it replaces the whole cloud agent with this Hermes ([`hermes import --keep-host`](../reference/cli-commands.md#--keep-host-replace-an-agent-but-keep-its-hosts-setup)), keeping the cloud agent's Nous sign-in, model and provider, Hermes Cloud tools and scheduler settings. The cloud agent backs itself up first and the command prints `hermes cloud undo --agent <agent> --archive <undo point>`. Desktop no longer offers it.

To do it by hand instead:
```bash
hermes backup -o my-agent.zip                 # on this computer
# copy my-agent.zip to the cloud agent, then on it:
hermes import my-agent.zip --keep-host        # prints the undo point
hermes import <undo point> --force --keep-host   # undo
```

[`hermes import --keep-host`](../reference/cli-commands.md#--keep-host-replace-an-agent-but-keep-its-hosts-setup) lists exactly what it keeps.

## Remote backends

The same zip can go to a remote backend and come back from it, so a new machine can fetch your agent without the zip file changing hands. One password locks every backend: the restic repository password, and the snapshot-encryption password for the git backends. Keep it somewhere safe; losing it means the backup can never be opened.

```bash
hermes backup setup b2        # ask for that backend's own settings, verify, save
hermes backup --upload b2     # full backup, then upload it
hermes backup --list b2       # snapshots stored on that backend
hermes restore --from b2      # download the latest snapshot and import it
hermes restore --from b2 --snapshot <id>   # a specific snapshot
```

Setup asks only for that backend's own values, then runs a real test cycle — a small backup, a restore, a byte-for-byte compare — and refuses to save anything until it passes. Settings and secrets for each backend live in one entry in `backup-remotes.json` (mode 0600) in the Hermes home; the master password is never stored — it resolves per run from `HERMES_BACKUP_PASSWORD`, the file named by `HERMES_BACKUP_PASSWORD_FILE`, or an interactive prompt. The engine is [restic](https://restic.net/) wherever the backend speaks S3, rclone or SFTP, and git where the backend is git.

| Backend | What setup asks for |
|---------|---------------------|
| `b2` — [Backblaze B2](https://www.backblaze.com/cloud-storage) | endpoint, region, bucket, application key ID + application key |
| `huggingface` — [Hugging Face](https://huggingface.co/) dataset repo | repo (`owner/name`), branch, token ([tokens page](https://huggingface.co/settings/tokens)) |
| `drive` — [Google Drive](https://drive.google.com/) via [rclone](https://rclone.org/) | rclone remote name, remote path |
| `s3` — [AWS S3](https://aws.amazon.com/s3/) | endpoint, region, bucket, access key ID + secret access key |
| `wasabi` — [Wasabi](https://wasabi.com/) | endpoint, region, bucket, access key ID + secret access key |
| `gcs` — [Google Cloud Storage](https://cloud.google.com/storage/) | endpoint, region, bucket, HMAC access key ID + secret |
| `oracle` — [Oracle Object Storage](https://www.oracle.com/cloud/storage/object-storage/) | endpoint, region, bucket, access key ID + secret access key |
| `dropbox` — [Dropbox](https://www.dropbox.com/) via [rclone](https://rclone.org/) | rclone remote name, remote path |
| `onedrive` — [OneDrive](https://www.microsoft.com/en-us/microsoft-365/onedrive/online-cloud-storage) via [rclone](https://rclone.org/) | rclone remote name, remote path |
| `sftp` — any SSH server | host, username, remote path, port, private key file (empty: ssh agent) |
| `minio` — [MinIO](https://min.io/) (self-hosted) | endpoint, region, bucket, access key ID + secret access key |
| `mongodb` — [MongoDB](https://www.mongodb.com/) database (GridFS) | connection string, database name, bucket name |

For the rclone backends, create the remote first with `rclone config`; setup checks it exists before verifying. For the git and MongoDB backends the snapshot is encrypted before it leaves the machine, so the repo or database never holds a readable copy; a snapshot over 100 MB needs `git-lfs` ([git-lfs.com](https://git-lfs.com/)).

### If a restore fails

Restore verifies the archive before it touches your live data, so a failed restore never leaves a half-restored home behind. Every failure says what went wrong and what to do:

| What you see | What it means | What to do |
|---|---|---|
| Wrong backup password — the password does not unlock this backup. | The password is not the one the backup was locked with. | Run the restore again with the password you chose at setup. If you no longer know it, the backup cannot be opened — make a fresh backup from the old machine. |
| No backup found in … yet — nothing has ever been uploaded there. | The backend is set up but holds no snapshot. | Run `hermes backup --upload <backend>` on the old machine first. |
| The … credentials were rejected. | The key or token was refused by the backend. | Run `hermes backup setup <backend>` again with the right key or token. |
| Could not reach … | Network problem, or the server is down. | Check the connection and that the server is up, then run the restore again. |
| The downloaded snapshot failed its checksum … | The download was interrupted or the stored copy is damaged. | Run the restore again; nothing was changed. |
| The stored snapshot is damaged and cannot be opened. | The stored copy is corrupt. | Re-upload a fresh backup from the old machine. |
| The gateway is running … and holds your Hermes data. | The gateway has `state.db` and the live config open. | Stop it with `hermes gateway stop`, then run the restore again. |
| This backup was made by Hermes X, but this machine runs Hermes Y. | The backup is newer than this install. | Update Hermes first (`hermes update`), then restore again. |
| Error: backup archive is damaged …; nothing was restored. | A file inside the zip fails its CRC. | Re-upload a fresh backup from the old machine. |

State is restored safely: `state.db` is page-restored into the live file, never copied over a running database, and the gateway is revived after a successful restore. A backup made by an older Hermes restores fine.

### One-click install on a new machine

`scripts/hermes-install-backup.sh` asks which backend holds the backup, installs the dependencies, clones the fork, runs `hermes backup setup` for that backend, downloads the latest snapshot, decrypts it, unpacks it, and starts the gateway.
