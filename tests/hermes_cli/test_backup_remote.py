"""Tests for hermes remote backups (B2 / Hugging Face / Drive).

Behaviour contracts only: config round-trips, archive encryption, password
resolution, and the backend runners behind stubbed executables. Tests never
reach the network and never touch the real Hermes home.
"""

import json
import os
import stat
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest

from hermes_cli.backup_remote import config as remote_config
from hermes_cli.backup_remote import crypto as remote_crypto
from hermes_cli.backup_remote.errors import BackupRemoteError


@pytest.fixture
def remote_home(tmp_path, monkeypatch):
    """A temp Hermes home; HERMES_HOME points at it for the whole test."""
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


# ---------------------------------------------------------------------------
# Config store
# ---------------------------------------------------------------------------

def test_config_round_trip_and_private_mode(remote_home):
    cfg = {"version": 1, "backends": {"b2": {"bucket": "my-bucket", "region": "us-east-005"}}}
    path = remote_config.save_config(cfg)
    assert path == remote_home / "backup-remotes.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert remote_config.load_config() == cfg


def test_config_missing_file_loads_empty(remote_home):
    assert remote_config.load_config() == {}


def test_config_corrupt_file_reports_path_not_traceback(remote_home):
    (remote_home / "backup-remotes.json").write_text("{not json")
    with pytest.raises(BackupRemoteError) as excinfo:
        remote_config.load_config()
    assert "backup-remotes.json" in str(excinfo.value)


def test_config_overwrite_keeps_private_mode(remote_home):
    remote_config.save_config({"version": 1, "backends": {}})
    remote_config.save_config({"version": 1, "backends": {"huggingface": {"repo": "u/r"}}})
    path = remote_home / "backup-remotes.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert remote_config.load_config()["backends"]["huggingface"]["repo"] == "u/r"


def test_get_backend_config_missing_names_setup(remote_home):
    with pytest.raises(BackupRemoteError) as excinfo:
        remote_config.get_backend_config("b2")
    assert "hermes backup setup" in str(excinfo.value)


def test_get_backend_config_returns_stored_entry(remote_home):
    remote_config.save_config({"version": 1, "backends": {"drive": {"remote": "gdrive"}}})
    assert remote_config.get_backend_config("drive") == {"remote": "gdrive"}


# ---------------------------------------------------------------------------
# Master password resolution
# ---------------------------------------------------------------------------

def test_password_from_env(remote_home, monkeypatch):
    monkeypatch.setenv("HERMES_BACKUP_PASSWORD", "env-secret")
    assert remote_config.resolve_master_password() == "env-secret"


def test_password_from_file(remote_home, monkeypatch):
    pw_file = remote_home / "backup-password"
    pw_file.write_text("file-secret\n")
    monkeypatch.setenv("HERMES_BACKUP_PASSWORD_FILE", str(pw_file))
    assert remote_config.resolve_master_password() == "file-secret"


def test_password_env_wins_over_file(remote_home, monkeypatch):
    pw_file = remote_home / "backup-password"
    pw_file.write_text("file-secret\n")
    monkeypatch.setenv("HERMES_BACKUP_PASSWORD_FILE", str(pw_file))
    monkeypatch.setenv("HERMES_BACKUP_PASSWORD", "env-secret")
    assert remote_config.resolve_master_password() == "env-secret"


def test_password_prompt_when_nothing_set(remote_home, monkeypatch):
    monkeypatch.delenv("HERMES_BACKUP_PASSWORD", raising=False)
    monkeypatch.delenv("HERMES_BACKUP_PASSWORD_FILE", raising=False)
    with patch("hermes_cli.backup_remote.config.getpass.getpass", return_value="typed-secret"):
        assert remote_config.resolve_master_password() == "typed-secret"


def test_password_empty_prompt_is_an_error(remote_home, monkeypatch):
    monkeypatch.delenv("HERMES_BACKUP_PASSWORD", raising=False)
    monkeypatch.delenv("HERMES_BACKUP_PASSWORD_FILE", raising=False)
    with patch("hermes_cli.backup_remote.config.getpass.getpass", return_value=""):
        with pytest.raises(BackupRemoteError):
            remote_config.resolve_master_password()


def test_password_file_missing_is_an_error(remote_home, monkeypatch):
    monkeypatch.delenv("HERMES_BACKUP_PASSWORD", raising=False)
    monkeypatch.setenv("HERMES_BACKUP_PASSWORD_FILE", str(remote_home / "nope"))
    with pytest.raises(BackupRemoteError):
        remote_config.resolve_master_password()


def test_save_password_file_is_private(remote_home):
    path = remote_config.save_password_file("my-secret")
    assert path == remote_home / "backup-password"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text() == "my-secret\n"


