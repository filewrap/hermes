"""Tests for multi-backend Hermes backup (restic/git engines + CLI surface).

Every backend stores the same artifact — a zip snapshot of the Hermes home,
encrypted for git backends — and every ``hermes backup setup`` refuses to
save until a real backup+restore+byte-compare cycle passes against that
backend.
"""

import argparse
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

RESTIC = shutil.which("restic")
needs_restic = pytest.mark.skipif(not RESTIC, reason="restic binary not installed")


def _settings(**overrides):
    settings = {
        "endpoint": "s3.us-east-005.backblazeb2.com",
        "region": "us-east-005",
        "bucket": "hermeskimakhichut",
        "access_key_id": "key-id",
        "secret_access_key": "key-secret",
        "password": "repo-password",
    }
    settings.update(overrides)
    return settings


def test_registry_has_twelve_backends():
    from hermes_cli.backup_backends import BACKENDS

    assert len(BACKENDS) == 12
    for name in ("b2", "drive", "dropbox", "gcs", "huggingface",
                 "minio", "mongodb", "onedrive", "oracle", "s3", "sftp", "wasabi"):
        assert name in BACKENDS, f"backend {name} is missing from the registry"
    for dead in ("r2", "telegram", "storj", "github"):
        assert dead not in BACKENDS, f"dead backend {dead} must not be offered"


def test_dead_backends_are_rejected():
    from hermes_cli.backup_backends import get_backend

    for dead in ("r2", "telegram", "storj", "github", "nope"):
        with pytest.raises(ValueError, match="unknown backup backend"):
            get_backend(dead)


def test_b2_repo_url_and_region_option():
    from hermes_cli.backup_backends import get_backend

    spec = get_backend("b2")
    settings = _settings()
    assert spec.repo_url(settings) == "s3:s3.us-east-005.backblazeb2.com/hermeskimakhichut"
    assert spec.restic_options(settings) == ["s3.region=us-east-005"]
    assert spec.kind == "restic-s3"


def test_s3_family_repo_urls_carry_endpoint_and_bucket():
    from hermes_cli.backup_backends import get_backend

    cases = {
        "s3": ("s3.amazonaws.com", "us-east-1"),
        "wasabi": ("s3.wasabisys.com", "us-east-1"),
        "gcs": ("storage.googleapis.com", "us"),
        "oracle": ("example.compat.objectstorage.us-ashburn-1.oraclecloud.com", "us-ashburn-1"),
    }
    for name, (endpoint, region) in cases.items():
        spec = get_backend(name)
        settings = _settings(endpoint=endpoint, region=region, bucket="my-bucket")
        assert spec.repo_url(settings) == f"s3:{endpoint}/my-bucket"
        assert spec.restic_options(settings) == [f"s3.region={region}"]


def test_minio_repo_url_keeps_http_endpoint():
    from hermes_cli.backup_backends import get_backend

    spec = get_backend("minio")
    settings = _settings(
        endpoint="http://127.0.0.1:9000", region="us-east-1", bucket="hermes-test")
    # Restic 0.16 has no s3.endpoint option: the endpoint (scheme included)
    # rides in the repo URL, so plain-HTTP MinIO gets s3:http://...
    assert spec.repo_url(settings) == "s3:http://127.0.0.1:9000/hermes-test"
    options = spec.restic_options(settings)
    assert options == ["s3.region=us-east-1"]


def test_rclone_repo_urls():
    from hermes_cli.backup_backends import get_backend

    for name, remote in (("drive", "drive"), ("dropbox", "dropbox"), ("onedrive", "onedrive")):
        spec = get_backend(name)
        settings = {"remote": remote, "path": "hermes-backup", "password": "repo-password"}
        assert spec.repo_url(settings) == f"rclone:{remote}:hermes-backup"
        assert spec.kind == "restic-rclone"


def test_sftp_repo_url():
    from hermes_cli.backup_backends import get_backend

    spec = get_backend("sftp")
    settings = {
        "host": "backup.example.com", "username": "root", "path": "/srv/hermes",
        "port": "22", "key_file": "/root/.ssh/id_ed25519", "password": "repo-password",
    }
    assert spec.repo_url(settings) == "sftp:root@backup.example.com:/srv/hermes"
    options = spec.restic_options(settings)
    assert "sftp.port=22" in options
    assert "sftp.private-key-file=/root/.ssh/id_ed25519" in options


def test_git_remote_urls():
    from hermes_cli.backup_backends import get_backend

    hf = get_backend("huggingface")
    assert hf.git_remote({"repo": "xkailashhh/hermes-backup", "branch": "main"}) == (
        "https://huggingface.co/datasets/xkailashhh/hermes-backup")


