#!/usr/bin/env bash
# install-hermes.sh — Restore a Hermes backup onto a fresh machine.
#
#   ./install-hermes.sh [--dir ~/hermes-agent] [--backend b2|hf|drive] [--non-interactive]
#
# Steps: install base tools (+ restic for B2, rclone for Drive) → clone the
# private fork filewrap/hermes-agent (SSH key, else GitHub token over HTTPS)
# → install Hermes from the checkout (`source ./activate`, `hermes --version`)
# → prompt for backend + credentials + master password, write
# ~/.hermes/backup-remotes.json (0600) → `hermes restore --from <backend>`
# (latest snapshot) → `hermes gateway ensure`.
#
# Install steps verified against website/docs/user-guide/switching-to-source.md
# §3, CONTRIBUTING.md "PM developer environment", and README.md "Quick Install".
# Config schema + password env verified against the parallel remote-backup
# feature's hermes_cli/backup_remote/config.py (untracked, in progress):
# {"version": 1, "backends": {...}} at <HERMES_HOME>/backup-remotes.json
# (0600), master password via HERMES_BACKUP_PASSWORD env. The CLI wiring
# (`hermes restore`, `hermes backup setup` / `--upload` / `--list`) does NOT
# exist yet in this checkout — the restore step fails until it lands.
#
# Secrets are never echoed, logged, or written anywhere except
# backup-remotes.json (0600) and the transient environment of the restore
# command itself. No flag or env var below carries a default credential.
set -euo pipefail

REPO_SSH="git@github.com:filewrap/hermes-agent.git"
REPO_HTTPS="https://github.com/filewrap/hermes-agent.git"
DIR="$HOME/hermes-agent"
BACKEND="${HERMES_BACKUP_BACKEND:-}"
NON_INTERACTIVE=0
HERMES_HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
CONFIG_FILE="$HERMES_HOME_DIR/backup-remotes.json"

# Credentials collected at runtime (never defaults, never logged).
B2_ENDPOINT=""; B2_REGION=""; B2_BUCKET=""; B2_KEY_ID=""; B2_APP_KEY=""
HF_REPO=""; HF_TOKEN=""; DRIVE_REMOTE=""; DRIVE_PATH=""; MASTER_PASSWORD=""

die() { printf 'install-hermes: error: %s\n' "$*" >&2; exit 1; }
info() { printf 'install-hermes: %s\n' "$*"; }
has_cmd() { command -v "$1" >/dev/null 2>&1; }

usage() {
    cat <<'EOF'
Usage: install-hermes.sh [--dir PATH] [--backend b2|hf|drive] [--non-interactive]

  --dir PATH          Checkout directory (default: ~/hermes-agent).
  --backend NAME      Backup backend: b2, hf, or drive. No default; without
                      this flag you are prompted (unless --non-interactive).
  --non-interactive   Read everything from the environment, never prompt.
                      Required: HERMES_BACKUP_BACKEND, HERMES_BACKUP_PASSWORD,
                      plus per backend — b2: HERMES_BACKUP_ENDPOINT,
                      HERMES_BACKUP_REGION, HERMES_BACKUP_BUCKET,
                      HERMES_BACKUP_KEY_ID, HERMES_BACKUP_APPLICATION_KEY;
                      hf: HERMES_BACKUP_HF_REPO, HERMES_BACKUP_HF_TOKEN;
                      drive: HERMES_BACKUP_DRIVE_REMOTE, HERMES_BACKUP_DRIVE_PATH.
                      GitHub token for a private HTTPS clone, when no SSH key
                      works: HERMES_GITHUB_TOKEN (or GITHUB_TOKEN).
  -h, --help          Show this help.
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dir) [ "$#" -ge 2 ] || die "--dir needs a path"; DIR="$2"; shift 2 ;;
        --dir=*) DIR="${1#--dir=}"; shift ;;
        --backend) [ "$#" -ge 2 ] || die "--backend needs b2, hf, or drive"; BACKEND="$2"; shift 2 ;;
        --backend=*) BACKEND="${1#--backend=}"; shift ;;
        --non-interactive) NON_INTERACTIVE=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown argument: $1 (see --help)" ;;
    esac