# ---------------------------------------------------------------------------
# Archive encryption (Fernet chunks, PBKDF2-derived key)
# ---------------------------------------------------------------------------

def test_encrypt_decrypt_round_trip(tmp_path):
    src = tmp_path / "a.zip"
    src.write_bytes(b"hermes backup bytes" * 100)
    enc = tmp_path / "a.enc"
    out = tmp_path / "a.out.zip"
    remote_crypto.encrypt_archive(src, enc, "pw123")
    assert enc.read_bytes() != src.read_bytes()
    remote_crypto.decrypt_archive(enc, out, "pw123")
    assert out.read_bytes() == src.read_bytes()


def test_encrypt_decrypt_multi_chunk_file(tmp_path):
    src = tmp_path / "big.bin"
    src.write_bytes(os.urandom(9 * 1024 * 1024 + 123))
    enc = tmp_path / "big.enc"
    out = tmp_path / "big.out"
    remote_crypto.encrypt_archive(src, enc, "pw123")
    remote_crypto.decrypt_archive(enc, out, "pw123")
    assert out.read_bytes() == src.read_bytes()


def test_decrypt_wrong_password_is_an_error(tmp_path):
    src = tmp_path / "a.zip"
    src.write_bytes(b"secret data")
    enc = tmp_path / "a.enc"
    remote_crypto.encrypt_archive(src, enc, "right-password")
    with pytest.raises(BackupRemoteError) as excinfo:
        remote_crypto.decrypt_archive(enc, tmp_path / "out", "wrong-password")
    assert "password" in str(excinfo.value).lower()


def test_decrypt_tampered_archive_is_an_error(tmp_path):
    src = tmp_path / "a.zip"
    src.write_bytes(b"secret data" * 50)
    enc = tmp_path / "a.enc"
    remote_crypto.encrypt_archive(src, enc, "pw123")
    data = bytearray(enc.read_bytes())
    data[-5] ^= 0xFF
    enc.write_bytes(bytes(data))
    with pytest.raises(BackupRemoteError):
        remote_crypto.decrypt_archive(enc, tmp_path / "out", "pw123")


def test_decrypt_non_backup_file_is_an_error(tmp_path):
    plain = tmp_path / "plain.bin"
    plain.write_bytes(b"not an encrypted archive")
    with pytest.raises(BackupRemoteError):
        remote_crypto.decrypt_archive(plain, tmp_path / "out", "pw123")


def test_encrypt_missing_source_is_an_error(tmp_path):
    with pytest.raises(BackupRemoteError):
        remote_crypto.encrypt_archive(tmp_path / "nope.zip", tmp_path / "out.enc", "pw123")


def test_encrypted_archive_name_mentions_format(tmp_path):
    src = tmp_path / "a.zip"
    src.write_bytes(b"x")
    enc = tmp_path / "a.enc"
    remote_crypto.encrypt_archive(src, enc, "pw123")
    assert enc.read_bytes()[: len(remote_crypto.MAGIC)] == remote_crypto.MAGIC


# ---------------------------------------------------------------------------
# Restic (B2) backend behind a stub executable
# ---------------------------------------------------------------------------

RESTIC_STUB = '''#!/usr/bin/env python3
"""Stub restic: answers snapshots/init/backup/dump from env vars."""
import json
import os
import sys


def main():
    mode = os.environ.get("RESTIC_STUB_MODE", "ok")
    password = os.environ.get("RESTIC_PASSWORD", "")
    argv = sys.argv[1:]
    tokens = []
    i = 0
    while i < len(argv):
        if argv[i] in ("-r", "-o"):
            i += 2
            continue
        tokens.append(argv[i])
        i += 1
    cmd = tokens[0] if tokens else ""
    if cmd == "snapshots":
        if mode == "no-repo":
            print("Fatal: unable to open config file: Stat: The specified key does not exist.",
                  file=sys.stderr)
            return 1
        if password != "right-pw":
            print("Fatal: wrong password", file=sys.stderr)
            return 1
        print(os.environ.get("RESTIC_STUB_SNAPSHOTS", "[]"))
        return 0
    if cmd == "init":
        print("created restic repository deadbeef01 at s3:example/bucket")
        return 0
    if cmd == "backup":
        print(json.dumps({"message_type": "status", "percent_done": 1.0}))
        print(json.dumps({"message_type": "summary", "snapshot_id": "abc12345"}))
        return 0
    if cmd == "dump":
        sys.stdout.buffer.write(b"ZIP-BYTES")
        return 0
    print(f"stub: unknown command {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
'''


