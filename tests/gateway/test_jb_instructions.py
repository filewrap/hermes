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
