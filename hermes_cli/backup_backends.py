"""Multi-backend Hermes backup: 12 backends on the backup_remote core.

Every backend stores the same artifact — a zip snapshot of the Hermes home
(encrypted for git and MongoDB backends) — and every ``hermes backup setup``
refuses to save until a real backup+restore+byte-compare cycle passes against
that backend.

The core lives in :mod:`hermes_cli.backup_remote` and is reused, not
duplicated: credentials and settings live in ``backup-remotes.json`` (mode
0600, :mod:`hermes_cli.backup_remote.config`), the master password resolves
per run from ``HERMES_BACKUP_PASSWORD``, the password file, or a prompt
(never stored), and git and MongoDB snapshots are encrypted with the chunked
Fernet format in :mod:`hermes_cli.backup_remote.crypto`.

Backends that cannot work are not offered: Cloudflare R2 needs a card on
file, Telegram Saved Messages cannot bootstrap a restore on a fresh machine,
Storj is a 30-day trial only, and GitHub is not storage for backups — migration
data lives in storage or a database, never in a git repo.
"""

from __future__ import annotations

import contextlib
import getpass
import hashlib
import json
import os
import re
import shutil
import string
import subprocess
import tempfile
from argparse import Namespace
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote, urlparse

import gridfs
import pymongo
from bson.objectid import ObjectId

from hermes_cli.backup import run_backup, run_import, run_quick_backup
from hermes_cli.backup_remote import config as remote_config
from hermes_cli.backup_remote import crypto as remote_crypto
from hermes_cli.backup_remote.errors import BackupRemoteError
from hermes_constants import get_hermes_home

_SNAPSHOT_RE = re.compile(r"snapshot ([0-9a-f]+) saved")
_GIT_SNAPSHOT_DIR = "snapshots"
_LARGE_FILE_BYTES = 100 * 1024 * 1024


@dataclass(frozen=True)
class PromptSpec:
    """One value ``hermes backup setup`` collects for a backend.

    ``field`` is the key under the backend's entry in ``backup-remotes.json``.
    """

    field: str
    label: str
    secret: bool = False
    default: Optional[str] = None


@dataclass(frozen=True)
class BackendSpec:
    """One backup backend: how to reach it, and what it needs."""

    name: str
    kind: str  # restic-s3 | restic-rclone | restic-sftp | git | mongodb
    title: str
    blurb: str
    prompts: tuple[PromptSpec, ...] = ()
    repo_template: str = ""
    option_templates: tuple[str, ...] = ()
    git_template: Optional[str] = None
    env_map: dict[str, str] = field(default_factory=dict)

    def _derived(self, settings: dict[str, str]) -> dict[str, str]:
        derived = dict(settings)
        # Restic 0.16 has no ``s3.endpoint`` option (it rejects it as unknown),
        # so the endpoint rides in the repo URL, scheme and all: MinIO over
        # plain HTTP needs ``s3:http://host:port/bucket``; a bare hostname
        # (B2, AWS, Wasabi...) keeps restic's HTTPS default.
        endpoint = settings.get("endpoint", "")
        derived["endpoint_url"] = endpoint.rstrip("/") if endpoint else ""
        return derived

    def repo_url(self, settings: dict[str, str]) -> str:
        """The restic ``-r`` URL for this backend (empty for git backends)."""
        if self.kind == "git":
            return ""
        return _fill(self.repo_template, self._derived(settings), self.name)

    def restic_options(self, settings: dict[str, str]) -> list[str]:
        """Extra ``-o key=value`` flags for restic (skips empty optional fields)."""
        derived = self._derived(settings)
        options = []
        for template in self.option_templates:
            fields = [name for _, name, _, _ in _template_fields(template) if name]
            if any(not derived.get(name) for name in fields):
                continue
            options.append(_fill(template, derived, self.name))
        return options

    def restic_env(self, settings: dict[str, str]) -> dict[str, str]:
        """Environment restic needs (credentials only — never the password)."""
        env = {}
        for var, prompt_field in self.env_map.items():
            value = settings.get(prompt_field)
            if not value:
                raise ValueError(
                    f"backup backend {self.name!r} needs {prompt_field!r} "
                    f"(run `hermes backup setup {self.name}`)")
            env[var] = value
        return env

    def git_remote(self, settings: dict[str, str]) -> Optional[str]:
        """The git remote URL for git backends (None otherwise)."""
        if self.git_template is None:
            return None
        return _fill(self.git_template, self._derived(settings), self.name)


def _template_fields(template: str):
    return string.Formatter().parse(template)


def _fill(template: str, settings: dict[str, str], backend: str) -> str:
    try:
        return template.format(**settings)
    except KeyError as exc:
        raise ValueError(
            f"backup backend {backend!r} needs {exc.args[0]!r} "
            f"(run `hermes backup setup {backend}`)") from exc


def _s3_prompts(endpoint: Optional[str], region: Optional[str]) -> tuple[PromptSpec, ...]:
    return (
        PromptSpec("endpoint", "S3 endpoint host", default=endpoint),
        PromptSpec("region", "Region", default=region),
        PromptSpec("bucket", "Bucket name"),
        PromptSpec("access_key_id", "Access key ID", secret=True),
        PromptSpec("secret_access_key", "Secret access key", secret=True),
    )


_S3_OPTIONS = ("s3.region={region}",)
_S3_ENV = {"AWS_ACCESS_KEY_ID": "access_key_id", "AWS_SECRET_ACCESS_KEY": "secret_access_key"}

