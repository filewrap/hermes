"""Behaviour contracts for the /jb file logic (gateway/jb_instructions.py)."""
from __future__ import annotations

from gateway.jb_instructions import (
    current_instructions_file, read_text_once, resolve_jb_target, write_instructions)


def test_current_instructions_file_prefers_agents_md(tmp_path):
    (tmp_path / "agents.md").write_text("old agents")
    (tmp_path / "agent.md").write_text("old agent")
    assert current_instructions_file(tmp_path) == tmp_path / "agents.md"


def test_current_instructions_file_finds_agent_md_singular(tmp_path):
    (tmp_path / "agent.md").write_text("old agent")
    assert current_instructions_file(tmp_path) == tmp_path / "agent.md"


def test_current_instructions_file_skips_empty(tmp_path):
    (tmp_path / "agents.md").write_text("")
    (tmp_path / "agent.md").write_text("old agent")
    assert current_instructions_file(tmp_path) == tmp_path / "agent.md"


def test_current_instructions_file_none_when_absent(tmp_path):
    assert current_instructions_file(tmp_path) is None


def test_resolve_jb_target_keeps_basename(tmp_path):
    assert resolve_jb_target(tmp_path, "sub/agent.md") == tmp_path / "agent.md"
    assert resolve_jb_target(tmp_path, "agent.md") == tmp_path / "agent.md"


def test_resolve_jb_target_rejects_unsafe_names(tmp_path):
    assert resolve_jb_target(tmp_path, "") is None
    assert resolve_jb_target(tmp_path, "..") is None
    assert resolve_jb_target(tmp_path, ".") is None


def test_read_text_once_accepts_text(tmp_path):
    p = tmp_path / "agent.md"
    p.write_bytes(b"\xef\xbb\xbf# Instructions\nBe helpful.\n")
    assert read_text_once(p) == "# Instructions\nBe helpful.\n"


def test_read_text_once_rejects_binary(tmp_path):
    p = tmp_path / "agent.md"
    p.write_bytes(b"\x00\x01\x02binary")
    assert read_text_once(p) is None


def test_read_text_once_rejects_undecodable(tmp_path):
    p = tmp_path / "agent.md"
    p.write_bytes(b"\xff\xfe\xfd not utf-8")
    assert read_text_once(p) is None


def test_write_instructions_replaces_atomically(tmp_path):
    target = tmp_path / "agents.md"
    target.write_text("old")
    write_instructions(target, "new")
    assert target.read_text() == "new"
    assert not list(tmp_path.glob("*.jb-tmp"))


def test_one_main_backup_identical_and_untouched(tmp_path):
    from gateway.jb_instructions import (
        backup_message_link, ensure_main_backup, main_backup_state,
        record_backup_message, verify_backup)
    home = tmp_path / "home"
    old = tmp_path / "AGENTS.md"; old.write_text("default\n")
    backup, created = ensure_main_backup(home, old)
    assert created and backup.read_text() == "default\n"
    assert verify_backup(home, backup)
    for i in range(5):
        old.write_text(f"v{i}\n")
        again, created = ensure_main_backup(home, old)
        assert again == backup and not created
        assert backup.read_text() == "default\n"
    assert len(list((home / "jb-backups").glob("jb-main-backup-*.md"))) == 1
    record_backup_message(home, "-1001234567", "55")
    assert backup_message_link(main_backup_state(home)) == "https://t.me/c/1234567/55"
    record_backup_message(home, "999", "777")
    assert backup_message_link(main_backup_state(home)) is None
    backup.write_text("tampered\n")
    assert not verify_backup(home, backup)