@pytest.fixture
def stub_restic(tmp_path, monkeypatch):
    """A stub `restic` on PATH; behaviour via RESTIC_STUB_MODE."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "restic"
    stub.write_text(RESTIC_STUB)
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    return bindir


def _b2_cfg():
    return {
        "endpoint": "s3.us-east-005.backblazeb2.com",
        "region": "us-east-005",
        "bucket": "test-bucket",
        "key_id": "keyid123",
        "application_key": "appkey456",
    }


def test_b2_test_connection_ok(stub_restic, monkeypatch):
    from hermes_cli.backup_remote import restic_backend

    monkeypatch.setenv("RESTIC_STUB_SNAPSHOTS", "[]")
    assert "test-bucket" in restic_backend.BACKEND.test_connection(_b2_cfg(), "right-pw")


def test_b2_test_connection_no_repo(stub_restic, monkeypatch):
    from hermes_cli.backup_remote import restic_backend

    monkeypatch.setenv("RESTIC_STUB_MODE", "no-repo")
    with pytest.raises(BackupRemoteError) as excinfo:
        restic_backend.BACKEND.test_connection(_b2_cfg(), "right-pw")
    assert "no restic repository" in str(excinfo.value)


def test_b2_test_connection_wrong_password(stub_restic):
    from hermes_cli.backup_remote import restic_backend

    with pytest.raises(BackupRemoteError) as excinfo:
        restic_backend.BACKEND.test_connection(_b2_cfg(), "wrong-pw")
    assert "Wrong master password" in str(excinfo.value)


def test_b2_missing_binary_is_an_error(tmp_path, monkeypatch):
    from hermes_cli.backup_remote import restic_backend

    monkeypatch.setattr(restic_backend.shutil, "which", lambda *_a, **_k: None)
    with pytest.raises(BackupRemoteError) as excinfo:
        restic_backend.BACKEND.test_connection(_b2_cfg(), "right-pw")
    assert "restic is not installed" in str(excinfo.value)


def test_b2_missing_config_key_is_an_error(stub_restic):
    from hermes_cli.backup_remote import restic_backend

    cfg = _b2_cfg()
    del cfg["bucket"]
    with pytest.raises(BackupRemoteError) as excinfo:
        restic_backend.BACKEND.test_connection(cfg, "right-pw")
    assert "bucket" in str(excinfo.value)


def test_b2_upload_returns_snapshot_id(stub_restic, tmp_path):
    from hermes_cli.backup_remote import restic_backend

    zip_path = tmp_path / "hermes-backup.zip"
    zip_path.write_bytes(b"zip")
    assert restic_backend.BACKEND.upload(_b2_cfg(), zip_path, "right-pw") == "abc12345"


def test_b2_list_maps_snapshots(stub_restic, monkeypatch):
    from hermes_cli.backup_remote import restic_backend

    monkeypatch.setenv("RESTIC_STUB_SNAPSHOTS", json.dumps([
        {"id": "bbb", "time": "2026-12-04T10:00:00Z", "paths": ["/tmp/new.zip"]},
        {"id": "aaa", "time": "2026-12-03T10:00:00Z", "paths": ["/tmp/old.zip"]},
    ]))
    snaps = restic_backend.BACKEND.list_snapshots(_b2_cfg(), "right-pw")
    assert [s.id for s in snaps] == ["aaa", "bbb"]
    assert snaps[0].label == "/tmp/old.zip"


def test_b2_download_streams_bytes(stub_restic, monkeypatch, tmp_path):
    from hermes_cli.backup_remote import restic_backend

    monkeypatch.setenv("RESTIC_STUB_SNAPSHOTS", json.dumps([
        {"id": "abc12345", "time": "2026-12-04T10:00:00Z", "paths": ["/tmp/x.zip"]},
    ]))
    dest = tmp_path / "restored.zip"
    restic_backend.BACKEND.download(_b2_cfg(), "latest", dest, "right-pw")
    assert dest.read_bytes() == b"ZIP-BYTES"


def test_b2_download_unknown_snapshot_is_an_error(stub_restic, monkeypatch, tmp_path):
    from hermes_cli.backup_remote import restic_backend

    monkeypatch.setenv("RESTIC_STUB_SNAPSHOTS", "[]")
    with pytest.raises(BackupRemoteError) as excinfo:
        restic_backend.BACKEND.download(_b2_cfg(), "nope", tmp_path / "out.zip", "right-pw")
    assert "No B2 snapshot" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Commands: upload / list / restore (backends faked)
# ---------------------------------------------------------------------------

class _FakeBackend:
    def __init__(self):
        self.uploaded = []
        self.downloaded = []

    def test_connection(self, cfg, password):
        return "ok"

    def upload(self, cfg, zip_path, password):
        self.uploaded.append((cfg, zip_path, password))
        return "snap-1"

    def list_snapshots(self, cfg, password):
        from hermes_cli.backup_remote.backends import SnapshotInfo

        return [SnapshotInfo(id="snap-1", time="2026-12-04T10:00:00Z",
                             size_bytes=123, label="hermes-backup.zip")]

    def download(self, cfg, snapshot_id, dest_path, password):
        self.downloaded.append((cfg, snapshot_id, dest_path, password))
        Path(dest_path).write_bytes(b"fake-zip")
        return Path(dest_path)


@pytest.fixture
def fake_backend(monkeypatch):
    from hermes_cli.backup_remote import commands as remote_commands

    fake = _FakeBackend()
    monkeypatch.setattr(remote_commands, "get_backend", lambda _name: fake)
    return fake


def test_cmd_upload_creates_zip_and_uploads(remote_home, monkeypatch, fake_backend, tmp_path):
    from hermes_cli.backup_remote import commands as remote_commands

    monkeypatch.setenv("HERMES_BACKUP_PASSWORD", "pw")
    remote_config.save_config({"version": 1, "backends": {"b2": _b2_cfg()}})
    zip_path = tmp_path / "made.zip"
    zip_path.write_bytes(b"zip")
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    monkeypatch.setattr(
        remote_commands, "_make_local_zip", lambda: (zip_path, tmpdir))
    args = Namespace(upload="b2", quick=False)
    remote_commands.cmd_backup_upload(args)
    assert fake_backend.uploaded[0][1] == zip_path
    assert fake_backend.uploaded[0][2] == "pw"


def test_cmd_upload_unconfigured_backend_exits(remote_home, monkeypatch, capsys):
    from hermes_cli.backup_remote import commands as remote_commands

    monkeypatch.setenv("HERMES_BACKUP_PASSWORD", "pw")
    with pytest.raises(SystemExit):
        remote_commands.cmd_backup_upload(Namespace(upload="huggingface", quick=False))
    assert "not configured" in capsys.readouterr().err


def test_cmd_list_prints_snapshots(remote_home, monkeypatch, fake_backend, capsys):
    from hermes_cli.backup_remote import commands as remote_commands

    monkeypatch.setenv("HERMES_BACKUP_PASSWORD", "pw")
    remote_config.save_config({"version": 1, "backends": {"huggingface": {"repo": "u/r"}}})
    remote_commands.cmd_backup_list(Namespace(list_remote="huggingface"))
    out = capsys.readouterr().out
    assert "snap-1" in out and "hermes-backup.zip" in out


def test_cmd_restore_downloads_and_imports(remote_home, monkeypatch, fake_backend):
    from hermes_cli.backup_remote import commands as remote_commands

    import hermes_cli.backup as backup_mod

    monkeypatch.setenv("HERMES_BACKUP_PASSWORD", "pw")
    remote_config.save_config({"version": 1, "backends": {"drive": {"remote": "g"}}})
    seen = {}

    def _fake_import(args):
        seen["zipfile"] = args.zipfile
        # The command deletes its temp dir after importing, so read the bytes here.
        seen["zipfile_bytes"] = Path(args.zipfile).read_bytes()
        seen["force"] = args.force
        seen["keep_host"] = args.keep_host
        return 0

    monkeypatch.setattr(backup_mod, "run_import", _fake_import)
    result = remote_commands.cmd_restore(
        Namespace(from_backend="drive", snapshot="latest", force=True,
                  keep_host=False, messaging_off=False))
    assert result == 0
    assert seen["force"] is True
    assert seen["zipfile_bytes"] == b"fake-zip"
    assert fake_backend.downloaded[0][1] == "latest"


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------

def test_backup_parser_upload_and_list_flags():
    import argparse

    from hermes_cli.subcommands.backup import build_backup_parser

    parser = argparse.ArgumentParser()
    build_backup_parser(parser.add_subparsers(dest="command"), cmd_backup=lambda a: None)
    args = parser.parse_args(["backup", "--upload", "b2"])
    assert args.upload == "b2"
    args = parser.parse_args(["backup", "--list", "huggingface"])
    assert args.list == "huggingface"


def test_restore_parser_flags():
    import argparse

    from hermes_cli.subcommands.restore import build_restore_parser

    parser = argparse.ArgumentParser()
    build_restore_parser(parser.add_subparsers(dest="command"), cmd_restore=lambda a: None)
    args = parser.parse_args(["restore", "--from", "drive", "--snapshot", "abc123"])
    assert args.backend == "drive"
    assert args.snapshot == "abc123"
    assert args.force is False