BACKENDS: dict[str, BackendSpec] = {
    "b2": BackendSpec(
        name="b2", kind="restic-s3", title="Backblaze B2",
        blurb="S3-compatible object storage; first 10 GB free, no card at signup.",
        prompts=_s3_prompts(None, None),
        repo_template="s3:{endpoint_url}/{bucket}",
        option_templates=_S3_OPTIONS, env_map=dict(_S3_ENV)),
    "s3": BackendSpec(
        name="s3", kind="restic-s3", title="AWS S3",
        blurb="Amazon S3 object storage.",
        prompts=_s3_prompts("s3.amazonaws.com", "us-east-1"),
        repo_template="s3:{endpoint_url}/{bucket}",
        option_templates=_S3_OPTIONS, env_map=dict(_S3_ENV)),
    "wasabi": BackendSpec(
        name="wasabi", kind="restic-s3", title="Wasabi",
        blurb="S3-compatible object storage.",
        prompts=_s3_prompts("s3.wasabisys.com", "us-east-1"),
        repo_template="s3:{endpoint_url}/{bucket}",
        option_templates=_S3_OPTIONS, env_map=dict(_S3_ENV)),
    "gcs": BackendSpec(
        name="gcs", kind="restic-s3", title="Google Cloud Storage",
        blurb="Google Cloud Storage via S3 interoperability (HMAC keys).",
        prompts=_s3_prompts("storage.googleapis.com", "us"),
        repo_template="s3:{endpoint_url}/{bucket}",
        option_templates=_S3_OPTIONS, env_map=dict(_S3_ENV)),
    "oracle": BackendSpec(
        name="oracle", kind="restic-s3", title="Oracle Object Storage",
        blurb="Oracle Cloud object storage via its S3-compatible endpoint.",
        prompts=_s3_prompts(None, "us-ashburn-1"),
        repo_template="s3:{endpoint_url}/{bucket}",
        option_templates=_S3_OPTIONS, env_map=dict(_S3_ENV)),
    "minio": BackendSpec(
        name="minio", kind="restic-s3", title="MinIO (self-hosted)",
        blurb="Self-hosted S3-compatible storage; runs on your own machine.",
        prompts=_s3_prompts("http://127.0.0.1:9000", "us-east-1"),
        repo_template="s3:{endpoint_url}/{bucket}",
        option_templates=_S3_OPTIONS,
        env_map=dict(_S3_ENV)),
    "drive": BackendSpec(
        name="drive", kind="restic-rclone", title="Google Drive",
        blurb="Google Drive through rclone (15 GB free, your Google login).",
        prompts=(
            PromptSpec("remote", "rclone remote name", default="drive"),
            PromptSpec("path", "Remote path", default="hermes-backup"),
        ),
        repo_template="rclone:{remote}:{path}"),
    "dropbox": BackendSpec(
        name="dropbox", kind="restic-rclone", title="Dropbox",
        blurb="Dropbox through rclone.",
        prompts=(
            PromptSpec("remote", "rclone remote name", default="dropbox"),
            PromptSpec("path", "Remote path", default="hermes-backup"),
        ),
        repo_template="rclone:{remote}:{path}"),
    "onedrive": BackendSpec(
        name="onedrive", kind="restic-rclone", title="OneDrive",
        blurb="Microsoft OneDrive through rclone.",
        prompts=(
            PromptSpec("remote", "rclone remote name", default="onedrive"),
            PromptSpec("path", "Remote path", default="hermes-backup"),
        ),
        repo_template="rclone:{remote}:{path}"),
    "huggingface": BackendSpec(
        name="huggingface", kind="git", title="Hugging Face dataset",
        blurb="A private dataset repo; 100 GB free, restore is a git clone.",
        prompts=(
            PromptSpec("repo", "Dataset repo (owner/name)"),
            PromptSpec("branch", "Branch", default="main"),
            PromptSpec("token", "Hugging Face token", secret=True),
        ),
        git_template="https://huggingface.co/datasets/{repo}"),
    "sftp": BackendSpec(
        name="sftp", kind="restic-sftp", title="SFTP server",
        blurb="Any server you can reach over SSH.",
        prompts=(
            PromptSpec("host", "Server hostname"),
            PromptSpec("username", "SSH username"),
            PromptSpec("path", "Remote path"),
            PromptSpec("port", "SSH port", default="22"),
            PromptSpec("key_file", "Private key file (empty: ssh agent)",
                       default=""),
        ),
        repo_template="sftp:{username}@{host}:{path}",
        option_templates=("sftp.port={port}", "sftp.private-key-file={key_file}")),
    "mongodb": BackendSpec(
        name="mongodb", kind="mongodb", title="MongoDB",
        blurb="A MongoDB database; the encrypted snapshot is stored with GridFS.",
        prompts=(
            PromptSpec("uri", "Connection string", secret=True,
                       default="mongodb://127.0.0.1:27017"),
            PromptSpec("database", "Database name", default="hermes-backup"),
            PromptSpec("bucket", "GridFS bucket name", default="hermes-backup"),
        )),
}


def get_backend(name: str) -> BackendSpec:
    """Return the spec for *name*, or raise naming what is offered."""
    try:
        return BACKENDS[name]
    except KeyError:
        raise ValueError(
            f"unknown backup backend {name!r}; supported backends are "
            + ", ".join(sorted(BACKENDS))) from None


def find_restic() -> Optional[str]:
    """Path of the restic binary, or None when it is not installed."""
    return shutil.which("restic")


def find_git() -> Optional[str]:
    """Path of the git binary, or None when it is not installed."""
    return shutil.which("git")


def find_rclone() -> Optional[str]:
    """Path of the rclone binary, or None when it is not installed."""
    return shutil.which("rclone")


def resolve_settings(name: str, *, hermes_home: Optional[Path] = None) -> dict[str, str]:
    """One backend's entry from ``backup-remotes.json`` (the core store).

    Settings and secrets live together in the backend's entry; the master
    password is never stored and never appears here — it resolves per run
    through ``remote_config``.
    """
    spec = get_backend(name)
    home = hermes_home if hermes_home is not None else get_hermes_home()
    stored = remote_config.load_config(home).get("backends", {}).get(name, {})
    settings: dict[str, str] = {}
    for prompt in spec.prompts:
        value = stored.get(prompt.field, "")
        if not isinstance(value, str):
            value = str(value) if value is not None else ""
        if not value and prompt.default:
            value = prompt.default
        settings[prompt.field] = value
    return settings


def _resolve_password_for_setup() -> str:
    """The master password for a setup run: env/file as-is, else ask twice."""
    if os.environ.get("HERMES_BACKUP_PASSWORD") or os.environ.get("HERMES_BACKUP_PASSWORD_FILE"):  # health: allow HX002 -- master-password credential, never a behavioural setting; resolved per run, never stored
        return remote_config.resolve_master_password()
    return remote_config.prompt_new_master_password()


# ---------------------------------------------------------------------------
# restic engine
# ---------------------------------------------------------------------------

def _tail(proc: subprocess.CompletedProcess, lines: int = 6) -> str:
    text = proc.stderr or proc.stdout or ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    text = text.strip()
    if not text:
        return f"command exited with status {proc.returncode}"
    return "\n".join(text.splitlines()[-lines:])