def test_prompts_cover_each_backends_own_values_and_no_password_prompt():
    from hermes_cli.backup_backends import BACKENDS

    for name, spec in BACKENDS.items():
        fields = [prompt.field for prompt in spec.prompts]
        assert len(fields) == len(set(fields)), f"{name} prompts repeat a field"
        for prompt in spec.prompts:
            assert prompt.field, f"{name} has a prompt with no field"
            assert prompt.label, f"{name}.{prompt.field} has no label"
        # The master password is resolved per run by the core, never prompted
        # for as a backend value and never stored.
        assert "password" not in fields, f"{name} must not prompt for the password"
    secrets = {p.field for spec in BACKENDS.values() for p in spec.prompts if p.secret}
    assert {"access_key_id", "secret_access_key", "token"} <= secrets


def test_prompt_defaults():
    from hermes_cli.backup_backends import get_backend

    drive = {p.field: p.default for p in get_backend("drive").prompts}
    assert drive["remote"] == "drive"
    assert drive["path"] == "hermes-backup"
    sftp = {p.field: p.default for p in get_backend("sftp").prompts}
    assert sftp["port"] == "22"
    hf = {p.field: p.default for p in get_backend("huggingface").prompts}
    assert hf["branch"] == "main"


def test_mongodb_prompts_carry_sane_defaults():
    from hermes_cli.backup_backends import get_backend

    spec = get_backend("mongodb")
    assert spec.kind == "mongodb"
    defaults = {p.field: p.default for p in spec.prompts}
    assert defaults["uri"] == "mongodb://127.0.0.1:27017"
    assert defaults["database"] == "hermes-backup"
    assert defaults["bucket"] == "hermes-backup"
    assert {p.field for p in spec.prompts if p.secret} == {"uri"}


def _mongo_available():
    try:
        import pymongo

        client = pymongo.MongoClient("mongodb://127.0.0.1:27099",
                                     serverSelectionTimeoutMS=2000)
        client.admin.command("ping")
        client.close()
        return True
    except Exception:
        return False


needs_mongo = pytest.mark.skipif(not _mongo_available(),
                                 reason="no local mongod on 127.0.0.1:27099")


@needs_mongo
def test_mongodb_full_cycle_through_the_engine(tmp_path):
    import pymongo

    from hermes_cli.backup_backends import (
        get_backend, mongodb_download, mongodb_list, mongodb_test_cycle,
        mongodb_upload,
    )

    spec = get_backend("mongodb")
    settings = {"uri": "mongodb://127.0.0.1:27099",
                "database": "hermes-backup-test", "bucket": "hermes-backup-test"}
    try:
        ok, detail = mongodb_test_cycle(spec, settings, "cycle-password")
        assert ok, detail
        zip_path = tmp_path / "snapshot.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("config.yaml", "model: test\n")
            zf.writestr("state.db", b"\x00" * 64)
        ok, detail = mongodb_upload(spec, settings, zip_path=zip_path,
                                    label="test", password="cycle-password")
        assert ok, detail
        ok, rows = mongodb_list(spec, settings)
        assert ok, rows
        assert rows, "upload left no listable snapshot"
        ok, downloaded = mongodb_download(spec, settings, snapshot="latest",
                                          password="cycle-password")
        assert ok, downloaded
        assert downloaded == zip_path.read_bytes()
        ok, reason = mongodb_download(spec, settings, snapshot="latest",
                                      password="wrong-password")
        assert not ok
        assert "Wrong master password" in reason
    finally:
        pymongo.MongoClient("mongodb://127.0.0.1:27099").drop_database(
            "hermes-backup-test")


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
needs_rclone = pytest.mark.skipif(shutil.which("rclone") is None, reason="rclone not installed")


@needs_git
def test_git_engine_roundtrip_on_a_local_bare_repo(tmp_path, monkeypatch):
    """The git engine (the Hugging Face path) against a local bare repo:
    upload, list, download, byte compare, wrong password refused."""
    from hermes_cli.backup_backends import (
        BackendSpec, PromptSpec, git_download, git_list, git_upload,
    )

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    spec = BackendSpec(
        name="huggingface", kind="git", title="Hugging Face dataset",
        blurb="test-only local bare repo",
        prompts=(PromptSpec("repo", "Dataset repo (owner/name)"),
                 PromptSpec("branch", "Branch", default="main"),
                 PromptSpec("token", "Hugging Face token", secret=True)),
        git_template=str(bare))
    settings = {"repo": "x/y", "branch": "main", "token": "test-token"}
    zip_path = tmp_path / "snapshot.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("config.yaml", "model: test\n")
    ok, detail = git_upload(spec, settings, zip_path=zip_path, label="test",
                            password="cycle-password")
    assert ok, detail
    ok, rows = git_list(spec, settings)
    assert ok, rows
    assert rows, "upload left no listable snapshot"
    ok, downloaded = git_download(spec, settings, snapshot="latest",
                                  password="cycle-password")
    assert ok, downloaded
    assert downloaded == zip_path.read_bytes()
    ok, reason = git_download(spec, settings, snapshot="latest",
                              password="wrong-password")
    assert not ok
    assert "Wrong master password" in reason


