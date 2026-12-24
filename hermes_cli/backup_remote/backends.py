"""Backend registry for remote backups.

Every backend exposes the same four operations over one artifact — the zip
``hermes backup`` produces — so the CLI never learns backend specifics:

- ``test_connection(cfg, password)`` — prove the credentials reach the backend
  with the master password; raise :class:`BackupRemoteError` with a fixable
  message otherwise.
- ``upload(cfg, zip_path, password)`` — store the artifact, return a snapshot id.
- ``list_snapshots(cfg, password)`` — newest-last list of :class:`SnapshotInfo`.
- ``download(cfg, snapshot_id, dest_path, password)`` — write the decrypted
  zip to *dest_path*.

Per-backend formats (why they differ, in one place): restic backends store
the zip in a restic repository, so restic's own encryption (the same master
password as the repository password) protects it and restic's dedup keeps
later uploads small. Git backends have no restic-native shape, so they store
the same zip encrypted with :mod:`hermes_cli.backup_remote.crypto` under the
same master password. The artifact is identical either way; only the envelope
changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol

from hermes_cli.backup_remote.errors import BackupRemoteError

BACKENDS = ("b2", "huggingface", "drive", "s3", "wasabi", "gcs", "oracle",
            "dropbox", "onedrive", "sftp", "minio", "mongodb")


@dataclass(frozen=True)
class SnapshotInfo:
    """One stored backup: id, time, size, and a human label."""

    id: str
    time: str
    size_bytes: Optional[int]
    label: str


class Backend(Protocol):
    """The four operations every remote backend implements."""

    def test_connection(self, cfg: dict, password: str) -> str:
        ...

    def upload(self, cfg: dict, zip_path, password: str) -> str:
        ...

    def list_snapshots(self, cfg: dict, password: str) -> list[SnapshotInfo]:
        ...

    def download(self, cfg: dict, snapshot_id: str, dest_path, password: str):
        ...


_BACKEND_MODULES = {"b2": "restic_backend"}


def get_backend(name: str) -> Backend:
    """Return the dedicated backend module for *name*; raise otherwise.

    Only backends with a dedicated per-backend module are listed here (``b2``
    today). The CLI drives the other backends through the kind-dispatched
    engines in ``hermes_cli.backup_backends``.
    """
    if name not in BACKENDS:
        raise BackupRemoteError(
            f"Unknown backend {name!r}; backends are: {', '.join(BACKENDS)}")
    if name not in _BACKEND_MODULES:
        raise BackupRemoteError(
            f"No dedicated backend module for {name!r}; the CLI drives it "
            "through hermes_cli.backup_backends")
    import importlib

    module = importlib.import_module(
        f"hermes_cli.backup_remote.{_BACKEND_MODULES[name]}")
    return module.BACKEND
