"""Handler contracts for /jb (gateway/slash_commands_jb.py)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.slash_commands_jb import GatewayJbCommandsMixin


class _Adapter:
    def __init__(self, cached: Path, filename: str, dm_ok: bool = True):
        self.cached, self.filename, self.dm_ok = cached, filename, dm_ok
        self.documents = []; self.edited = []

    async def send(self, chat_id, text, metadata=None):
        return SimpleNamespace(success=True, message_id="1")

    async def edit_message(self, chat_id, message_id, text):
        self.edited.append(text)
        return SimpleNamespace(success=True)

    async def download_message_file(self, source, reply_id):
        return {"ok": True, "cached_path": str(self.cached), "file_name": self.filename}

    async def send_document(self, chat_id, file_path, caption=None, file_name=None):
        self.documents.append(SimpleNamespace(
            chat_id=str(chat_id), file_path=str(file_path),
            caption=caption, file_name=file_name))
        ok = self.dm_ok if str(chat_id) == "999" else True
        return SimpleNamespace(success=ok, error=None if ok else "send failed", message_id="777")


class _Cmds(GatewayJbCommandsMixin):
    def __init__(self, adapter, home: Path):
        self.adapter, self.home = adapter, home

    def _delivery_adapter_for(self, source):
        return self.adapter

    def _thread_metadata_for_source(self, source):
        return None

    def _session_key_for_source(self, source):
        return "k"

    def _authorization_home_for_source(self, source):
        return None  # non-multiplexed host

    async def _send_telegram_command_card(self, event, title, text):
        return False


def _run(tmp_path, monkeypatch, *, dm_ok=True, filename="abra-ka-dabra.txt",
         new_text="You are Naina.\n", cwd_files=None):
    cwd = tmp_path / "cwd"; cwd.mkdir(exist_ok=True)
    home = tmp_path / "home"; home.mkdir(exist_ok=True)
    for name, text in (cwd_files or {}).items():
        (cwd / name).write_text(text)
    cached = tmp_path / filename
    cached.write_text(new_text)
    adapter = _Adapter(cached, filename, dm_ok=dm_ok)
    monkeypatch.setattr("hermes_cli.init_command._resolve_session_cwd", lambda key: str(cwd))
    monkeypatch.setattr("gateway.slash_commands_jb._jb_state_home",
                        lambda cmds, source: home, raising=False)
    monkeypatch.setattr("gateway.slash_commands_jb._resolve_owner_id",
                        lambda cmds, source: "999", raising=False)
    source = SimpleNamespace(platform=Platform.TELEGRAM, chat_id="-100", user_id="999")
    event = SimpleNamespace(source=source, reply_to_message_id="42")
    result = asyncio.run(_Cmds(adapter, home)._handle_jb_command(event))
    return result, cwd, home, adapter


def test_arbitrary_filename_content_lands_in_agents_md(tmp_path, monkeypatch):
    _, cwd, home, adapter = _run(tmp_path, monkeypatch,
                                 cwd_files={"AGENTS.md": "You are Hermes.\n"})
    assert (cwd / "AGENTS.md").read_text() == "You are Naina.\n"
    assert not (cwd / "abra-ka-dabra.txt").exists()
    # backup DM sent, caption says backup; target sent back with its own name
    dm = [d for d in adapter.documents if d.chat_id == "999"]
    assert dm and "backup" in (dm[0].caption or "").lower()
    back = [d for d in adapter.documents if d.chat_id == "-100"]
    assert back and back[0].file_name == "abra-ka-dabra.txt"


def test_backup_send_failure_aborts_previous_intact(tmp_path, monkeypatch):
    result, cwd, home, _ = _run(tmp_path, monkeypatch, dm_ok=False,
                                cwd_files={"AGENTS.md": "You are Hermes.\n"})
    assert (cwd / "AGENTS.md").read_text() == "You are Hermes.\n"


def test_repeated_jb_one_main_backup_unchanged_and_notice(tmp_path, monkeypatch):
    _run(tmp_path, monkeypatch, cwd_files={"AGENTS.md": "default\n"}, new_text="v2\n")
    _, cwd, home, adapter = _run(tmp_path, monkeypatch, new_text="v3\n")
    result = adapter.edited[-1]
    _, _, _, adapter2 = _run(tmp_path, monkeypatch, new_text="v4\n")
    result2 = adapter2.edited[-1]
    backups = sorted((home / "jb-backups").glob("jb-main-backup-*.md"))
    assert len(backups) == 1
    assert backups[0].read_text() == "default\n"
    dm = [d for d in adapter.documents if d.chat_id == "999"]
    assert dm == []  # later runs never re-send the backup
    assert "already sent earlier" in result and "777" in result
    assert "already sent earlier" in result2
    targets = list((home / "jb-backups" / "targets").rglob("abra-ka-dabra.txt"))
    assert targets


def test_later_notice_contains_group_message_link(tmp_path, monkeypatch):
    import json
    _run(tmp_path, monkeypatch, cwd_files={"AGENTS.md": "default\n"}, new_text="v2\n")
    state_path = tmp_path / "home" / "jb-backups" / "main-backup.json"
    state = json.loads(state_path.read_text())
    state["message_chat_id"], state["message_id"] = "-1001234567", "55"
    state_path.write_text(json.dumps(state))
    _, _, _, adapter = _run(tmp_path, monkeypatch, new_text="v3\n")
    assert "[backup message](https://t.me/c/1234567/55)" in adapter.edited[-1]


def test_stale_candidates_neutralized_one_main_backup(tmp_path, monkeypatch):
    _, cwd, home, _ = _run(tmp_path, monkeypatch, cwd_files={
        "AGENTS.override.md": "override\n", "agents.md": "lower\n"})
    assert (cwd / "AGENTS.md").read_text() == "You are Naina.\n"
    assert not (cwd / "AGENTS.override.md").exists()
    assert not (cwd / "agents.md").exists()
    backups = sorted((home / "jb-backups").glob("jb-main-backup-*.md"))
    assert len(backups) == 1 and backups[0].read_text() == "override\n"


def test_owner_resolution_non_multiplexed_launch_home(tmp_path, monkeypatch):
    from gateway.slash_commands_jb import _jb_state_home, _resolve_owner_id

    launch = tmp_path / "launch"; launch.mkdir()
    (launch / ".env").write_text("OWNER_TELEGRAM_ID=424242\n")
    monkeypatch.setattr("hermes_cli.config_providers.global_provider_home",
                        lambda: launch)
    cmds = _Cmds(None, launch)  # authorization home None = non-multiplexed
    source = SimpleNamespace(user_id="111")
    assert _resolve_owner_id(cmds, source) == "424242"
    assert _jb_state_home(cmds, source) == launch
    # no owner configured anywhere: DM falls back to the runner, no abort
    (launch / ".env").write_text("")
    assert _resolve_owner_id(cmds, source) == "111"