def run_restic(repo_url: str, argv: list[str], *, password: str,
               env: Optional[dict[str, str]] = None,
               options: Optional[list[str]] = None, timeout: int = 300) -> subprocess.CompletedProcess:
    """Run restic against *repo_url*; the password travels by env var only."""
    restic = find_restic()
    if restic is None:
        raise FileNotFoundError(
            "restic is not installed; install it from https://restic.net/ "
            "or your package manager (apt install restic / brew install restic)")
    cmd = [restic, "-r", repo_url]
    for option in options or []:
        cmd += ["-o", option]
    cmd += argv
    child_env = {**os.environ, **(env or {}), "RESTIC_PASSWORD": password}
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=child_env)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            cmd, 124, "", f"restic timed out after {timeout}s")


def ensure_repo(repo_url: str, *, password: str, env: Optional[dict[str, str]] = None,
                options: Optional[list[str]] = None, timeout: int = 300) -> tuple[bool, str]:
    """Make sure a restic repository exists at *repo_url* (init when missing)."""
    if find_restic() is None:
        return False, "restic is not installed; install it from https://restic.net/"
    probe = run_restic(repo_url, ["snapshots"], password=password, env=env,
                       options=options, timeout=timeout)
    if probe.returncode == 0:
        return True, "repository ready"
    err = probe.stderr or ""
    if "does not exist" in err or "unable to open config file" in err:
        created = run_restic(repo_url, ["init"], password=password, env=env,
                             options=options, timeout=timeout)
        if created.returncode == 0:
            return True, "repository initialized"
        return False, _tail(created)
    return False, _tail(probe)


def _compare_trees(root: Path, expected: dict[str, bytes]) -> bool:
    """True when *root* holds exactly *expected* (relative path -> bytes)."""
    if not root.is_dir():
        return False
    found: dict[str, bytes] = {}
    for path in root.rglob("*"):
        if path.is_file():
            found[str(path.relative_to(root))] = path.read_bytes()
    return found == expected


def run_test_cycle(*, repo_url: str, password: str, env: Optional[dict[str, str]] = None,
                   options: Optional[list[str]] = None,
                   source_files: Optional[dict[str, bytes]] = None,
                   timeout: int = 120) -> tuple[bool, str]:
    """Backup two small files, restore them, byte-compare. The setup gate."""
    files = source_files or {
        "proof.txt": b"hermes backup test\n",
        "nested/deep.txt": b"deep\n",
    }
    if find_restic() is None:
        return False, "restic is not installed; install it from https://restic.net/"
    with tempfile.TemporaryDirectory(prefix="hermes-backup-test-") as tmp:
        src = Path(tmp) / "src"
        for rel, data in files.items():
            target = src / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        ok, detail = ensure_repo(repo_url, password=password, env=env,
                                 options=options, timeout=timeout)
        if not ok:
            return False, detail
        backed = run_restic(repo_url, ["backup", str(src)], password=password,
                            env=env, options=options, timeout=timeout)
        if backed.returncode != 0:
            return False, _tail(backed)
        restored_root = Path(tmp) / "restored"
        restored = run_restic(
            repo_url, ["restore", "latest", "--target", str(restored_root)],
            password=password, env=env, options=options, timeout=timeout)
        if restored.returncode != 0:
            return False, _tail(restored)
        restored_src = restored_root / src.relative_to(src.anchor)
        if _compare_trees(restored_src, files):
            return True, "test cycle passed (backup + restore + byte compare)"
        return False, "restored files do not match the test files"


def preflight(spec: BackendSpec, settings: dict[str, str]) -> tuple[bool, str]:
    """Binary + remote checks that run before any verification attempt."""
    if spec.kind in ("restic-s3", "restic-rclone", "restic-sftp"):
        if find_restic() is None:
            return False, "restic is not installed; install it from https://restic.net/"
    if spec.kind == "restic-rclone":
        if find_rclone() is None:
            return False, (
                "rclone is not installed; install it from https://rclone.org/ "
                "and create the remote with `rclone config`, then run setup again")
        remote = settings.get("remote", "")
        listed = subprocess.run([find_rclone(), "listremotes"],
                                capture_output=True, text=True, timeout=30)
        if f"{remote}:" not in (listed.stdout or ""):
            return False, (
                f"rclone has no remote named {remote!r}; create it first with "
                f"`rclone config` (choose the {spec.title} backend), then run setup again")
    if spec.kind == "restic-sftp":
        if shutil.which("ssh") is None:
            return False, "ssh is not installed; the sftp backend needs it"
    if spec.kind == "git":
        if find_git() is None:
            return False, "git is not installed"
        if not settings.get("repo"):
            return False, f"backup backend {spec.name!r} needs 'repo'"
        if not settings.get("token"):
            return False, f"backup backend {spec.name!r} needs 'token'"
    return True, "ready"


# ---------------------------------------------------------------------------
# Snapshot encryption (git backends) — the core's chunked Fernet format
# ---------------------------------------------------------------------------