done

case "$BACKEND" in
    ""|b2|hf|drive) ;;
    *) die "--backend must be b2, hf, or drive (got: $BACKEND)" ;;
esac

# --- prompts ---------------------------------------------------------------
prompt_value() { # $1=var name, $2=prompt text
    local _val
    printf '%s: ' "$2" >&2
    IFS= read -r _val || die "input aborted"
    [ -n "$_val" ] || die "empty value for $2"
    printf -v "$1" '%s' "$_val"
}

prompt_secret() { # $1=var name, $2=prompt text (input hidden)
    local _val
    read -rsp "$2: " _val || die "input aborted"
    printf '\n' >&2
    [ -n "$_val" ] || die "empty value for $2"
    printf -v "$1" '%s' "$_val"
}

prompt_password_twice() {
    local _p1 _p2
    while true; do
        read -rsp "Master password: " _p1 || die "input aborted"; printf '\n' >&2
        read -rsp "Master password (again): " _p2 || die "input aborted"; printf '\n' >&2
        [ -n "$_p1" ] || { info "password must not be empty."; continue; }
        [ "$_p1" = "$_p2" ] || { info "passwords do not match; try again."; continue; }
        MASTER_PASSWORD="$_p1"; return 0
    done
}

require_env() { # $1=var name; records it missing instead of dying at once
    [ -n "${!1:-}" ] || MISSING+=("$1")
}

# --- OS / package install --------------------------------------------------
OS="$(uname -s)"
case "$OS" in
    Linux) [ -r /etc/os-release ] && . /etc/os-release; [ "${ID:-}" = ubuntu ] || [ "${ID:-}" = debian ] || die "only Debian/Ubuntu Linux is supported (found: ${ID:-unknown})" ;;
    Darwin) ;;
    *) die "unsupported OS: $OS (Debian/Ubuntu Linux primary, macOS if trivial)" ;;
esac

if [ "$(id -u)" -eq 0 ]; then SUDO=""; elif has_cmd sudo; then SUDO="sudo"; else
    die "need root or sudo to install packages"
fi

# Run a command with sudo when needed; "$SUDO" must never expand to an empty
# word (bash would try to execute "" as a command).
run_priv() { if [ -n "$SUDO" ]; then "$SUDO" "$@"; else "$@"; fi; }

apt_install() { # apt install, or false so the caller can fall back
    DEBIAN_FRONTEND=noninteractive run_priv apt-get update -qq \
        && DEBIAN_FRONTEND=noninteractive run_priv apt-get install -y -qq "$@" >/dev/null
}

install_base_deps() {
    if [ "$OS" = Darwin ]; then
        has_cmd git || die "install git first (Xcode Command Line Tools: xcode-select --install)"
        has_cmd python3 || die "install python3 first (brew install python)"
        has_cmd brew || die "Homebrew is required on macOS for restic/rclone (https://brew.sh)"
        return 0
    fi
    if ! apt_install git git-lfs python3 curl jq unzip ca-certificates bzip2; then
        die "apt failed to install git/python3/curl/jq — fix apt and re-run"
    fi
    for t in git python3 curl jq; do
        has_cmd "$t" || die "required tool missing after install: $t"
    done
}

arch_name() { # amd64 | arm64
    case "$(uname -m)" in x86_64) echo amd64 ;; aarch64|arm64) echo arm64 ;;
        *) die "unsupported CPU architecture: $(uname -m)" ;; esac
}

install_restic() {
    has_cmd restic && return 0
    info "installing restic (B2 backend)..."
    if [ "$OS" = Darwin ]; then brew install restic || die "brew failed to install restic"; fi
    if [ "$OS" = Linux ] && apt_install restic; then :; else
        local tag ver url tmp
        tag="$(curl -fsSL https://api.github.com/repos/restic/restic/releases/latest | jq -r .tag_name)"
        ver="${tag#v}"
        url="https://github.com/restic/restic/releases/download/${tag}/restic_${ver}_linux_$(arch_name).bz2"
        tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' RETURN
        curl -fsSL -o "$tmp/restic.bz2" "$url" && bunzip2 "$tmp/restic.bz2" \
            || die "could not download/unpack restic $tag"
        run_priv install -m 0755 "$tmp/restic" /usr/local/bin/restic \
            || die "could not install restic to /usr/local/bin"
    fi
    has_cmd restic || die "restic install did not produce a restic binary"
}

