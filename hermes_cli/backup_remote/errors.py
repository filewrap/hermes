"""Errors for remote backups."""

from __future__ import annotations


class BackupRemoteError(RuntimeError):
    """A remote-backup failure with a message safe to show the user."""
