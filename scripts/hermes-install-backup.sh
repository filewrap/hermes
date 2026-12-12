#!/usr/bin/env bash
# One-click Hermes install + restore on a fresh machine.
#
#   bash hermes-install-backup.sh
#
# Asks which backup backend holds your backup, installs the dependencies,
# clones the fork, runs `hermes backup setup` for that backend (it asks for
# the backend's own settings and verifies them with a real test cycle before
# saving anything), downloads the latest snapshot, decrypts it, unpacks it,
# and starts the gateway.
#
# The backend credentials and the one backup master password are asked for
# by `hermes backup setup` itself; this script never writes them anywhere.
set -euo pipefail

FORK_URL="${HERMES_FORK_URL:-https://github.com/filewrap/hermes-agent.git}"
INSTALL_DIR="${HERMES_INSTALL_DIR:-$HOME/hermes-agent}"
BACKENDS="b2 huggingface drive s3 wasabi gcs oracle dropbox onedrive sftp minio mongodb"

say() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

# --- pick a backend ---------------------------------------------------------
say "Hermes backup backends: $BACKENDS"
printf 'Which backend holds your backup? '
read -r BACKEND
case " $BACKENDS " in
    *" $BACKEND "*) ;;
    *) die "unknown backend '$BACKEND'; pick one of: $BACKENDS" ;;
esac

# --- install dependencies ---------------------------------------------------
if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update -qq
    sudo apt-get install -y git python3 restic rclone openssh-client
elif command -v brew >/dev/null 2>&1; then
    brew install git python3 restic rclone openssh
else
    for tool in git python3 restic rclone; do
        command -v "$tool" >/dev/null 2>&1 || die "$tool is required but not installed"
    done
fi

# --- clone the fork -----------------------------------------------------------
if [ -d "$INSTALL_DIR/.git" ]; then
    say "Using existing checkout at $INSTALL_DIR"
    git -C "$INSTALL_DIR" pull --ff-only
else
    git clone "$FORK_URL" "$INSTALL_DIR"
fi
cd "$INSTALL_DIR"

# --- provision the Hermes environment -----------------------------------------
# `activate` builds the PM environment (and the `hermes` command) if needed.
# shellcheck disable=SC1091
if [ -f ./activate ]; then
    . ./activate
fi
if command -v hermes >/dev/null 2>&1; then
    HERMES_BIN="hermes"
elif [ -x .venv/bin/python ]; then
    HERMES_BIN=".venv/bin/python -m hermes_cli.main"
else
    HERMES_BIN="python3 -m hermes_cli.main"
fi

# --- set up the backend, restore, start ---------------------------------------
# Setup asks for the backend's own settings and runs a real backup+restore
# test cycle before saving anything; nothing is saved until it passes.
# MongoDB needs no extra tool: pymongo ships with Hermes.
$HERMES_BIN backup setup "$BACKEND" || die "backend setup failed; fix the values above and run this script again"
$HERMES_BIN restore --from "$BACKEND" --force || die "restore failed (see the reason above); fix it and run this script again"
say "Restore complete. Starting the gateway…"
if $HERMES_BIN gateway start; then
    if $HERMES_BIN gateway status >/dev/null 2>&1; then
        say "Done. Your agent is restored on this machine and the gateway is running."
    else
        say "Restore complete, but the gateway status could not be confirmed; check it with: hermes gateway status"
    fi
else
    say "Restore complete, but the gateway did not start automatically; start it with: hermes gateway start"
fi
