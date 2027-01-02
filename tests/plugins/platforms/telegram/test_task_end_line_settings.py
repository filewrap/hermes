"""Task-end line (beta): settings read/write round-trip.

The beta toggle persists ``platforms.telegram.task_end_line`` in the
profile's config.yaml (default off) via the atomic config writer, exactly
like the footer-badges toggle. A missing or unreadable config reads as
off — the line never fires on a config it cannot read.
"""

from __future__ import annotations

from pathlib import Path

from plugins.platforms.telegram.personal_settings_ui import TelegramPersonalSettingsUI


def _home_with_config(tmp_path, content: str) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(content, encoding="utf-8")
    return home


def test_task_end_line_setting_round_trip(tmp_path):
    home = _home_with_config(tmp_path, "platforms:\n  telegram: {}\n")
    assert TelegramPersonalSettingsUI._task_end_line_enabled(str(home)) is False
    TelegramPersonalSettingsUI._set_task_end_line(str(home), True)
    assert TelegramPersonalSettingsUI._task_end_line_enabled(str(home)) is True
    TelegramPersonalSettingsUI._set_task_end_line(str(home), False)
    assert TelegramPersonalSettingsUI._task_end_line_enabled(str(home)) is False


def test_task_end_line_setting_missing_config_reads_off(tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    assert TelegramPersonalSettingsUI._task_end_line_enabled(str(home)) is False
    assert TelegramPersonalSettingsUI._task_end_line_enabled(str(tmp_path / "no-such-home")) is False


def test_task_end_line_transport_round_trip(tmp_path):
    home = _home_with_config(tmp_path, "platforms:\n  telegram: {}\n")
    assert TelegramPersonalSettingsUI._task_end_line_transport(str(home)) == "llm"
    TelegramPersonalSettingsUI._set_task_end_line_transport(str(home), "offline")
    assert TelegramPersonalSettingsUI._task_end_line_transport(str(home)) == "offline"
    TelegramPersonalSettingsUI._set_task_end_line_transport(str(home), "llm")
    assert TelegramPersonalSettingsUI._task_end_line_transport(str(home)) == "llm"
    # Transport write must not clobber the on/off switch.
    TelegramPersonalSettingsUI._set_task_end_line(str(home), True)
    TelegramPersonalSettingsUI._set_task_end_line_transport(str(home), "offline")
    assert TelegramPersonalSettingsUI._task_end_line_enabled(str(home)) is True
