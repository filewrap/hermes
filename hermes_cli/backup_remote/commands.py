"""CLI implementations for remote backups: upload, list, restore.

One artifact everywhere: the zip ``hermes backup`` produces. Upload creates
it in a temp directory, hands it to the backend, and deletes the temp copy;
restore downloads it to a temp directory and hands it to ``hermes import``.
The master password resolves per run (env, password file, or prompt) and is
never written anywhere by this module.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from argparse import Namespace
from datetime import datetime
from pathlib import Path

from hermes_cli.backup_remote import config as remote_config
from hermes_cli.backup_remote.backends import get_backend
from hermes_cli.backup_remote.errors import BackupRemoteError


def _fail(message: str) -> None:
    """Print a one-line remote-backup error and exit non-zero."""
    print(f"Error: {message}", file=sys.stderr)
    raise SystemExit(1)


def _make_local_zip() -> tuple[Path, Path]:
    """Create a full local backup zip in a fresh temp dir; return (zip, dir)."""
    from hermes_cli.backup import run_backup

    tmpdir = Path(tempfile.mkdtemp(prefix="hermes-remote-backup-"))
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    zip_path = tmpdir / f"hermes-backup-{stamp}.zip"
    ok = run_backup(Namespace(output=str(zip_path), quick=False, keep=0, label=None))
    if not ok:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise BackupRemoteError(
            "Local backup was incomplete; nothing was uploaded")
    return zip_path, tmpdir


def cmd_backup_upload(args) -> None:
    """``hermes backup --upload <backend>``: back up, then upload it."""
    backend_name = getattr(args, "upload", None)
    if not backend_name:
        _fail("No backend given; use `hermes backup --upload b2|hf|drive`")
    if getattr(args, "quick", False):
        _fail("--quick cannot be combined with --upload; uploads are full backups")
    try:
        cfg = remote_config.get_backend_config(backend_name)
        password = remote_config.resolve_master_password()
        backend = get_backend(backend_name)
    except BackupRemoteError as exc:
        _fail(str(exc))
    zip_path, tmpdir = _make_local_zip()
    try:
        snapshot_id = backend.upload(cfg, zip_path, password)
    except BackupRemoteError as exc:
        _fail(str(exc))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    print(f"Uploaded backup to {backend_name}: snapshot {snapshot_id}")


def cmd_backup_list(args) -> None:
    """``hermes backup --list <backend>``: show stored snapshots."""
    backend_name = getattr(args, "list_remote", None)
    if not backend_name:
        _fail("No backend given; use `hermes backup --list b2|hf|drive`")
    try:
        cfg = remote_config.get_backend_config(backend_name)
        password = remote_config.resolve_master_password()
        snapshots = get_backend(backend_name).list_snapshots(cfg, password)
    except BackupRemoteError as exc:
        _fail(str(exc))
    if not snapshots:
        print(f"No backups stored on {backend_name} yet.")
        return
    print(f"Backups on {backend_name}:")
    print(f"  {'id':<12} {'when':<28} {'size':>10}  file")
    for snap in snapshots:
        size = f"{snap.size_bytes} B" if snap.size_bytes is not None else "-"
        print(f"  {snap.id[:12]:<12} {snap.time:<28} {size:>10}  {snap.label}")


def cmd_restore(args):
    """``hermes restore --from <backend>``: download a snapshot and import it."""
    backend_name = getattr(args, "from_backend", None)
    if not backend_name:
        _fail("No backend given; use `hermes restore --from b2|hf|drive`")
    snapshot_id = getattr(args, "snapshot", None) or "latest"
    try:
        cfg = remote_config.get_backend_config(backend_name)
        password = remote_config.resolve_master_password()
        backend = get_backend(backend_name)
    except BackupRemoteError as exc:
        _fail(str(exc))
    tmpdir = Path(tempfile.mkdtemp(prefix="hermes-remote-restore-"))
    zip_path = tmpdir / "hermes-backup.zip"
    try:
        backend.download(cfg, snapshot_id, zip_path, password)
    except BackupRemoteError as exc:
        shutil.rmtree(tmpdir, ignore_errors=True)
        _fail(str(exc))
    print(f"Downloaded snapshot {snapshot_id} from {backend_name}; importing ...")
    from hermes_cli.backup import run_import

    result = run_import(Namespace(
        zipfile=str(zip_path),
        force=bool(getattr(args, "force", False)),
        keep_host=bool(getattr(args, "keep_host", False)),
        messaging_off=bool(getattr(args, "messaging_off", False))))
    shutil.rmtree(tmpdir, ignore_errors=True)
    return result