install_rclone() {
    has_cmd rclone && return 0
    info "installing rclone (Drive backend)..."
    if [ "$OS" = Darwin ]; then brew install rclone || die "brew failed to install rclone"; fi
    if [ "$OS" = Linux ] && apt_install rclone; then :; else
        local tmp
        tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' RETURN
        curl -fsSL -o "$tmp/rclone.zip" "https://downloads.rclone.org/rclone-current-linux-$(arch_name).zip" \
            && (cd "$tmp" && unzip -q rclone.zip) || die "could not download/unpack rclone"
        run_priv install -m 0755 "$tmp"/rclone-*/rclone /usr/local/bin/rclone \
            || die "could not install rclone to /usr/local/bin"
    fi
    has_cmd rclone || die "rclone install did not produce an rclone binary"
}

# --- clone -----------------------------------------------------------------
clone_repo() {
    [ -e "$DIR" ] && [ -n "$(ls -A "$DIR" 2>/dev/null)" ] \
        && die "checkout directory already exists and is not empty: $DIR (remove it or pass --dir)"
    local have_key=0
    for k in "$HOME"/.ssh/id_ed25519 "$HOME"/.ssh/id_rsa "$HOME"/.ssh/id_ecdsa "$HOME"/.ssh/id_ed448; do
        [ -f "$k" ] && have_key=1
    done
    if [ "$have_key" -eq 1 ] && GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=15" \
            git ls-remote "$REPO_SSH" HEAD >/dev/null 2>&1; then
        info "cloning $REPO_SSH over SSH..."
        git clone "$REPO_SSH" "$DIR" || die "SSH clone failed"
        return 0
    fi
    local token="${HERMES_GITHUB_TOKEN:-${GITHUB_TOKEN:-}}"
    if [ -z "$token" ]; then
        [ "$NON_INTERACTIVE" -eq 1 ] && die "SSH clone failed and no token in environment (set HERMES_GITHUB_TOKEN)"
        prompt_secret token "GitHub personal access token (repo scope, for the private fork)"
    fi
    info "cloning over HTTPS with a token (token is not stored or echoed)..."
    local askpass
    askpass="$(mktemp)"; chmod 700 "$askpass"
    printf '#!/bin/sh\nprintf "%%s\\n" "${HERMES_GITHUB_TOKEN:-}"\n' > "$askpass"
    trap 'rm -f "$askpass"' RETURN
    HERMES_GITHUB_TOKEN="$token" GIT_ASKPASS="$askpass" \
        git clone "https://x-access-token@github.com/filewrap/hermes-agent.git" "$DIR" \
        || die "HTTPS clone failed — check the token has access to filewrap/hermes-agent"
}

# --- install Hermes from the checkout ---------------------------------------
install_hermes() {
    cd "$DIR" || die "cannot enter $DIR"
    # Canonical source install (switching-to-source.md §3, CONTRIBUTING.md):
    # activation runs the PM bootstrap itself and defines `hermes` for this shell.
    # `--` ends options so this script's own flags are not read by activate.
    # shellcheck disable=SC1091
    source ./activate -- || die "source ./activate failed"
    if ! hermes --version >/dev/null 2>&1; then
        # Missing-dependency repair, switching-to-source.md Troubleshooting.
        info "hermes did not come up; running python -m pm.cli install and retrying..."
        python -m pm.cli install || die "python -m pm.cli install failed"
        hermes --version || die "hermes still not working after pm install"
    fi
    hermes --version
}