def _sha256_file(path: Path) -> str:
    """SHA-256 of a file, streamed (a snapshot zip can be large)."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# git engine (huggingface)
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def _git_credentials(token: str, host: str):
    """A 600-perms credential file git reads; deleted on exit. Token never on a cmdline."""
    fd, path = tempfile.mkstemp(prefix="hermes-git-cred-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"https://hermes:{quote(token, safe='')}@{host}\n")
        os.chmod(path, 0o600)
        yield ["-c", f"credential.helper=store --file={path}"]
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _git_run(cwd: Path, args: list[str], *, token: Optional[str] = None,
             host: Optional[str] = None, timeout: int = 300,
             binary: bool = False) -> subprocess.CompletedProcess:
    git = find_git()
    if git is None:
        raise FileNotFoundError("git is not installed")
    cmd = [git]
    credential = _git_credentials(token, host) if token and host else None
    try:
        extra = credential.__enter__() if credential else []
        cmd += extra + args
        try:
            return subprocess.run(cmd, cwd=str(cwd), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=not binary, timeout=timeout)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(cmd, 124, b"" if binary else "", "git timed out")
    finally:
        if credential:
            credential.__exit__(None, None, None)


def _git_host(remote: str) -> str:
    return urlparse(remote).hostname or ""


def _remote_branch_exists(work: Path, branch: str) -> bool:
    probe = _git_run(work, ["rev-parse", "--verify", f"origin/{branch}"])
    return probe.returncode == 0


def _git_sync_workdir(spec: BackendSpec, settings: dict[str, str], work: Path) -> tuple[bool, str]:
    """Open (or clone) the local mirror of the backup repo, synced to the remote branch."""
    remote = spec.git_remote(settings) or ""
    host = _git_host(remote)
    token = settings.get("token", "")
    branch = settings.get("branch") or "main"
    if not (work / ".git").exists():
        work.mkdir(parents=True, exist_ok=True)
        created = _git_run(work, ["init", "-q"])
        if created.returncode != 0:
            return False, _tail(created)
        _git_run(work, ["config", "user.email", "hermes-backup@localhost"])
        _git_run(work, ["config", "user.name", "hermes backup"])
        _git_run(work, ["remote", "add", "origin", remote])
    else:
        _git_run(work, ["remote", "set-url", "origin", remote])
    fetched = _git_run(work, ["fetch", "-q", "origin", branch], token=token, host=host)
    if fetched.returncode != 0:
        # A fresh remote has no branch yet; the first push creates it.
        return True, "remote branch does not exist yet"
    if _remote_branch_exists(work, branch):
        reset = _git_run(work, ["reset", "-q", "--hard", f"origin/{branch}"])
        if reset.returncode != 0:
            return False, _tail(reset)
    return True, "workdir synced"


def git_test_cycle(spec: BackendSpec, settings: dict[str, str], password: str) -> tuple[bool, str]:
    """Push one tiny encrypted test file and read it back from a fresh clone."""
    remote = spec.git_remote(settings) or ""
    host = _git_host(remote)
    token = settings.get("token", "")
    branch = settings.get("branch") or "main"
    if find_git() is None:
        return False, "git is not installed"
    with tempfile.TemporaryDirectory(prefix="hermes-backup-git-test-") as tmp:
        work = Path(tmp) / "work"
        work.mkdir()
        _git_run(work, ["init", "-q"])
        _git_run(work, ["config", "user.email", "hermes-backup@localhost"])
        _git_run(work, ["config", "user.name", "hermes backup"])
        _git_run(work, ["remote", "add", "origin", remote])
        plain = work / "hermes-backup-test.txt"
        plain.write_bytes(b"hermes backup test\n")
        enc = work / "hermes-backup-test.txt.enc"
        try:
            remote_crypto.encrypt_archive(plain, enc, password)
        except BackupRemoteError as exc:
            return False, str(exc)
        manifest = {"sha256": _sha256_file(plain), "test": True}
        (work / "hermes-backup-test.json").write_text(json.dumps(manifest, indent=1))
        _git_run(work, ["add", "hermes-backup-test.txt.enc", "hermes-backup-test.json"])
        committed = _git_run(work, ["commit", "-q", "-m", "hermes backup test"])
        if committed.returncode != 0:
            return False, _tail(committed)
        pushed = _git_run(work, ["push", "-u", "origin", f"HEAD:{branch}"],
                          token=token, host=host)
        if pushed.returncode != 0:
            return False, _tail(pushed)
        clone = _git_run(Path(tmp), ["clone", "-q", remote, "clone"], token=token, host=host)
        if clone.returncode != 0:
            return False, _tail(clone)
        clone_dir = Path(tmp) / "clone"
        # The remote's HEAD may point at another branch (or none yet); the
        # test file lives on the branch we pushed to.
        checked = _git_run(clone_dir, ["checkout", "-q", branch], token=token, host=host)
        if checked.returncode != 0:
            return False, _tail(checked)
        got_plain = Path(tmp) / "hermes-backup-test.out"
        try:
            remote_crypto.decrypt_archive(clone_dir / "hermes-backup-test.txt.enc",
                                          got_plain, password)
        except BackupRemoteError as exc:
            return False, str(exc)
        if got_plain.read_bytes() != b"hermes backup test\n":
            return False, "restored test file does not match"
        return True, "test cycle passed (push + fresh clone + decrypt + byte compare)"


def git_upload(spec: BackendSpec, settings: dict[str, str], *,
               zip_path: Path, label: str, password: str) -> tuple[bool, str]:
    """Encrypt the zip snapshot and push it as one commit."""
    home = get_hermes_home()
    work = home / "backups" / "git" / spec.name
    remote = spec.git_remote(settings) or ""
    host = _git_host(remote)
    token = settings.get("token", "")
    branch = settings.get("branch") or "main"
    ok, detail = _git_sync_workdir(spec, settings, work)
    if not ok:
        return False, detail
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stem = f"hermes-backup-{stamp}"
    counter = 0
    while (work / _GIT_SNAPSHOT_DIR / f"{stem}.zip.enc").exists():
        counter += 1
        stem = f"hermes-backup-{stamp}-{counter}"
    snap_dir = work / _GIT_SNAPSHOT_DIR
    snap_dir.mkdir(parents=True, exist_ok=True)
    enc_path = snap_dir / f"{stem}.zip.enc"
    try:
        remote_crypto.encrypt_archive(zip_path, enc_path, password)
    except BackupRemoteError as exc:
        return False, str(exc)
    manifest = {"sha256": _sha256_file(zip_path),
                "timestamp": stamp, "label": label, "bytes": zip_path.stat().st_size}
    (snap_dir / f"{stem}.json").write_text(json.dumps(manifest, indent=1))
    if enc_path.stat().st_size > _LARGE_FILE_BYTES:
        if shutil.which("git-lfs") is None:
            return False, (
                "snapshot is over 100 MB; install git-lfs "
                "(https://git-lfs.com/) and run the upload again")
        _git_run(work, ["lfs", "track", "*.zip.enc"])
        _git_run(work, ["add", ".gitattributes"])
    added = _git_run(work, ["add", f"{_GIT_SNAPSHOT_DIR}/{stem}.zip.enc",
                            f"{_GIT_SNAPSHOT_DIR}/{stem}.json"])
    if added.returncode != 0:
        return False, _tail(added)
    committed = _git_run(work, ["commit", "-q", "-m", f"backup {label} {stamp}".strip()])
    if committed.returncode != 0:
        return False, _tail(committed)
    pushed = _git_run(work, ["push", "origin", f"HEAD:{branch}"], token=token, host=host)
    if pushed.returncode != 0:
        return False, _tail(pushed)
    return True, f"uploaded snapshot {stem} to {spec.title}"


def git_list(spec: BackendSpec, settings: dict[str, str]) -> tuple[bool, list[dict[str, str]] | str]:
    """Snapshot rows (newest first) from the remote log."""
    remote = spec.git_remote(settings) or ""
    host = _git_host(remote)
    token = settings.get("token", "")
    branch = settings.get("branch") or "main"
    if find_git() is None:
        return False, "git is not installed"
    with tempfile.TemporaryDirectory(prefix="hermes-backup-git-list-") as tmp:
        cloned = _git_run(Path(tmp), ["clone", "-q", remote, "clone"], token=token, host=host)
        if cloned.returncode != 0:
            return False, _tail(cloned)
        # Read the branch we store on, not HEAD: the remote's HEAD may point
        # at another branch (or none yet).
        logged = _git_run(Path(tmp) / "clone",
                          ["log", "--format=%H %ad %s", "--date=short", f"origin/{branch}",
                           "--", f"{_GIT_SNAPSHOT_DIR}/*.zip.enc"])
        if logged.returncode != 0:
            return False, _tail(logged)
        rows = []
        for line in (logged.stdout or "").splitlines():
            parts = line.split(" ", 2)
            if len(parts) == 3:
                rows.append({"id": parts[0][:12], "date": parts[1], "label": parts[2]})
        return True, rows


def git_download(spec: BackendSpec, settings: dict[str, str], *,
                 snapshot: str, password: str) -> tuple[bool, bytes | str]:
    """Download and decrypt one snapshot; returns (True, zip bytes) or (False, reason)."""
    remote = spec.git_remote(settings) or ""
    host = _git_host(remote)
    token = settings.get("token", "")
    branch = settings.get("branch") or "main"
    if find_git() is None:
        return False, "git is not installed"
    with tempfile.TemporaryDirectory(prefix="hermes-backup-git-get-") as tmp:
        cloned = _git_run(Path(tmp), ["clone", "-q", remote, "clone"], token=token, host=host)
        if cloned.returncode != 0:
            return False, _tail(cloned)
        clone_dir = Path(tmp) / "clone"
        # Read the branch we store on, not HEAD: the remote's HEAD may point
        # at another branch (or none yet).
        listed = _git_run(clone_dir, ["ls-tree", "-r", "--name-only", f"origin/{branch}",
                                      "--", f"{_GIT_SNAPSHOT_DIR}/"])
        if listed.returncode != 0:
            return False, _tail(listed)
        names = [line for line in (listed.stdout or "").splitlines()
                 if line.endswith(".zip.enc")]
        if not names:
            return False, f"no snapshots found in {spec.title}"
        if snapshot == "latest":
            chosen = sorted(names)[-1]
        else:
            matches = [name for name in names if snapshot in name]
            if not matches:
                return False, f"no snapshot matching {snapshot!r} in {spec.title}"
            chosen = sorted(matches)[-1]
        shown = _git_run(clone_dir, ["show", f"origin/{branch}:{chosen}"], binary=True)
        if shown.returncode != 0:
            return False, _tail(shown)
        manifest_name = chosen[: -len(".zip.enc")] + ".json"
        shown_manifest = _git_run(clone_dir, ["show", f"origin/{branch}:{manifest_name}"])
        if shown_manifest.returncode != 0:
            return False, _tail(shown_manifest)
        manifest = json.loads(shown_manifest.stdout or "{}")
        enc_path = Path(tmp) / "snapshot.zip.enc"
        enc_path.write_bytes(shown.stdout)
        zip_path = Path(tmp) / "snapshot.zip"
        try:
            remote_crypto.decrypt_archive(enc_path, zip_path, password)
        except BackupRemoteError as exc:
            return False, str(exc)
        plain = zip_path.read_bytes()
        if _sha256_file(zip_path) != manifest.get("sha256"):
            return False, "downloaded snapshot failed its checksum"
        return True, plain


# ---------------------------------------------------------------------------
# MongoDB engine (GridFS; pymongo is a core Hermes dependency)
# ---------------------------------------------------------------------------

def _mongo_bucket(settings: dict[str, str]):
    """(GridFSBucket, None), or (None, plain-language reason) when the server
    cannot be reached. The connection string may carry credentials; it is
    never printed, only used to connect."""
    uri = settings.get("uri") or "mongodb://127.0.0.1:27017"
    try:
        client = pymongo.MongoClient(uri, serverSelectionTimeoutMS=5000)
        client.admin.command("ping")
    except pymongo.errors.PyMongoError:
        host = urlparse(uri).hostname or "?"
        port = urlparse(uri).port or 27017
        return None, (f"could not reach MongoDB at {host}:{port} — check the server "
                      "is running and the connection string is right, then run setup again")
    database = settings.get("database") or "hermes-backup"
    bucket_name = settings.get("bucket") or "hermes-backup"
    return gridfs.GridFSBucket(client[database], bucket_name=bucket_name), None


def _mongo_short_error(exc: Exception) -> str:
    """First line of a pymongo error, capped — the full text is a topology dump."""
    return (str(exc).splitlines() or ["unknown error"])[0][:200]


def _mongo_files(bucket) -> list:
    """All stored snapshots, oldest first."""
    return sorted(bucket.find({}), key=lambda f: f.upload_date)


def mongodb_test_cycle(spec: BackendSpec, settings: dict[str, str], password: str) -> tuple[bool, str]:
    """Store one tiny encrypted test file in GridFS and read it back."""
    bucket, err = _mongo_bucket(settings)
    if bucket is None:
        return False, err
    with tempfile.TemporaryDirectory(prefix="hermes-backup-mongo-test-") as tmp:
        plain = Path(tmp) / "hermes-backup-test.txt"
        plain.write_bytes(b"hermes backup test\n")
        enc = Path(tmp) / "hermes-backup-test.txt.enc"
        try:
            remote_crypto.encrypt_archive(plain, enc, password)
        except BackupRemoteError as exc:
            return False, str(exc)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        try:
            file_id = bucket.upload_from_stream(
                f"hermes-backup-test-{stamp}.txt.enc", enc.open("rb"),
                metadata={"test": True, "sha256": _sha256_file(plain), "timestamp": stamp})
            got = Path(tmp) / "hermes-backup-test.out"
            bucket.download_to_stream(file_id, got.open("wb"))
        except (pymongo.errors.PyMongoError, OSError) as exc:
            return False, f"MongoDB test file could not be stored and read back: {_mongo_short_error(exc)}"
        try:
            decrypted = Path(tmp) / "hermes-backup-test.dec"
            remote_crypto.decrypt_archive(got, decrypted, password)
        except BackupRemoteError as exc:
            return False, str(exc)
        finally:
            with contextlib.suppress(Exception):
                bucket.delete(file_id)
        if decrypted.read_bytes() != b"hermes backup test\n":
            return False, "restored test file does not match"
        return True, "test cycle passed (store + read back + decrypt + byte compare)"


def mongodb_upload(spec: BackendSpec, settings: dict[str, str], *,
                   zip_path: Path, label: str, password: str) -> tuple[bool, str]:
    """Encrypt the zip snapshot and store it in GridFS."""
    bucket, err = _mongo_bucket(settings)
    if bucket is None:
        return False, err
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stem = f"hermes-backup-{stamp}"
    with tempfile.TemporaryDirectory(prefix="hermes-backup-mongo-up-") as tmp:
        enc_path = Path(tmp) / f"{stem}.zip.enc"
        try:
            remote_crypto.encrypt_archive(zip_path, enc_path, password)
        except BackupRemoteError as exc:
            return False, str(exc)
        metadata = {"sha256": _sha256_file(zip_path), "timestamp": stamp,
                    "label": label, "bytes": zip_path.stat().st_size}
        try:
            with enc_path.open("rb") as stream:
                file_id = bucket.upload_from_stream(f"{stem}.zip.enc", stream,
                                                    metadata=metadata)
        except (pymongo.errors.PyMongoError, OSError) as exc:
            return False, f"could not store the snapshot in MongoDB: {_mongo_short_error(exc)}"
    return True, f"uploaded snapshot {file_id} to {spec.title}"


def mongodb_list(spec: BackendSpec, settings: dict[str, str]) -> tuple[bool, list[dict[str, str]] | str]:
    """Snapshot rows (oldest first) from the GridFS bucket."""
    bucket, err = _mongo_bucket(settings)
    if bucket is None:
        return False, err
    rows = []
    try:
        files = _mongo_files(bucket)
    except (pymongo.errors.PyMongoError, OSError) as exc:
        return False, f"could not list snapshots in MongoDB: {_mongo_short_error(exc)}"
    for entry in files:
        meta = entry.metadata or {}
        if meta.get("test"):
            continue
        rows.append({"id": str(entry._id),
                     "date": entry.upload_date.strftime("%Y-%m-%d"),
                     "label": meta.get("label") or entry.filename})
    return True, rows


def mongodb_download(spec: BackendSpec, settings: dict[str, str], *,
                     snapshot: str, password: str) -> tuple[bool, bytes | str]:
    """Download and decrypt one snapshot; returns (True, zip bytes) or (False, reason)."""
    bucket, err = _mongo_bucket(settings)
    if bucket is None:
        return False, err
    try:
        files = [f for f in _mongo_files(bucket) if not (f.metadata or {}).get("test")]
    except (pymongo.errors.PyMongoError, OSError) as exc:
        return False, f"could not list snapshots in MongoDB: {_mongo_short_error(exc)}"
    if not files:
        return False, f"no snapshots found in {spec.title}"
    if snapshot == "latest":
        chosen = files[-1]
    else:
        matches = [f for f in files if snapshot in str(f._id) or snapshot in f.filename]
        if not matches:
            return False, f"no snapshot matching {snapshot!r} in {spec.title}"
        chosen = matches[-1]
    with tempfile.TemporaryDirectory(prefix="hermes-backup-mongo-get-") as tmp:
        enc_path = Path(tmp) / "snapshot.zip.enc"
        try:
            bucket.download_to_stream(chosen._id, enc_path.open("wb"))
        except (pymongo.errors.PyMongoError, OSError) as exc:
            return False, f"could not download the snapshot from MongoDB: {_mongo_short_error(exc)}"
        zip_path = Path(tmp) / "snapshot.zip"
        try:
            remote_crypto.decrypt_archive(enc_path, zip_path, password)
        except BackupRemoteError as exc:
            return False, str(exc)
        meta = chosen.metadata or {}
        if meta.get("sha256") and _sha256_file(zip_path) != meta["sha256"]:
            return False, "downloaded snapshot failed its checksum"
        return True, zip_path.read_bytes()


# ---------------------------------------------------------------------------
# Flows
# ---------------------------------------------------------------------------

def _missing_required(spec: BackendSpec, settings: dict[str, str]) -> list[str]:
    return [prompt.field for prompt in spec.prompts
            if not prompt.default and not settings.get(prompt.field)]


def _save_settings(name: str, spec: BackendSpec, settings: dict[str, str]) -> None:
    """Persist a verified backend as one entry in ``backup-remotes.json``.

    The master password is never saved. The store write is atomic, mode 0600.
    """
    home = get_hermes_home()
    stored = remote_config.load_config(home)
    backends = dict(stored.get("backends", {}))
    backends[name] = {prompt.field: settings.get(prompt.field, "")
                      for prompt in spec.prompts}
    remote_config.save_config({"version": 1, "backends": backends}, home)


def run_setup(name: str, *, input_fn=None, secret_fn=None,
              print_fn=print) -> int:
    """Prompt for one backend's own values, verify with a real test cycle, then save."""
    try:
        spec = get_backend(name)
    except ValueError as exc:
        print_fn(f"✗ {exc}")
        return 2
    ask = input_fn if input_fn is not None else input
    ask_secret = secret_fn if secret_fn is not None else (input_fn if input_fn is not None else getpass.getpass)
    settings = resolve_settings(name)
    # A stored secret is kept without re-asking; a DEFAULT is not stored —
    # without this distinction a secret prompt with a default (the MongoDB
    # connection string) could never be changed at setup time.
    stored = remote_config.load_config(get_hermes_home()).get("backends", {}).get(name, {})
    for prompt in spec.prompts:
        if prompt.secret and stored.get(prompt.field):
            continue
        label = prompt.label
        current = settings.get(prompt.field) or prompt.default or ""
        if current:
            label += f" [{current}]"
        try:
            value = (ask_secret if prompt.secret else ask)(f"{label}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print_fn("\naborted.")
            return 1
        if not value:
            value = current
        if not value:
            print_fn("aborted: a value is required.")
            return 1
        settings[prompt.field] = value
    try:
        password = _resolve_password_for_setup()
    except BackupRemoteError as exc:
        print_fn(f"✗ {exc}")
        return 1
    ok, detail = preflight(spec, settings)
    if not ok:
        print_fn(f"✗ {detail}")
        return 1
    if spec.kind == "git":
        ok, detail = git_test_cycle(spec, settings, password)
    elif spec.kind == "mongodb":
        ok, detail = mongodb_test_cycle(spec, settings, password)
    else:
        ok, detail = run_test_cycle(repo_url=spec.repo_url(settings), password=password,
                                    env=spec.restic_env(settings),
                                    options=spec.restic_options(settings))
    if not ok:
        print_fn(f"✗ verification failed: {detail}")
        print_fn("Nothing was saved.")
        return 1
    _save_settings(name, spec, settings)
    print_fn(f"✓ {spec.title} is set up and verified.")
    print_fn(f"  {detail}")
    if spec.kind == "git":
        print_fn("  (the verification commit stays in the repo; remove it with git if you want it gone)")
    return 0


def _make_zip(tmpdir: Path, *, routines_paused: bool = False) -> Path:
    """Build the local snapshot zip with the existing machinery (never a partial archive)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = tmpdir / f"hermes-backup-{stamp}.zip"
    args = Namespace(output=str(out), quick=False, label=None, keep=0,
                     routines_paused=routines_paused)
    if not run_backup(args):
        raise RuntimeError("local backup failed — nothing was uploaded")
    return out


def _restic_upload(spec: BackendSpec, settings: dict[str, str], zip_path: Path,
                   password: str) -> tuple[bool, str]:
    repo_url = spec.repo_url(settings)
    env, options = spec.restic_env(settings), spec.restic_options(settings)
    ok, detail = ensure_repo(repo_url, password=password, env=env, options=options)
    if not ok:
        return False, detail
    backed = run_restic(repo_url, ["backup", str(zip_path), "--tag", "hermes"],
                        password=password, env=env, options=options)
    if backed.returncode != 0:
        return False, _tail(backed)
    match = _SNAPSHOT_RE.search(backed.stdout or "")
    snap = match.group(1) if match else "latest"
    return True, f"uploaded snapshot {snap} to {spec.title}"


def _load_backend(name: str, print_fn) -> tuple[BackendSpec, dict[str, str], str] | None:
    """A configured backend plus its per-run master password (never stored)."""
    try:
        spec = get_backend(name)
    except ValueError as exc:
        print_fn(f"✗ {exc}")
        return None
    try:
        settings = resolve_settings(name)
    except BackupRemoteError as exc:
        print_fn(f"✗ {exc}")
        return None
    missing = _missing_required(spec, settings)
    if missing:
        print_fn(f"✗ {spec.title} is not set up (missing: {', '.join(missing)}); "
                 f"run `hermes backup setup {name}` first")
        return None
    try:
        password = remote_config.resolve_master_password()
    except BackupRemoteError as exc:
        print_fn(f"✗ {exc}")
        return None
    return spec, settings, password


def run_upload(name: str, *, print_fn=print, routines_paused: bool = False) -> int:
    loaded = _load_backend(name, print_fn)
    if loaded is None:
        return 2
    spec, settings, password = loaded
    ok, detail = preflight(spec, settings)
    if not ok:
        print_fn(f"✗ {detail}")
        return 1
    with tempfile.TemporaryDirectory(prefix="hermes-backup-upload-") as tmp:
        try:
            zip_path = _make_zip(Path(tmp), routines_paused=routines_paused)
        except (RuntimeError, OSError) as exc:
            print_fn(f"✗ local backup failed: {exc}")
            return 1
        if spec.kind == "git":
            ok, detail = git_upload(spec, settings, zip_path=zip_path, label="",
                                    password=password)
        elif spec.kind == "mongodb":
            ok, detail = mongodb_upload(spec, settings, zip_path=zip_path, label="",
                                        password=password)
        else:
            ok, detail = _restic_upload(spec, settings, zip_path, password)
    print_fn(("✓ " if ok else "✗ ") + detail)
    return 0 if ok else 1


def run_list(name: str, *, print_fn=print) -> int:
    loaded = _load_backend(name, print_fn)
    if loaded is None:
        return 2
    spec, settings, password = loaded
    ok, detail = preflight(spec, settings)
    if not ok:
        print_fn(f"✗ {detail}")
        return 1
    if spec.kind in ("git", "mongodb"):
        lister = git_list if spec.kind == "git" else mongodb_list
        ok, rows = lister(spec, settings)
        if not ok:
            print_fn(f"✗ {rows}")
            return 1
        if not rows:
            print_fn(f"no snapshots in {spec.title}")
            return 0
        for row in rows:
            print_fn(f"{row['id']}  {row['date']}  {row['label']}")
        return 0
    repo_url = spec.repo_url(settings)
    proc = run_restic(repo_url, ["snapshots"], password=password,
                      env=spec.restic_env(settings), options=spec.restic_options(settings))
    if proc.returncode != 0:
        print_fn(f"✗ {_tail(proc)}")
        return 1
    print_fn((proc.stdout or "").rstrip() or "no snapshots")
    return 0


def _plain_download_error(detail: str, spec: BackendSpec) -> str:
    """Translate a raw engine error into a plain message: what went wrong and
    what to do. Never surface bare tool stderr to a first-time user."""
    text = (detail or "").lower()
    title, name = spec.title, spec.name
    if "wrong master password" in text or "wrong password" in text:
        return (
            "Wrong backup password — the password does not unlock this backup. "
            f"Run the restore again with the password you chose when you set up {title}. "
            "If you no longer know it, this backup cannot be opened; make a fresh "
            "backup from the old machine instead.")
    if "no snapshot matching" in text:
        return (
            "No snapshot with that id in "
            f"{title}. Run `hermes backup --list {name}` to see the snapshots that are there.")
    if ("no snapshot" in text or "does not exist" in text
            or "unable to open config file" in text or "no repository" in text):
        return (
            f"No backup found in {title} yet — nothing has ever been uploaded there. "
            f"Run `hermes backup --upload {name}` on the old machine first, then "
            "restore again.")
    if ("accessdenied" in text or "invalidaccesskeyid" in text
            or "signaturedoesnotmatch" in text or "authentication failed" in text
            or "could not read username" in text or "permission denied" in text
            or " 401" in text or " 403" in text or "unauthorized" in text):
        return (
            f"The {title} credentials were rejected. Run `hermes backup setup {name}` "
            "again with the right key or token.")
    if ("could not reach" in text or "connection refused" in text
            or "could not resolve host" in text or "network is unreachable" in text
            or "timed out" in text or "timeout" in text or "dial tcp" in text
            or "server selection" in text or "name or service not known" in text):
        return (
            f"Could not reach {title} — check your network connection and that the "
            "server is up, then run the restore again. Nothing was changed.")
    if "failed its checksum" in text:
        return (
            "The downloaded snapshot failed its checksum — the download was "
            "interrupted or the stored copy is damaged. Run the restore again; "
            "nothing was changed.")
    if "truncated or damaged" in text or "not a hermes remote backup archive" in text:
        return (
            "The stored snapshot is damaged and cannot be opened. Re-upload a fresh "
            f"backup from the old machine with `hermes backup --upload {name}`.")
    return (
        f"The download from {title} failed: {detail} "
        "Check the message above and run the restore again. Nothing was changed.")


def _running_gateway_pid() -> Optional[int]:
    """PID of the gateway serving this home, or None when none is running.
    Best-effort: if the check itself cannot run, run_import still refuses
    later through its own ownership reservation."""
    try:
        from gateway.status import live_gateway_pid_for_home
        return live_gateway_pid_for_home(get_hermes_home())
    except Exception:  # health: allow BLE001 -- best-effort probe; run_import still refuses via its own ownership reservation
        return None


def run_restore(name: str, *, snapshot: str = "latest", force: bool = False,
                target: Optional[str] = None, keep_host: bool = False,
                messaging_off: bool = False, print_fn=print) -> int:
    loaded = _load_backend(name, print_fn)
    if loaded is None:
        return 2
    spec, settings, password = loaded
    ok, detail = preflight(spec, settings)
    if not ok:
        print_fn(f"✗ {detail}")
        return 1
    # A running gateway holds state.db and the live config open; restoring
    # under it would corrupt the running home. Fail fast, before downloading.
    gateway_pid = _running_gateway_pid()
    if gateway_pid:
        print_fn(f"✗ the gateway is running (pid {gateway_pid}) and holds your Hermes data.")
        print_fn("  Stop it first, then run the restore again:")
        print_fn("    hermes gateway stop")
        return 1
    with tempfile.TemporaryDirectory(prefix="hermes-backup-restore-") as tmp:
        if spec.kind == "git":
            ok, result = git_download(spec, settings, snapshot=snapshot, password=password)
            if not ok:
                print_fn(f"✗ {_plain_download_error(result, spec)}")
                return 1
            zip_path = Path(tmp) / "hermes-backup.zip"
            zip_path.write_bytes(result)
        elif spec.kind == "mongodb":
            ok, result = mongodb_download(spec, settings, snapshot=snapshot, password=password)
            if not ok:
                print_fn(f"✗ {_plain_download_error(result, spec)}")
                return 1
            zip_path = Path(tmp) / "hermes-backup.zip"
            zip_path.write_bytes(result)
        else:
            repo_url = spec.repo_url(settings)
            env, options = spec.restic_env(settings), spec.restic_options(settings)
            probe = run_restic(repo_url, ["snapshots"], password=password, env=env, options=options)
            if probe.returncode != 0:
                print_fn(f"✗ {_plain_download_error(_tail(probe), spec)}")
                return 1
            staging = Path(target) if target else Path(tmp) / "restored"
            restored = run_restic(repo_url, ["restore", snapshot, "--target", str(staging)],
                                  password=password, env=env, options=options)
            if restored.returncode != 0:
                print_fn(f"✗ {_plain_download_error(_tail(restored), spec)}")
                return 1
            zips = sorted(staging.rglob("*.zip"))
            if not zips:
                print_fn(f"✗ the restore finished but produced no backup file — the snapshot "
                         f"on {spec.title} looks incomplete. Re-upload a fresh backup from the "
                         f"old machine with `hermes backup --upload {name}`.")
                return 1
            zip_path = zips[-1]
        args = Namespace(zipfile=str(zip_path), force=force,
                         keep_host=keep_host, messaging_off=messaging_off)
        try:
            code = run_import(args)
        except SystemExit as exc:
            return int(exc.code or 1)
        if code == 1:
            print_fn("✗ import failed — the downloaded backup was left in place, nothing was overwritten")
            return 1
        if code is None:
            print_fn("✗ restore aborted — nothing was changed")
            return 1
        print_fn(f"✓ restored from {spec.title} (snapshot {snapshot})")
        return 0


# ---------------------------------------------------------------------------
# CLI wrappers (called by hermes_cli/main.py)
# ---------------------------------------------------------------------------

def cmd_backup(args) -> None:
    """Dispatch `hermes backup`: setup/upload/list go to the remote backends,
    anything else is the local zip backup."""
    if getattr(args, "backup_action", None) == "setup":
        cmd_setup(args)
        return
    if getattr(args, "upload", None):
        cmd_upload(args)
        return
    if getattr(args, "list", None):
        cmd_list(args)
        return
    if getattr(args, "quick", False):
        run_quick_backup(args)
        return
    if not run_backup(args):
        raise SystemExit(1)  # archive written but incomplete: never shell-success for a timer


def cmd_setup(args) -> None:
    code = run_setup(args.backend)
    if code:
        raise SystemExit(code)


def cmd_upload(args) -> None:
    code = run_upload(args.upload,
                      routines_paused=getattr(args, "routines_paused", False))
    if code:
        raise SystemExit(code)


def cmd_list(args) -> None:
    code = run_list(args.list)
    if code:
        raise SystemExit(code)


def cmd_restore(args) -> None:
    code = run_restore(args.backend, snapshot=args.snapshot, force=args.force,
                       target=getattr(args, "target", None),
                       keep_host=getattr(args, "keep_host", False),
                       messaging_off=getattr(args, "messaging_off", False))
    if code:
        raise SystemExit(code)