@needs_rclone
def test_rclone_test_cycle_passes_on_a_local_remote(tmp_path, monkeypatch):
    """The rclone path (Drive/Dropbox/OneDrive) against a local rclone remote."""
    from hermes_cli.backup_backends import run_test_cycle

    config = tmp_path / "rclone.conf"
    monkeypatch.setenv("RCLONE_CONFIG", str(config))
    created = subprocess.run(
        ["rclone", "config", "create", "localtest", "local"],
        capture_output=True, text=True, timeout=60)
    assert created.returncode == 0, created.stderr
    ok, detail = run_test_cycle(
        repo_url=f"rclone:localtest:{tmp_path / 'remote'}",
        password="cycle-password", env={}, options=[],
        source_files={"proof.txt": b"hermes backup test\n"},
    )
    assert ok, detail


def test_restore_errors_say_what_went_wrong_and_what_to_do():
    from hermes_cli.backup_backends import _plain_download_error, get_backend

    spec = get_backend("b2")
    assert "Wrong backup password" in _plain_download_error(
        "Fatal: wrong password or no key found", spec)
    assert "No backup found" in _plain_download_error(
        "Fatal: unable to open config file", spec)
    assert "credentials were rejected" in _plain_download_error(
        "AccessDenied: InvalidAccessKeyId", spec)
    assert "Could not reach" in _plain_download_error(
        "dial tcp: connection refused", spec)
    assert "failed its checksum" in _plain_download_error(
        "downloaded snapshot failed its checksum", spec)
    assert "damaged" in _plain_download_error(
        "snapshot.zip.enc is truncated or damaged", spec)
    assert "No snapshot with that id" in _plain_download_error(
        "no snapshot matching 'abc' in Backblaze B2", spec)
    plain = _plain_download_error("some unknown engine failure", spec)
    assert "some unknown engine failure" in plain
    assert "run the restore again" in plain


def test_setup_asks_a_secret_prompt_that_only_has_a_default(tmp_path, monkeypatch):
    """A secret prompt with a default (the MongoDB URI) must still be asked:
    the default is not a stored value."""
    import json

    import hermes_cli.backup_backends as backends

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BACKUP_PASSWORD", "pw")
    monkeypatch.setattr(backends, "mongodb_test_cycle",
                        lambda spec, settings, password: (True, "test cycle passed"))
    answers = iter(["mongodb://127.0.0.1:27099", "", ""])
    code = backends.run_setup(
        "mongodb", input_fn=lambda prompt="": next(answers),
        secret_fn=lambda prompt="": next(answers), print_fn=lambda *a: None)
    assert code == 0
    stored = json.loads((home / "backup-remotes.json").read_text(encoding="utf-8"))
    assert stored["backends"]["mongodb"]["uri"] == "mongodb://127.0.0.1:27099"