# --- backend credentials ----------------------------------------------------
# Fail fast in non-interactive mode: every required variable is checked
# before any package is installed or anything is cloned.
check_non_interactive_env() {
    [ "$NON_INTERACTIVE" -eq 1 ] || return 0
    MISSING=()
    require_env HERMES_BACKUP_PASSWORD
    case "$BACKEND" in
        b2) for v in HERMES_BACKUP_ENDPOINT HERMES_BACKUP_REGION HERMES_BACKUP_BUCKET \
                HERMES_BACKUP_KEY_ID HERMES_BACKUP_APPLICATION_KEY; do require_env "$v"; done ;;
        hf) for v in HERMES_BACKUP_HF_REPO HERMES_BACKUP_HF_TOKEN; do require_env "$v"; done ;;
        drive) for v in HERMES_BACKUP_DRIVE_REMOTE HERMES_BACKUP_DRIVE_PATH; do require_env "$v"; done ;;
    esac
    if [ "${#MISSING[@]}" -gt 0 ]; then
        printf 'install-hermes: error: missing required environment variable(s) for --non-interactive:\n' >&2
        printf '  %s\n' "${MISSING[@]}" >&2
        exit 2
    fi
}

collect_credentials() {
    if [ "$NON_INTERACTIVE" -eq 1 ]; then
        MASTER_PASSWORD="$HERMES_BACKUP_PASSWORD"
        case "$BACKEND" in
            b2) B2_ENDPOINT="$HERMES_BACKUP_ENDPOINT"; B2_REGION="$HERMES_BACKUP_REGION"
                B2_BUCKET="$HERMES_BACKUP_BUCKET"; B2_KEY_ID="$HERMES_BACKUP_KEY_ID"
                B2_APP_KEY="$HERMES_BACKUP_APPLICATION_KEY" ;;
            hf) HF_REPO="$HERMES_BACKUP_HF_REPO"; HF_TOKEN="$HERMES_BACKUP_HF_TOKEN" ;;
            drive) DRIVE_REMOTE="$HERMES_BACKUP_DRIVE_REMOTE"; DRIVE_PATH="$HERMES_BACKUP_DRIVE_PATH" ;;
        esac
        return 0
    fi
    case "$BACKEND" in
        b2)
            prompt_value B2_ENDPOINT "B2 endpoint (e.g. s3.us-east-005.backblazeb2.com)"
            prompt_value B2_REGION "B2 region (e.g. us-east-005)"
            prompt_value B2_BUCKET "B2 bucket"
            prompt_value B2_KEY_ID "B2 key ID"
            prompt_secret B2_APP_KEY "B2 application key" ;;
        hf)
            prompt_value HF_REPO "Hugging Face dataset repo (user/hermes-backup)"
            prompt_secret HF_TOKEN "Hugging Face token" ;;
        drive)
            prompt_value DRIVE_REMOTE "rclone remote name"
            prompt_value DRIVE_PATH "Drive path in that remote" ;;
    esac
    prompt_password_twice
}

# --- config file -------------------------------------------------------------
write_config() {
    mkdir -p "$HERMES_HOME_DIR" || die "cannot create $HERMES_HOME_DIR"
    # Values travel to python through the environment of this one process only.
    HERMES_CFG_BACKEND="$BACKEND" \
    HERMES_CFG_B2_ENDPOINT="$B2_ENDPOINT" HERMES_CFG_B2_REGION="$B2_REGION" \
    HERMES_CFG_B2_BUCKET="$B2_BUCKET" HERMES_CFG_B2_KEY_ID="$B2_KEY_ID" \
    HERMES_CFG_B2_APP_KEY="$B2_APP_KEY" \
    HERMES_CFG_HF_REPO="$HF_REPO" HERMES_CFG_HF_TOKEN="$HF_TOKEN" \
    HERMES_CFG_DRIVE_REMOTE="$DRIVE_REMOTE" HERMES_CFG_DRIVE_PATH="$DRIVE_PATH" \
    python3 - "$CONFIG_FILE" <<'PYEOF'
import json, os, sys

backend = os.environ["HERMES_CFG_BACKEND"]
backends = {}
if backend == "b2":
    backends["b2"] = {
        "endpoint": os.environ["HERMES_CFG_B2_ENDPOINT"],
        "region": os.environ["HERMES_CFG_B2_REGION"],
        "bucket": os.environ["HERMES_CFG_B2_BUCKET"],
        "key_id": os.environ["HERMES_CFG_B2_KEY_ID"],
        "application_key": os.environ["HERMES_CFG_B2_APP_KEY"],
    }
elif backend == "hf":
    backends["hf"] = {
        "repo": os.environ["HERMES_CFG_HF_REPO"],
        "token": os.environ["HERMES_CFG_HF_TOKEN"],
        "branch": "main",
    }
elif backend == "drive":
    backends["drive"] = {
        "remote": os.environ["HERMES_CFG_DRIVE_REMOTE"],
        "path": os.environ["HERMES_CFG_DRIVE_PATH"],
    }
else:
    raise SystemExit(f"unknown backend: {backend}")
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump({"version": 1, "backends": backends}, f, indent=2)
    f.write("\n")
PYEOF
    chmod 0600 "$CONFIG_FILE" || die "cannot chmod $CONFIG_FILE"
    info "wrote $CONFIG_FILE (mode 0600)"
}

