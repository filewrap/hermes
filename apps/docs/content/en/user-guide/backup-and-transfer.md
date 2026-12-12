---
sidebar_position: 8
title: "Backup & Transfer"
description: "Back up your whole agent, or replace a Hermes Cloud agent with it, from Settings"
---

# Backup & Transfer

**Settings ▸ Backup & Transfer** in Hermes Desktop (and the Webapp) does two things:

- **Back up** saves your whole agent to one file.
- **Transfer to Hermes Cloud** replaces one of your Hermes Cloud agents with this agent. You can undo it.

On a Webapp that Hermes Cloud itself serves, the section is called **Backup** and has only the backup. That tab already is a cloud agent.

## Back up

**Back up** runs [`hermes backup`](../reference/cli-commands.md#hermes-backup) on the agent Settings is showing, then asks where to save the zip. The zip holds the whole Hermes home: every agent, memory, persona, skills, conversations, scheduled jobs, settings, and your keys and logins (`.env`, `auth.json`). Keep it private. To restore it, run `hermes import <zip>`.

## Transfer to Hermes Cloud

1. Sign in to Nous Portal if the section asks you to. It then lists your Hermes Cloud agents.
2. Pick the agent to replace.
3. Read what gets replaced and what the agent keeps, tick **I understand this replaces &lt;agent&gt;**, and click **Replace &lt;agent&gt;**.

Hermes checks that the cloud agent can receive a transfer (one older than this feature says it needs a Hermes update), backs up this agent, copies the backup to the cloud agent a few megabytes at a time, and the cloud agent restores it with `hermes import --keep-host --messaging-off --routines-paused`. Once its gateway has finished what it was doing, and before it changes anything, the cloud agent backs itself up. That backup is the undo point. **Cancel** is there while backing up and copying; once the restore has started it cannot be stopped, so the button goes away.

**What comes over:** memory, persona (SOUL.md), skills, conversations, scheduled jobs, every agent, settings, and your API keys and logins (other than Nous Portal). It replaces the agent: what the backup does not have is removed. An agent that only exists on the cloud side stays as it is. Never removed: the cloud agent's workspace and its own dotfiles (`.ssh`, `.gitconfig`, `.config`).

**What the cloud agent keeps:** its Nous Portal sign-in, its model and provider, its Hermes Cloud tools (web, images, voice), its dashboard sign-in, and its scheduler settings. Hermes Cloud set these up, and they already work there.

**Messaging bots** (Telegram, Discord, Slack…) come over with their tokens, allowlists and settings, but switched off on the cloud agent: a bot token can only be used by one running Hermes at a time, so this computer keeps answering. The done screen names the bots that came over switched off. When you're ready, switch each one over on the **Messaging** page: off on this computer, on for the cloud agent. Undo puts the cloud agent's own bots back as they were.

**Routines** (scheduled jobs) come over paused on the cloud agent, before it can run them, so each one keeps running on this computer only. The done screen says how many it paused, when there were any. When you're ready, move each one on the **Routines** page: pause it on this computer, resume it on the cloud agent. A routine the transfer paused starts at its next scheduled time when you resume it there; runs it missed while paused are not caught up. Jobs that were already paused stay paused and resume the way they always have.

**Undo** on the done screen restores the cloud agent from its undo point, and removes what the transfer added. If a transfer fails part-way, the error screen offers **Undo** as well as **Retry**; Undo always uses the first undo point, taken before anything changed. **Start again** goes back to the agent list.

**Signing in from the Webapp:** the Webapp uses this install's own Nous Portal sign-in (Settings ▸ Providers). If the browser is on another computer, the sign-in to the cloud agent ends on an address that computer can't open; paste that address into the field the section shows to finish.

**New cloud agent** opens Nous Portal, where you create one. Hermes Desktop cannot create agents yet; `hermes cloud transfer --new` can (below).

## From the command line

On a computer with no screen, such as a VPS, `hermes cloud` does the same transfer over SSH. It uses this install's Nous Portal sign-in. If you signed in before this command existed, sign in once more with `hermes auth add nous` and keep **Open, create and start your Hermes Cloud machines** ticked on the Connect screen.

```bash
hermes cloud list                          # your Hermes Cloud agents
hermes cloud transfer                      # pick one to replace, or create a new one
hermes cloud transfer --agent my-agent     # replace this cloud agent
hermes cloud transfer --new my-agent       # create a cloud agent and move into it
hermes cloud undo --agent my-agent --archive <undo point>
```

What comes over and what the cloud agent keeps are the same as above: bots arrive switched off, routines arrive paused, and the cloud agent backs itself up first. The command prints that undo point and the exact `hermes cloud undo` line when it finishes, or when a restore fails part-way. A stopped or sleeping cloud agent is started first. `--new` checks with Nous Portal that your team can create an agent, says what it costs a day, and waits for the new agent to be running before it copies anything. `--yes` skips the confirmation, for scripts.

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