def test_restore_refuses_while_the_gateway_runs(tmp_path, monkeypatch):
    import json

    import hermes_cli.backup_backends as backends

    home = tmp_path / "home"
    home.mkdir()
    (home / "backup-remotes.json").write_text(json.dumps({
        "version": 1, "backends": {"s3": {
            "endpoint": "s3.amazonaws.com", "region": "us-east-1", "bucket": "b",
            "access_key_id": "k", "secret_access_key": "s"}}}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BACKUP_PASSWORD", "pw")
    monkeypatch.setattr(backends, "_running_gateway_pid", lambda: 4242)

    def _no_download(*args, **kwargs):
        raise AssertionError("restore must not download while the gateway runs")

    monkeypatch.setattr(backends, "run_restic", _no_download)
    messages = []
    code = backends.run_restore(
        "s3", print_fn=lambda *a: messages.append(" ".join(str(x) for x in a)))
    assert code == 1
    assert any("hermes gateway stop" in m for m in messages)


def test_find_restic_reports_a_real_executable_or_nothing():
    from hermes_cli.backup_backends import find_restic

    found = find_restic()
    assert found is None or Path(found).is_file()


@needs_restic
def test_restic_test_cycle_passes_on_a_local_repo(tmp_path):
    from hermes_cli.backup_backends import run_test_cycle

    ok, detail = run_test_cycle(
        repo_url=str(tmp_path / "repo"),
        password="cycle-password",
        env={},
        options=[],
        source_files={"proof.txt": b"hermes backup test\n", "nested/deep.txt": b"deep\n"},
    )
    assert ok, detail


@needs_restic
def test_compare_trees_detects_tampering(tmp_path):
    from hermes_cli.backup_backends import _compare_trees

    target = tmp_path / "restored"
    (target / "nested").mkdir(parents=True)
    (target / "proof.txt").write_bytes(b"original\n")
    (target / "nested" / "deep.txt").write_bytes(b"deep\n")
    expected = {"proof.txt": b"original\n", "nested/deep.txt": b"deep\n"}
    assert _compare_trees(target, expected) is True
    (target / "proof.txt").write_bytes(b"tampered\n")
    assert _compare_trees(target, expected) is False
    assert _compare_trees(target, {"proof.txt": b"original\n", "missing.txt": b"x"}) is False


def test_snapshot_encryption_roundtrip_and_wrong_password_fails(tmp_path):
    from hermes_cli.backup_remote import crypto as remote_crypto
    from hermes_cli.backup_remote.errors import BackupRemoteError

    plain = tmp_path / "plain.zip"
    plain.write_bytes(b"zip-bytes-are-here" * 64)
    enc = tmp_path / "plain.zip.enc"
    remote_crypto.encrypt_archive(plain, enc, "repo-password")
    assert enc.read_bytes() != plain.read_bytes()
    out = tmp_path / "plain.out.zip"
    remote_crypto.decrypt_archive(enc, out, "repo-password")
    assert out.read_bytes() == plain.read_bytes()
    with pytest.raises(BackupRemoteError, match="password|damaged"):
        remote_crypto.decrypt_archive(enc, tmp_path / "wrong.out.zip", "wrong-password")


def test_config_reader_returns_configured_backend(tmp_path, monkeypatch):
    import json

    from hermes_cli.backup_backends import resolve_settings

    home = tmp_path / "home"
    home.mkdir()
    (home / "backup-remotes.json").write_text(json.dumps({
        "version": 1,
        "backends": {"b2": {
            "endpoint": "s3.us-east-005.backblazeb2.com",
            "region": "cfg-region",
            "bucket": "cfg-bucket",
            "access_key_id": "store-key-id",
            "secret_access_key": "store-key-secret",
        }},
    }), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    settings = resolve_settings("b2", hermes_home=home)
    assert settings["bucket"] == "cfg-bucket"
    assert settings["region"] == "cfg-region"
    assert settings["access_key_id"] == "store-key-id"


def test_backup_parser_accepts_setup_upload_and_list():
    from hermes_cli.subcommands.backup import build_backup_parser

    parser = argparse.ArgumentParser()
    build_backup_parser(parser.add_subparsers(dest="command"), cmd_backup=lambda args: None)
    assert parser.parse_args(["backup", "setup", "b2"]).backup_action == "setup"
    assert parser.parse_args(["backup", "setup", "b2"]).backend == "b2"
    assert parser.parse_args(["backup", "--upload", "b2"]).upload == "b2"
    assert parser.parse_args(["backup", "--list", "b2"]).list == "b2"
    assert parser.parse_args(["backup"]).upload is None
    assert parser.parse_args(["backup"]).list is None


def test_restore_parser_defaults():
    from hermes_cli.subcommands.restore import build_restore_parser

    parser = argparse.ArgumentParser()
    build_restore_parser(parser.add_subparsers(dest="command"), cmd_restore=lambda args: None)
    args = parser.parse_args(["restore", "--from", "b2"])
    assert args.backend == "b2"
    assert args.snapshot == "latest"
    assert args.force is False
    assert parser.parse_args(["restore", "--from", "b2", "--snapshot", "abc123"]).snapshot == "abc123"
    assert parser.parse_args(["restore", "--from", "b2", "--force"]).force is True


@needs_restic
def test_setup_refuses_to_save_when_verification_fails(tmp_path, monkeypatch):
    import json

    from hermes_cli.backup_backends import run_setup

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BACKUP_PASSWORD", "setup-password")
    answers = iter([
        "http://127.0.0.1:1",  # endpoint: nothing listens here
        "us-east-1",  # region
        "setup-fail-bucket",  # bucket
        "bad-key-id",  # access key id
        "bad-key-secret",  # secret access key
    ])
    code = run_setup("s3", input_fn=lambda prompt="": next(answers), print_fn=lambda *a: None)
    assert code != 0
    store = home / "backup-remotes.json"
    assert not store.exists() or "setup-fail-bucket" not in store.read_text(encoding="utf-8")
    if store.exists():
        assert json.loads(store.read_text(encoding="utf-8")).get("backends", {}) == {}
