"""Remote backups: upload a Hermes backup to an off-machine backend and pull it back.

Backends (all equal options, none is the default):
- ``b2`` — Backblaze B2 via restic, against the user's own restic repository.
- ``huggingface`` — a Hugging Face dataset repo via git, one encrypted archive per snapshot.
- ``drive`` — Google Drive via rclone, one encrypted archive per snapshot.
- ``s3``, ``wasabi``, ``gcs``, ``oracle``, ``minio`` — S3-compatible stores via restic.
- ``dropbox``, ``onedrive`` — via rclone, like Drive.
- ``sftp`` — any SSH server via restic.
- ``mongodb`` — a MongoDB database; the encrypted snapshot is stored with GridFS.

One master password everywhere: it is the restic repository password for B2
and the archive-encryption password for HF and Drive. It is never stored by
this package — it arrives per run from ``HERMES_BACKUP_PASSWORD``, from the
file named by ``HERMES_BACKUP_PASSWORD_FILE``, or from an interactive prompt.

Backend credentials live in ``<HERMES_HOME>/backup-remotes.json`` (mode 0600),
never in the repo and never in logs.
"""

from __future__ import annotations

from hermes_cli.backup_remote import config, crypto
from hermes_cli.backup_remote.backends import BACKENDS, SnapshotInfo, get_backend
from hermes_cli.backup_remote.errors import BackupRemoteError

__all__ = [
    "BACKENDS",
    "BackupRemoteError",
    "SnapshotInfo",
    "config",
    "crypto",
    "get_backend",
]
