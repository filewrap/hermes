"""Backblaze B2 backend: the backup zip stored in a restic repository.

The repository is addressed as ``s3:<endpoint>/<bucket>`` with
``-o s3.region=<region>`` on every call (B2 answers "bucket does not exist"
when the signature region is wrong). The master password is the restic
repository password — the same password the HF and Drive backends use to
encrypt their archives, so the user keeps one password for all three.

Credentials never appear in a command line: they travel to restic only
through the child process environment. The repository URL itself (endpoint
and bucket name) is not a secret and may appear in messages.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from hermes_cli.backup_remote.backends import SnapshotInfo
from hermes_cli.backup_remote.errors import BackupRemoteError

_TAG = "hermes-backup"


def _run(argv, env):
    """Run *argv* with *env*, capturing output; return the CompletedProcess."""
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=300)


def _run_streaming(argv, env, dest_path):
    """Run *argv*, streaming stdout to *dest_path*; return (returncode, stderr)."""
    proc = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        with Path(dest_path).open("wb") as fout:
            while True:
                chunk = proc.stdout.read(1 << 20)
                if not chunk:
                    break
                fout.write(chunk)
        try:
            _, stderr = proc.communicate(timeout=300)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                _, stderr = proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                stderr = b""
        return proc.returncode, stderr.decode("utf-8", "replace")
    finally:
        if proc.poll() is None:
            proc.kill()


class ResticBackend:
    """B2 via restic."""

    name = "b2"

    def _locate(self, cfg: dict) -> tuple[str, str, dict]:
        binary = shutil.which("restic")
        if binary is None:
            raise BackupRemoteError(
                "restic is not installed. Install it first "
                "(`apt install restic` on Debian/Ubuntu, or "
                "https://restic.net), then run `hermes backup setup` again")
        for key in ("endpoint", "region", "bucket", "key_id", "application_key"):
            if not cfg.get(key):
                raise BackupRemoteError(
                    f"B2 is missing {key!r}; run `hermes backup setup` again")
        repo = f"s3:{cfg['endpoint']}/{cfg['bucket']}"
        env = {
            **os.environ,
            "AWS_ACCESS_KEY_ID": cfg["key_id"],
            "AWS_SECRET_ACCESS_KEY": cfg["application_key"],
            "AWS_DEFAULT_REGION": cfg["region"],
        }
        return binary, repo, env

    def _base_args(self, binary: str, repo: str, region: str) -> list[str]:
        return [binary, "-r", repo, "-o", f"s3.region={region}"]

    def _env_with_password(self, env: dict, password: str) -> dict:
        return {**env, "RESTIC_PASSWORD": password}

    def repo_exists(self, cfg: dict, password: str) -> bool:
        """True when a restic repository already exists in the bucket."""
        binary, repo, env = self._locate(cfg)
        proc = _run(
            [*self._base_args(binary, repo, cfg["region"]), "snapshots", "--json"],
            self._env_with_password(env, password))
        if proc.returncode == 0:
            return True
        if "does not exist" in proc.stderr or "unable to open config" in proc.stderr:
            return False
        raise BackupRemoteError(
            f"Could not reach the B2 repository {repo}: {proc.stderr.strip()[-300:]}")

    def init_repo(self, cfg: dict, password: str) -> str:
        """Create the restic repository in the bucket; return its id."""
        binary, repo, env = self._locate(cfg)
        proc = _run(
            [*self._base_args(binary, repo, cfg["region"]), "init"],
            self._env_with_password(env, password))
        if proc.returncode != 0:
            raise BackupRemoteError(
                f"Could not create the B2 repository {repo}: {proc.stderr.strip()[-300:]}")
        for line in proc.stdout.splitlines():
            if line.startswith("created restic repository"):
                return line.rsplit(" ", 1)[-1]
        return repo

    def test_connection(self, cfg: dict, password: str) -> str:
        """Prove the credentials reach the bucket with the master password."""
        binary, repo, env = self._locate(cfg)
        proc = _run(
            [*self._base_args(binary, repo, cfg["region"]), "snapshots", "--json"],
            self._env_with_password(env, password))
        if proc.returncode == 0:
            return f"Connected to B2 bucket {cfg['bucket']}"
        if "does not exist" in proc.stderr or "unable to open config" in proc.stderr:
            raise BackupRemoteError(
                f"Bucket {cfg['bucket']} is reachable but holds no restic "
                "repository yet")
        if "wrong password" in proc.stderr:
            raise BackupRemoteError(
                "Wrong master password for the B2 repository; the password "
                "is the one the repository was created with")
        raise BackupRemoteError(
            f"Could not reach B2 bucket {cfg['bucket']}: {proc.stderr.strip()[-300:]}")

    def upload(self, cfg: dict, zip_path, password: str) -> str:
        """Store *zip_path* as a new snapshot; return its snapshot id."""
        binary, repo, env = self._locate(cfg)
        proc = _run(
            [*self._base_args(binary, repo, cfg["region"]),
             "backup", "--json", "--tag", _TAG, str(zip_path)],
            self._env_with_password(env, password))
        if proc.returncode != 0:
            raise BackupRemoteError(
                f"Upload to B2 failed: {proc.stderr.strip()[-300:]}")
        snapshot_id = None
        for line in proc.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("message_type") == "summary":
                snapshot_id = event.get("snapshot_id")
        if not snapshot_id:
            snapshots = self.list_snapshots(cfg, password)
            if snapshots:
                snapshot_id = snapshots[-1].id
        if not snapshot_id:
            raise BackupRemoteError(
                "Upload finished but no snapshot id was reported; "
                "run `hermes backup --list b2` to check")
        return snapshot_id

    def list_snapshots(self, cfg: dict, password: str) -> list[SnapshotInfo]:
        """Snapshots in the repository, oldest first."""
        binary, repo, env = self._locate(cfg)
        proc = _run(
            [*self._base_args(binary, repo, cfg["region"]),
             "snapshots", "--json", "--tag", _TAG],
            self._env_with_password(env, password))
        if proc.returncode != 0:
            raise BackupRemoteError(
                f"Could not list B2 snapshots: {proc.stderr.strip()[-300:]}")
        try:
            entries = json.loads(proc.stdout or "[]")
        except ValueError as exc:
            raise BackupRemoteError(f"Could not read B2 snapshots: {exc}") from exc
        out = []
        for entry in entries:
            paths = entry.get("paths") or []
            out.append(SnapshotInfo(
                id=entry.get("id", ""),
                time=entry.get("time", ""),
                size_bytes=None,
                label=paths[0] if paths else ""))
        out.sort(key=lambda s: s.time)
        return out

    def download(self, cfg: dict, snapshot_id: str, dest_path, password: str):
        """Write the snapshot's zip to *dest_path* (streamed, never in memory)."""
        binary, repo, env = self._locate(cfg)
        snapshots = self.list_snapshots(cfg, password)
        wanted = None
        if snapshot_id in ("latest", ""):
            wanted = snapshots[-1] if snapshots else None
        else:
            for snap in snapshots:
                if snap.id == snapshot_id or snap.id.startswith(snapshot_id):
                    wanted = snap
                    break
        if wanted is None:
            raise BackupRemoteError(
                f"No B2 snapshot {snapshot_id!r}; run `hermes backup --list b2`")
        if not wanted.label:
            raise BackupRemoteError(
                f"B2 snapshot {wanted.id} has no recorded file to download")
        returncode, stderr = _run_streaming(
            [*self._base_args(binary, repo, cfg["region"]),
             "dump", wanted.id, wanted.label],
            self._env_with_password(env, password), dest_path)
        if returncode != 0:
            raise BackupRemoteError(
                f"Download from B2 failed: {stderr.strip()[-300:]}")
        return Path(dest_path)


BACKEND = ResticBackend()
