"""Backend credential store and master-password resolution for remote backups.

Credentials live in ``<HERMES_HOME>/backup-remotes.json`` (mode 0600), one
entry per backend — the same trust model as ``.env`` and ``auth.json``: on
the user's machine, owner-only, never in the repo, never logged. The file
holds no default backend: the user picks one on every command.

The master password is never stored here. Each run resolves it from
``HERMES_BACKUP_PASSWORD``, from the file named by
``HERMES_BACKUP_PASSWORD_FILE`` (for scheduled runs), or from an interactive
prompt.
"""

from __future__ import annotations

import getpass
import json
import os
from pathlib import Path

from hermes_constants import get_default_hermes_root

from hermes_cli.backup_remote.errors import BackupRemoteError

CONFIG_FILENAME = "backup-remotes.json"
PASSWORD_FILENAME = "backup-password"
# All twelve backends, equal options, none the default. The CLI registry in
# hermes_cli.backup_backends is the same list in the same order.
BACKENDS = ("b2", "huggingface", "drive", "s3", "wasabi", "gcs", "oracle",
            "dropbox", "onedrive", "sftp", "minio", "mongodb")
_CONFIG_VERSION = 1


def config_path(hermes_home: Path | None = None) -> Path:
    """Path of the remote-backup credential file for *hermes_home*."""
    home = hermes_home or get_default_hermes_root()
    return Path(home) / CONFIG_FILENAME


def load_config(hermes_home: Path | None = None) -> dict:
    """Stored remote-backup config; ``{}`` when nothing was ever set up."""
    path = config_path(hermes_home)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupRemoteError(
            f"Remote backup config {path} is unreadable: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != _CONFIG_VERSION:
        raise BackupRemoteError(
            f"Remote backup config {path} has an unknown format; "
            "delete it and run `hermes backup setup` again")
    backends = data.get("backends")
    if backends is not None and not isinstance(backends, dict):
        raise BackupRemoteError(
            f"Remote backup config {path} has an unknown format; "
            "delete it and run `hermes backup setup` again")
    return data


def save_config(config: dict, hermes_home: Path | None = None) -> Path:
    """Write *config* atomically as mode 0600; return the file path."""
    if not isinstance(config, dict):
        raise BackupRemoteError("Remote backup config must be a JSON object")
    config = {"version": _CONFIG_VERSION, "backends": dict(config.get("backends", {}))}
    path = config_path(hermes_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{CONFIG_FILENAME}.tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise BackupRemoteError(f"Could not write remote backup config {path}: {exc}") from exc
    return path


def get_backend_config(name: str, hermes_home: Path | None = None) -> dict:
    """Stored credentials for backend *name*; error names the setup command."""
    if name not in BACKENDS:
        raise BackupRemoteError(
            f"Unknown backend {name!r}; backends are: {', '.join(BACKENDS)}")
    backends = load_config(hermes_home).get("backends", {})
    cfg = backends.get(name)
    if not isinstance(cfg, dict):
        raise BackupRemoteError(
            f"Backend {name!r} is not configured. Run `hermes backup setup` first.")
    return cfg


def save_password_file(password: str, hermes_home: Path | None = None) -> Path:
    """Store *password* in a mode-0600 file for scheduled runs; return its path."""
    home = hermes_home or get_default_hermes_root()
    path = Path(home) / PASSWORD_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{PASSWORD_FILENAME}.tmp-{os.getpid()}")
    try:
        tmp.write_text(password + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise BackupRemoteError(f"Could not write password file {path}: {exc}") from exc
    return path


def resolve_master_password(prompt: str = "Master backup password: ") -> str:
    """The run's master password: env, password file, or an interactive prompt."""
    env_password = os.environ.get(  # health: allow HX002 -- master-password credential, never a behavioural setting; resolved per run, never stored
        "HERMES_BACKUP_PASSWORD", "")
    if env_password:
        return env_password
    password_file = os.environ.get(  # health: allow HX002 -- pointer to the password file; same credential as above
        "HERMES_BACKUP_PASSWORD_FILE", "")
    if password_file:
        try:
            value = Path(password_file).expanduser().read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise BackupRemoteError(
                "Could not read password file "
                f"HERMES_BACKUP_PASSWORD_FILE={password_file}: {exc}") from exc
        if value:
            return value
        raise BackupRemoteError(
            f"Password file {password_file} is empty; set HERMES_BACKUP_PASSWORD "
            "or enter the password when prompted")
    try:
        value = getpass.getpass(prompt)
    except (EOFError, KeyboardInterrupt) as exc:
        raise BackupRemoteError("No master password given") from exc
    if not value:
        raise BackupRemoteError(
            "No master password given; set HERMES_BACKUP_PASSWORD or "
            "HERMES_BACKUP_PASSWORD_FILE to run without prompting")
    return value


def prompt_new_master_password() -> str:
    """Ask twice for a new master password; both entries must match."""
    first = resolve_master_password("New master backup password: ")
    try:
        second = getpass.getpass("Repeat master backup password: ")
    except (EOFError, KeyboardInterrupt) as exc:
        raise BackupRemoteError("No master password given") from exc
    if first != second:
        raise BackupRemoteError("Passwords do not match; run `hermes backup setup` again")
    return first