# --- main --------------------------------------------------------------------
main() {
    if [ -z "$BACKEND" ]; then
        if [ "$NON_INTERACTIVE" -eq 1 ]; then
            die "missing required environment variable: HERMES_BACKUP_BACKEND (b2, hf, or drive)"
        fi
        printf 'Backup backend (b2/hf/drive): ' >&2
        IFS= read -r BACKEND || die "input aborted"
        case "$BACKEND" in b2|hf|drive) ;; *) die "backend must be b2, hf, or drive" ;; esac
    fi
    check_non_interactive_env

    install_base_deps
    clone_repo
    install_hermes
    collect_credentials

    case "$BACKEND" in
        b2) install_restic ;;
        drive)
            install_rclone
            rclone listremotes 2>/dev/null | grep -qx "${DRIVE_REMOTE}:" \
                || die "rclone remote '$DRIVE_REMOTE' is not configured — run 'rclone config' first"
            ;;
    esac

    write_config

    info "restoring latest snapshot from $BACKEND..."
    # The restore command resolves the master password from
    # HERMES_BACKUP_PASSWORD (backup_remote/config.py: resolve_master_password),
    # so the password is handed over in this one command's environment only.
    case "$BACKEND" in
        b2)
            # The restic backend reads credentials from the config file; these
            # env vars additionally cover a restic subprocess inheriting them.
            _host="${B2_ENDPOINT#https://}"; _host="${_host#http://}"; _host="${_host%/}"
            HERMES_BACKUP_PASSWORD="$MASTER_PASSWORD" \
                AWS_ACCESS_KEY_ID="$B2_KEY_ID" AWS_SECRET_ACCESS_KEY="$B2_APP_KEY" \
                RESTIC_PASSWORD="$MASTER_PASSWORD" RESTIC_REPOSITORY="s3:${_host}/${B2_BUCKET}" \
                hermes restore --from b2 \
                || die "hermes restore --from b2 failed — Hermes home was NOT repopulated; fix the error above and re-run"
            ;;
        hf|drive)
            HERMES_BACKUP_PASSWORD="$MASTER_PASSWORD" hermes restore --from "$BACKEND" \
                || die "hermes restore --from $BACKEND failed — Hermes home was NOT repopulated; fix the error above and re-run"
            ;;
    esac

    # `ensure` attaches to a running gateway or starts one if none serves this
    # profile, installing/replacing no service (hermes_cli/subcommands/gateway.py).
    # `gateway start` is NOT used: it only starts an already-installed
    # systemd/launchd service.
    info "starting gateway if needed..."
    hermes gateway ensure --json --timeout 120 \
        || die "hermes gateway ensure failed — restore succeeded, but the gateway did not start"

    cat <<EOF

Done.
  Restored: latest $BACKEND snapshot into $HERMES_HOME_DIR
  Checkout: $DIR
  Config:   $CONFIG_FILE (0600)
  Gateway:  running — check with: hermes gateway status
  Chat:     hermes
  Note:     new shells need: source $DIR/activate
  Persist across reboots with: hermes gateway install && hermes gateway start
EOF
}

main "$@"
