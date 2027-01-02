"""Private, per-Telegram-user personal settings UI for the MTProto adapter."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
import zipfile
from argparse import Namespace
from pathlib import Path
from typing import Any, Optional

from gateway.telegram_personal_settings import (
    _validated_changes,
    load_personal_settings,
    personal_settings_path,
    public_personal_settings,
    save_personal_mcp_settings,
    save_personal_settings,
    validate_personal_mcp_config,
)
from plugins.platforms.telegram import card_lifecycle
from plugins.platforms.telegram.compression_engine_settings import CompressionEngineSettingsMixin
from plugins.platforms.telegram.debate_settings import DebateSettingsMixin
from plugins.platforms.telegram.digest_settings import DigestSettingsMixin
from plugins.platforms.telegram.dream_settings import DreamSettingsMixin
from plugins.platforms.telegram.model_picker_filters import model_picker_filters_enabled
from plugins.platforms.telegram.task_end_line_settings import TaskEndLineSettingsMixin
from plugins.platforms.telegram.mtproto_rich import edit_request, inline_markup, send_request

logger = logging.getLogger(__name__)

# 45-minute soft expiry (card_lifecycle): expiry refreshes status, never refuses.
_STATE_TTL_SECONDS = card_lifecycle.CARD_TTL_SECONDS
# Largest instructions file accepted as a document upload (100 KB): the
# contents are injected into the system prompt on every private turn, so a
# huge file would blow up the prompt. Typed text stays uncapped.
INSTRUCTIONS_FILE_MAX_BYTES = 100 * 1024


def _instruction_summary(value: Any) -> str:
    """One-line settings-row display for saved instructions: a short preview
    plus the total character count, never the full text."""
    text = str(value or "").strip()
    if not text:
        return "Not set"
    first = text.splitlines()[0].strip() if text.splitlines() else ""
    preview = first[:80]
    if len(first) > 80:
        preview += "…"
    return f"{preview} ({len(text):,} characters)"


_MCP_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
_ENV_REF_RE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")
_CONTROL_VIEWS = {"home", "attachments", "overview", "learning", "learnings", "your-data", "export", "mcp", "compression-engine", "digest", "dream", "debate", "task-end-line"}
# Saved control frames from before the combined screens keep restoring:
# the old learning/overview frames land on Learnings, the old export
# frame on Your data, and the restored state carries the canonical name.
_CONTROL_ALIASES = {"overview": "learnings", "learning": "learnings",
                    "export": "your-data"}
_BADGE_ORDER = {None: 0, "new": 1, "beta": 2}


def _order_home_rows(entries: list[tuple[str | None, tuple]]) -> list[tuple]:
    """Order home rows none -> new -> beta from badge-kind data.

    Each entry is ``(badge_kind, row)`` where the kind is the row's own
    badge, or the parent row's kind for a badge-less sub-row (New style,
    Autonomous badges) so the sub-row stays directly below its parent.
    The rendered badge HTML is never inspected, so badge words inside a
    label/value cannot move a row, and the order is identical when the
    card is sent without buttons (no badge HTML at all). The sort is
    stable: relative order inside each group is preserved.
    """
    return [row for _kind, row in sorted(
        entries, key=lambda entry: _BADGE_ORDER[entry[0]])]

class TelegramPersonalSettingsUI(CompressionEngineSettingsMixin, DigestSettingsMixin,
                                 DreamSettingsMixin, DebateSettingsMixin,
                                 TaskEndLineSettingsMixin):
    """Keep Telegram personal settings private to one user in one active profile."""

    # Subclasses whose cards are usable outside a DM (skills) clear this so
    # callback state binds the tapper without demanding a private chat.
    # Settings keeps the DM-only rule.
    _callback_requires_private = True

    def __init__(self, adapter: Any):
        self.adapter = adapter
        self._counter = 0
        self._states: dict[int, dict[str, Any]] = {}
        self._owner_state: dict[tuple[str, str, str, str], int] = {}
        self._pending: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    def _home(self, source: Any) -> Path:
        runner = getattr(self.adapter, "gateway_runner", None)
        resolver = getattr(runner, "_resolve_profile_home_for_source", None)
        home = resolver(source) if callable(resolver) else None
        if home is None:
            from hermes_constants import get_hermes_home
            home = get_hermes_home()
        return Path(home).expanduser().resolve()

    @staticmethod
    def _owner_key(home: Path, source: Any) -> tuple[str, str, str, str]:
        return (str(home), str(source.user_id or ""), str(source.chat_id or ""),
                str(getattr(source, "thread_id", "") or ""))

    @staticmethod
    def _pending_key(home: Path, source: Any) -> tuple[str, str, str, str]:
        return (str(home), str(source.user_id or ""), str(source.chat_id or ""),
                str(getattr(source, "thread_id", "") or ""))

    def cancel_for_source(self, source: Any) -> None:
        """Invalidate a private flow when navigation switches to a different editor."""
        home = self._home(source)
        key = self._owner_key(home, source)
        state_id = self._owner_state.get(key)
        if state_id is not None:
            self._drop_state(state_id)
        self._pending.pop(self._pending_key(home, source), None)

    def _new_state(self, source: Any, home: Path, message_id: Any = None) -> dict[str, Any]:
        self._counter += 1
        state = {
            "id": self._counter,
            "home": str(home),
            "profile": str(getattr(source, "profile", "") or ""),
            "chat_id": str(source.chat_id),
            "thread_id": str(source.thread_id) if source.thread_id else None,
            "user_id": str(source.user_id),
            "message_id": str(message_id) if message_id is not None else None,
            "created_at": time.monotonic(),
            "pending_mode": None,
            "control_action": "home",
            "control_page": 0,
            # Captured at open: whether this actor may make profile-wide
            # changes (the auto-fallback toggle hides/refuses otherwise).
            "is_owner": self._is_owner_actor(source, home),
        }
        self._states[state["id"]] = state
        self._owner_state[self._owner_key(home, source)] = state["id"]
        return state

    def _prune(self) -> None:
        # Soft-expired cards stay so the next tap can status-check and
        # adjust them; only the hard TTL reclaims memory.
        now = time.monotonic()
        for state_id, state in list(self._states.items()):
            if not card_lifecycle.card_hard_expired(state["created_at"], now=now):
                continue
            self._drop_state(state_id)

    def _drop_state(self, state_id: int) -> None:
        state = self._states.pop(state_id, None)
        if not state:
            return
        self._pending.pop((state["home"], state["user_id"], state["chat_id"], str(state.get("thread_id") or "")), None)
        path = state.get("import_path")
        if path:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                logger.debug("Could not clean expired personal-settings import file", exc_info=True)
        pending_import = state.get("pending_import") or {}
        if pending_import.get("path"):
            try:
                Path(pending_import["path"]).unlink(missing_ok=True)
            except OSError:
                logger.debug("Could not clean expired personal import archive", exc_info=True)
        for key, value in list(self._owner_state.items()):
            if value == state_id:
                self._owner_state.pop(key, None)

    def _rotate_callback_state(self, state: dict[str, Any]) -> None:
        """Invalidate every button on the just-clicked card before awaiting I/O."""
        old_id = int(state["id"])
        self._counter += 1
        new_id = self._counter
        self._states.pop(old_id, None)
        state["id"] = new_id
        self._states[new_id] = state
        owner_key = (state["home"], state["user_id"], state["chat_id"], str(state.get("thread_id") or ""))
        self._owner_state[owner_key] = new_id
        for pending in self._pending.values():
            if pending.get("state_id") == old_id:
                pending["state_id"] = new_id

    @staticmethod
    def _is_private(source: Any) -> bool:
        return str(getattr(source, "chat_type", "")) == "dm"

    def _is_owner_actor(self, source: Any, home: Any) -> bool:
        """True when the actor may make profile-wide changes (auto fallback).

        Mirrors the providers card's owner rule: no owner distinction exists
        unless multiuser is enabled for the profile home (``OWNER_TELEGRAM_ID``
        set); under multiuser the adapter's owner check wins, falling back to
        the configured owner id; an undeterminable owner fails closed.
        """
        try:
            from gateway.mongo_multiuser import enabled

            home_path = Path(home) if home else None
            if home_path is None or not enabled(home_path):
                return True
        except Exception:
            return False
        checker = getattr(self.adapter, "_is_owner_user", None)
        if callable(checker):
            try:
                return bool(checker(getattr(source, "user_id", None), source))
            except Exception:
                return False
        try:
            from gateway.mongo_multiuser import owner_user_id

            owner = owner_user_id(home_path)
            return bool(owner) and str(getattr(source, "user_id", "") or "") == owner
        except Exception:
            return False

    @staticmethod
    def _auto_fallback_enabled(home: str) -> bool:
        """Profile-wide ``fallback.auto_fallback``; True when unset or unreadable.

        Same read as the providers card (raw config.yaml, no merged-config
        dependency); the rescue itself reads the merged config, which carries
        the same default.
        """
        try:
            from hermes_cli.config import read_user_config_raw

            config = read_user_config_raw(Path(home) / "config.yaml")
            fallback = config.get("fallback") if isinstance(config, dict) else None
            if not isinstance(fallback, dict):
                return True
            return bool(fallback.get("auto_fallback", True))
        except Exception:
            return True

    @staticmethod
    def _set_auto_fallback(home: str, enabled: bool) -> None:
        """Persist ``fallback.auto_fallback`` using Hermes' fail-closed atomic config writer."""
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write

        path = Path(home) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        fallback = cfg.get("fallback")
        if not isinstance(fallback, dict):
            fallback = {}
            cfg["fallback"] = fallback
        fallback["auto_fallback"] = bool(enabled)
        atomic_config_write(path, cfg)

    @staticmethod
    def _streaming_response_enabled(home: str) -> bool:
        """Profile-wide ``platforms.telegram.streaming_response``; False when unset or unreadable.

        Same read as the providers card (raw config.yaml, no merged-config
        dependency). The DM rich-draft stream is a Beta, off by default.
        """
        try:
            from hermes_cli.config import read_user_config_raw

            config = read_user_config_raw(Path(home) / "config.yaml")
            platforms = config.get("platforms") if isinstance(config, dict) else None
            telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
            if not isinstance(telegram, dict):
                return False
            return bool(telegram.get("streaming_response", False))
        except Exception:
            return False

    @staticmethod
    def _set_streaming_response(home: str, enabled: bool) -> None:
        """Persist ``platforms.telegram.streaming_response`` using the atomic config writer.

        The reasoning display follows the streaming toggle in the same
        write: streaming on turns ``display.platforms.telegram.
        show_reasoning`` on (the live draft can carry reasoning), streaming
        off turns it off immediately. The coupling fires only here — the
        reasoning toggle itself stays independently settable, so a manual
        ``/reasoning hide`` stands until streaming is toggled again.
        """
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write

        path = Path(home) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        platforms = cfg.get("platforms")
        if not isinstance(platforms, dict):
            platforms = {}
            cfg["platforms"] = platforms
        telegram = platforms.get("telegram")
        if not isinstance(telegram, dict):
            telegram = {}
            platforms["telegram"] = telegram
        telegram["streaming_response"] = bool(enabled)
        display = cfg.get("display")
        if not isinstance(display, dict):
            display = {}
            cfg["display"] = display
        display_platforms = display.get("platforms")
        if not isinstance(display_platforms, dict):
            display_platforms = {}
            display["platforms"] = display_platforms
        display_telegram = display_platforms.get("telegram")
        if not isinstance(display_telegram, dict):
            display_telegram = {}
            display_platforms["telegram"] = display_telegram
        display_telegram["show_reasoning"] = bool(enabled)
        atomic_config_write(path, cfg)

    @staticmethod
    def _telegram_bool(home: str, key: str) -> bool:
        """Profile-wide ``platforms.telegram.<key>``; False when unset/unreadable."""
        try:
            from hermes_cli.config import read_user_config_raw
            config = read_user_config_raw(Path(home) / "config.yaml")
            platforms = config.get("platforms") if isinstance(config, dict) else None
            telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
            return bool(telegram.get(key, False)) if isinstance(telegram, dict) else False
        except Exception:
            logger.debug("Could not read %s setting", key, exc_info=True)
            return False

    @staticmethod
    def _set_telegram_bool(home: str, key: str, enabled: bool) -> None:
        """Persist ``platforms.telegram.<key>`` via the atomic config writer."""
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write
        path = Path(home) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        platforms = cfg.get("platforms") if isinstance(cfg.get("platforms"), dict) else {}
        cfg["platforms"] = platforms
        telegram = platforms.get("telegram") if isinstance(platforms.get("telegram"), dict) else {}
        platforms["telegram"] = telegram
        telegram[key] = bool(enabled)
        atomic_config_write(path, cfg)

    @staticmethod
    def _streaming_status_enabled(home: str) -> bool:
        return TelegramPersonalSettingsUI._telegram_bool(home, "streaming_status")

    @staticmethod
    def _set_streaming_status(home: str, enabled: bool) -> None:
        TelegramPersonalSettingsUI._set_telegram_bool(home, "streaming_status", enabled)

    @staticmethod
    def _threaded_replies_enabled(home: str) -> bool:
        return TelegramPersonalSettingsUI._telegram_bool(home, "threaded_replies")

    @staticmethod
    def _set_threaded_replies(home: str, enabled: bool) -> None:
        TelegramPersonalSettingsUI._set_telegram_bool(home, "threaded_replies", enabled)

    @staticmethod
    def _message_edits_enabled(home: str) -> bool:
        return TelegramPersonalSettingsUI._telegram_bool(home, "message_edits")

    @staticmethod
    def _set_message_edits(home: str, enabled: bool) -> None:
        TelegramPersonalSettingsUI._set_telegram_bool(home, "message_edits", enabled)

    @staticmethod
    def _ack_fast_path_enabled(home: str) -> bool:
        return TelegramPersonalSettingsUI._telegram_bool(home, "ack_fast_path")

    @staticmethod
    def _set_ack_fast_path(home: str, enabled: bool) -> None:
        TelegramPersonalSettingsUI._set_telegram_bool(home, "ack_fast_path", enabled)

    @staticmethod
    def _health_daemon_enabled(home: str) -> bool:
        """Profile-wide ``platforms.telegram.provider_health_daemon`` beta; off by default."""
        return TelegramPersonalSettingsUI._telegram_bool(home, "provider_health_daemon")

    @staticmethod
    def _set_health_daemon(home: str, enabled: bool) -> None:
        TelegramPersonalSettingsUI._set_telegram_bool(
            home, "provider_health_daemon", enabled)
        from plugins.platforms.telegram import provider_health_daemon

        if enabled:
            provider_health_daemon.ensure_daemon(home)
        else:
            provider_health_daemon.stop_daemon(home)

    @staticmethod
    def _set_model_picker_filters(home: str, enabled: bool) -> None:
        """Persist ``platforms.telegram.model_picker_filters`` using the atomic config writer."""
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write

        path = Path(home) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        platforms = cfg.get("platforms")
        if not isinstance(platforms, dict):
            platforms = {}
            cfg["platforms"] = platforms
        telegram = platforms.get("telegram")
        if not isinstance(telegram, dict):
            telegram = {}
            platforms["telegram"] = telegram
        telegram["model_picker_filters"] = bool(enabled)
        atomic_config_write(path, cfg)

    @staticmethod
    def _footer_badges_enabled(home: str) -> bool:
        """Profile-wide ``platforms.telegram.footer_badges``; False when unset or unreadable.

        Same read as the threaded-replies toggle (raw config.yaml, no
        merged-config dependency). Footer badges is a Beta, off by default.
        """
        try:
            from hermes_cli.config import read_user_config_raw

            config = read_user_config_raw(Path(home) / "config.yaml")
            platforms = config.get("platforms") if isinstance(config, dict) else None
            telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
            if not isinstance(telegram, dict):
                return False
            return bool(telegram.get("footer_badges", False))
        except Exception:
            logger.debug("Could not read footer-badges setting", exc_info=True)
            return False

    @staticmethod
    def _set_footer_badges(home: str, enabled: bool) -> None:
        """Persist ``platforms.telegram.footer_badges`` using the atomic config writer."""
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write

        path = Path(home) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        platforms = cfg.get("platforms")
        if not isinstance(platforms, dict):
            platforms = {}
            cfg["platforms"] = platforms
        telegram = platforms.get("telegram")
        if not isinstance(telegram, dict):
            telegram = {}
            platforms["telegram"] = telegram
        telegram["footer_badges"] = bool(enabled)
        atomic_config_write(path, cfg)

    @staticmethod
    def _footer_badges_link_style_enabled(home: str) -> bool:
        """Profile-wide ``platforms.telegram.footer_badges_link_style``; False when unset or unreadable.

        The "New style" toggle under the Footer badges beta: on means the
        footer badges render as link-style buttons. Same raw-config read
        as the badges toggle itself.
        """
        try:
            from hermes_cli.config import read_user_config_raw

            config = read_user_config_raw(Path(home) / "config.yaml")
            platforms = config.get("platforms") if isinstance(config, dict) else None
            telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
            if not isinstance(telegram, dict):
                return False
            return bool(telegram.get("footer_badges_link_style", False))
        except Exception:
            logger.debug("Could not read footer-badges link style setting", exc_info=True)
            return False

    @staticmethod
    def _set_footer_badges_link_style(home: str, enabled: bool) -> None:
        """Persist ``platforms.telegram.footer_badges_link_style`` using the atomic config writer."""
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write

        path = Path(home) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        platforms = cfg.get("platforms")
        if not isinstance(platforms, dict):
            platforms = {}
            cfg["platforms"] = platforms
        telegram = platforms.get("telegram")
        if not isinstance(telegram, dict):
            telegram = {}
            platforms["telegram"] = telegram
        telegram["footer_badges_link_style"] = bool(enabled)
        atomic_config_write(path, cfg)

    @staticmethod
    def _task_end_line_enabled(home: str) -> bool:
        """Profile-wide ``platforms.telegram.task_end_line``; False when unset or unreadable.

        Same read as the footer-badges toggle (raw config.yaml, no
        merged-config dependency). Task-end line is a Beta, off by default.
        """
        try:
            from hermes_cli.config import read_user_config_raw

            config = read_user_config_raw(Path(home) / "config.yaml")
            platforms = config.get("platforms") if isinstance(config, dict) else None
            telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
            if not isinstance(telegram, dict):
                return False
            return bool(telegram.get("task_end_line", False))
        except Exception:
            logger.debug("Could not read task-end-line setting", exc_info=True)
            return False

    @staticmethod
    def _set_task_end_line(home: str, enabled: bool) -> None:
        """Persist ``platforms.telegram.task_end_line`` using the atomic config writer."""
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write

        path = Path(home) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        platforms = cfg.get("platforms")
        if not isinstance(platforms, dict):
            platforms = {}
            cfg["platforms"] = platforms
        telegram = platforms.get("telegram")
        if not isinstance(telegram, dict):
            telegram = {}
            platforms["telegram"] = telegram
        telegram["task_end_line"] = bool(enabled)
        atomic_config_write(path, cfg)

    @staticmethod
    def _task_end_line_transport(home: str) -> str:
        """``platforms.telegram.task_end_line_transport``: ``llm`` or ``offline``.

        ``llm`` is the historical default (one extra auxiliary call per
        qualifying turn); ``offline`` mines the clause with the Drain3
        offline summarizer and makes no model call. Unset/unreadable
        reads as ``llm``, matching ``gateway.task_end_line``.
        """
        try:
            from hermes_cli.config import read_user_config_raw

            config = read_user_config_raw(Path(home) / "config.yaml")
            platforms = config.get("platforms") if isinstance(config, dict) else None
            telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
            value = telegram.get("task_end_line_transport") if isinstance(telegram, dict) else None
            return value if value in ("llm", "offline") else "llm"
        except Exception:
            logger.debug("Could not read task-end-line transport", exc_info=True)
            return "llm"

    @staticmethod
    def _set_task_end_line_transport(home: str, transport: str) -> None:
        """Persist the transport; never touches the on/off switch."""
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write

        if transport not in ("llm", "offline"):
            raise ValueError(f"unknown task-end-line transport: {transport!r}")
        path = Path(home) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        platforms = cfg.get("platforms")
        if not isinstance(platforms, dict):
            platforms = {}
            cfg["platforms"] = platforms
        telegram = platforms.get("telegram")
        if not isinstance(telegram, dict):
            telegram = {}
            platforms["telegram"] = telegram
        telegram["task_end_line_transport"] = transport
        atomic_config_write(path, cfg)

    @staticmethod
    def _voice_note_task_enabled(home: str) -> bool:
        """Profile-wide ``platforms.telegram.voice_note_task``; False when unset.

        Same read as the task-end-line toggle (raw config.yaml). Voice Note
        to Task is a Beta, off by default.
        """
        try:
            from hermes_cli.config import read_user_config_raw

            config = read_user_config_raw(Path(home) / "config.yaml")
            platforms = config.get("platforms") if isinstance(config, dict) else None
            telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
            if not isinstance(telegram, dict):
                return False
            return bool(telegram.get("voice_note_task", False))
        except Exception:
            logger.debug("Could not read voice-note-task setting", exc_info=True)
            return False

    @staticmethod
    def _set_voice_note_task(home: str, enabled: bool) -> None:
        """Persist ``platforms.telegram.voice_note_task`` via the atomic writer."""
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write

        path = Path(home) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        platforms = cfg.get("platforms")
        if not isinstance(platforms, dict):
            platforms = {}
            cfg["platforms"] = platforms
        telegram = platforms.get("telegram")
        if not isinstance(telegram, dict):
            telegram = {}
            platforms["telegram"] = telegram
        telegram["voice_note_task"] = bool(enabled)
        atomic_config_write(path, cfg)

    @staticmethod
    def _autonomous_mode_enabled(home: str) -> bool:
        """Profile-wide ``platforms.telegram.autonomous_mode``; False when unset or unreadable.

        Same read as the providers card (raw config.yaml, no merged-config
        dependency). The master switch: autonomous was set up / last enabled.
        It does NOT mean the mode is currently running — the live flag lives
        in the autonomous run store (gateway/autonomous_state.py) and
        survives restarts: the mode never disables itself.
        """
        try:
            from hermes_cli.config import read_user_config_raw

            config = read_user_config_raw(Path(home) / "config.yaml")
            platforms = config.get("platforms") if isinstance(config, dict) else None
            telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
            if not isinstance(telegram, dict):
                return False
            return bool(telegram.get("autonomous_mode", False))
        except Exception:  # health: allow BLE001 -- an unreadable or malformed config reads as off, never breaks settings
            return False

    @staticmethod
    def _set_autonomous_mode(home: str, enabled: bool) -> None:
        """Persist ``platforms.telegram.autonomous_mode`` using the atomic config writer."""
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write

        path = Path(home) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        platforms = cfg.get("platforms")
        if not isinstance(platforms, dict):
            platforms = {}
            cfg["platforms"] = platforms
        telegram = platforms.get("telegram")
        if not isinstance(telegram, dict):
            telegram = {}
            platforms["telegram"] = telegram
        telegram["autonomous_mode"] = bool(enabled)
        atomic_config_write(path, cfg)

    @staticmethod
    def _autonomous_badges_enabled(home: str) -> bool:
        """Profile-wide ``platforms.telegram.autonomous_badges``; True when unset or unreadable.

        Same read as the other Telegram UI settings (raw config.yaml). The
        green ``autonomous`` tag rides every message while the mode is active
        unless the owner turns badges off.
        """
        try:
            from hermes_cli.config import read_user_config_raw

            config = read_user_config_raw(Path(home) / "config.yaml")
            platforms = config.get("platforms") if isinstance(config, dict) else None
            telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
            if not isinstance(telegram, dict):
                return True
            return bool(telegram.get("autonomous_badges", True))
        except Exception:  # health: allow BLE001 -- an unreadable or malformed config reads as on, never breaks settings
            return True

    @staticmethod
    def _set_autonomous_badges(home: str, enabled: bool) -> None:
        """Persist ``platforms.telegram.autonomous_badges`` using the atomic config writer."""
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write

        path = Path(home) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        platforms = cfg.get("platforms")
        if not isinstance(platforms, dict):
            platforms = {}
            cfg["platforms"] = platforms
        telegram = platforms.get("telegram")
        if not isinstance(telegram, dict):
            telegram = {}
            platforms["telegram"] = telegram
        telegram["autonomous_badges"] = bool(enabled)
        atomic_config_write(path, cfg)

    async def _toggle_profile_setting(self, state: dict[str, Any], action: str) -> None:
        """Owner-only profile-wide bool toggle (auto-fallback, streaming response,
        threaded replies, message edits, acknowledgement fast path, model picker filters,
        footer badges, footer badges link style, task-end line, react on unknown commands,
        autonomous mode/badges):
        flip, persist, re-render."""
        home = state["home"]
        toggles = {
            "auto-fallback-toggle": ("Auto fallback", "auto fallback",
                                     self._auto_fallback_enabled, self._set_auto_fallback, None),
            "streaming-response-toggle": ("Streaming response", "streaming response",
                                          self._streaming_response_enabled, self._set_streaming_response,
                                          ("streaming_response", "_streaming_response_runtime")),
            "streaming-status-toggle": ("Streaming status", "streaming status",
                                        self._streaming_status_enabled, self._set_streaming_status,
                                        ("streaming_status", "_streaming_status_runtime")),
            "threaded-replies-toggle": ("Threaded replies", "threaded replies",
                                        self._threaded_replies_enabled, self._set_threaded_replies,
                                        ("threaded_replies", "_threaded_replies_runtime")),
            "message-edits-toggle": ("Message edits", "message edits",
                                     self._message_edits_enabled, self._set_message_edits,
                                     ("message_edits", "_message_edits_runtime")),
            "ack-fast-path-toggle": ("Acknowledgement fast path", "acknowledgement fast path",
                                     self._ack_fast_path_enabled, self._set_ack_fast_path,
                                     ("ack_fast_path", "_ack_fast_path_runtime")),
            # Model picker filters has no live adapter runtime to update:
            # the picker reads the config fresh on every render, so the
            # file write above is the source of truth and already landed.
            "model-picker-filters-toggle": ("Model picker filters", "model picker filters",
                                            model_picker_filters_enabled, self._set_model_picker_filters,
                                            None),
            # Footer badges has no live adapter runtime to update: the
            # gateway re-reads the config on every turn, so the file write
            # above takes effect on the next turn without a restart.
            "footer-badges-toggle": ("Footer badges", "footer badges",
                                     self._footer_badges_enabled, self._set_footer_badges, None),
            # New style is the same shape: the gateway re-reads the config
            # on every turn, so the flip takes effect on the next turn.
            "footer-badges-link-style-toggle": ("New style", "new style",
                                                self._footer_badges_link_style_enabled,
                                                self._set_footer_badges_link_style, None),
            # Task-end line has no live adapter runtime to update: the
            # gateway re-reads the config on every turn, so the flip takes
            # effect on the next turn.
            "task-end-line-toggle": ("Task-end line", "task-end line",
                                     self._task_end_line_enabled, self._set_task_end_line, None),
            # Voice Note to Task: the gateway re-reads config on every
            # inbound message, so the flip takes effect on the next note.
            "voice-note-task-toggle": ("Voice note to task", "voice note to task",
                                       self._voice_note_task_enabled,
                                       self._set_voice_note_task, None),
            # Autonomous has no live adapter runtime to update: the config
            # key is the persisted master switch, and the live flag lives in
            # the autonomous run store (gateway/autonomous_state.py), which
            # boot always starts off.
            "autonomous-mode-toggle": ("Autonomous mode", "autonomous mode",
                                       self._autonomous_mode_enabled, self._set_autonomous_mode, None),
            "autonomous-badges-toggle": ("Autonomous badges", "autonomous badges",
                                         self._autonomous_badges_enabled, self._set_autonomous_badges, None),
            # Provider health daemon beta: setter starts/stops the loop;
            # no adapter runtime to update.
            "provider-health-daemon-toggle": ("Provider health daemon", "provider health daemon",
                                              self._health_daemon_enabled, self._set_health_daemon, None),
        }
        label, denial, reader, setter, live_runtime = toggles[action]
        if not state.get("is_owner"):
            await self._render_home(state, note=f"Only the profile owner can change {denial}.")
            return
        enabled = not reader(home)
        setter(home, enabled)
        if live_runtime is not None:
            # Live-update the connected adapter too, so the toggle takes
            # effect without a restart; the file write above is the source
            # of truth and already landed.
            key, attr = live_runtime
            extra = getattr(getattr(self.adapter, "config", None), "extra", None)
            if isinstance(extra, dict):
                extra[key] = bool(enabled)
            setattr(self.adapter, attr, bool(enabled))
        note = f"{label} {'enabled' if enabled else 'disabled'} for this profile."
        if action == "streaming-response-toggle":
            # The streaming setter couples the reasoning display in the
            # same write; say so, so the owner sees the follow-through.
            note += (
                " Reasoning display turned on with it."
                if enabled else " Reasoning display turned off with it."
            )
        await self._render_home(state, note=note)

    async def _answer(self, event: Any, text: str = "", *, alert: bool = False) -> None:
        try:
            if text:
                await event.answer(text, alert=alert)
            else:
                await event.answer()
        except Exception:
            logger.debug("Could not acknowledge Telegram settings callback", exc_info=True)

    async def _edit(self, state: dict[str, Any], text: str, markup: Any, *, rich_format: str = "auto") -> None:
        message_id = state.get("message_id")
        if self.adapter._client is None or not message_id:
            return
        try:
            await self.adapter._mtproto_rich_request(edit_request(
                self.adapter._peer_for(state["chat_id"]), int(message_id), text, reply_markup=markup,
                rich_format=rich_format,
            ))
        except Exception as exc:
            from telethon.errors import MessageNotModifiedError
            if isinstance(exc, MessageNotModifiedError):
                logger.debug("Telegram personal-settings card is already current")
                return
            raise

    async def _render_home(self, state: dict[str, Any], *, note: str = "") -> None:
        state["control_action"] = "home"
        state["control_page"] = 0
        complete = getattr(self.adapter, "_complete_control_frame", None)
        if callable(complete):
            complete({"kind": "personal", "action": "home", "page": 0})
        text, markup = self._home_view(state, note=note)
        await self._edit(state, text, markup)

    def _push_control_frame(self, source: Any, state: dict[str, Any]) -> bool:
        """Remember only a safe destination, never rendered or persisted settings."""
        action = _CONTROL_ALIASES.get(state.get("control_action", "home"),
                                       state.get("control_action", "home"))
        if action not in _CONTROL_VIEWS:
            action = "home"
        page = state.get("control_page", 0)
        if not isinstance(page, int) or isinstance(page, bool) or page < 0:
            page = 0
        push = getattr(self.adapter, "_push_control_frame", None)
        if not callable(push):
            return False
        return bool(push(source, state.get("message_id"), {
            "kind": "personal", "action": action, "page": page,
        }))

    async def restore_control_frame(self, source: Any, message_id: Any, frame: dict[str, Any]) -> bool:
        """Recreate a safe personal-settings destination from current readbacks."""
        if (not isinstance(frame, dict) or frame.get("kind") != "personal"
                or frame.get("action") not in _CONTROL_VIEWS
                or not self._is_private(source) or not source.user_id):
            return False
        action = _CONTROL_ALIASES.get(frame["action"], frame["action"])
        page = frame.get("page", 0)
        if not isinstance(page, int) or isinstance(page, bool) or not 0 <= page <= 10000:
            return False
        state = self._new_state(source, self._home(source), message_id=message_id)
        state["user_name"] = str(getattr(source, "user_name", None) or "Telegram name")
        state["invocation_message_id"] = None
        state["help_origin"] = None
        state["no_buttons"] = False
        state["control_action"] = action
        state["control_page"] = page
        if action == "home":
            await self._render_home(state)
        elif action == "attachments":
            await self._show_attachment_settings(state)
        elif action == "learnings":
            from plugins.platforms.telegram.rich_ui import learnings_view
            text, markup = learnings_view(load_personal_settings(state["home"], state["user_id"]), state["id"])
            await self._edit(state, text, markup)
        elif action == "your-data":
            from plugins.platforms.telegram.rich_ui import your_data_view
            text, markup = your_data_view(state["id"])
            await self._edit(state, text, markup)
        elif action == "mcp":
            await self._show_mcp(state, page=page)
        elif action == "compression-engine":
            if state.get("is_owner"):
                await self._show_compression_engine(state)
            else:
                await self._render_home(state, note="Only the profile owner can change compression engine.")
        elif action == "digest":
            if state.get("is_owner"):
                await self._show_digest(state)
            else:
                await self._render_home(state, note="Only the profile owner can change the digest.")
        elif action == "dream":
            if state.get("is_owner"):
                await self._show_dream(state)
            else:
                await self._render_home(state, note="Only the profile owner can change Dream Mode.")
        elif action == "debate":
            if state.get("is_owner"):
                await self._show_debate(state)
            else:
                await self._render_home(state, note="Only the profile owner can change the debate models.")
        elif action == "task-end-line":
            if state.get("is_owner"):
                await self._show_task_end_line(state)
            else:
                await self._render_home(state, note="Only the profile owner can change the task-end line.")
        return True

    def _home_view(self, state: dict[str, Any], *, note: str = "",
                   no_buttons: bool | None = None) -> tuple[str, Any]:
        """Render the home card; ``no_buttons`` drops every pill and the keyboard.

        With no buttons the settings stay readable as plain rich text and a
        note row says so — Learning, Export/Import and Close existed only as
        buttons, so they degrade to that note rather than to new commands.
        An explicit ``no_buttons`` wins; otherwise the state's flag decides,
        so re-renders stay consistent. The flag is only ever set by the
        button-free retry after an actual buttoned-send failure in
        ``open`` — never preemptively from account flags, for which there
        is no evidence Telegram refuses button-bearing cards.
        """
        if no_buttons is None:
            no_buttons = bool(state.get("no_buttons"))
        state["control_action"] = "home"
        state["control_page"] = 0
        from plugins.platforms.telegram.rich_ui import (
            _settings_badge,
            personal_settings_view,
            settings_page_html,
        )
        from plugins.platforms.telegram.mtproto_rich import rich_button
        settings = load_personal_settings(state["home"], state["user_id"])
        _original_text, markup = personal_settings_view(
            settings, state.get("user_name", "Telegram name"), state["id"],
            include_buttons=not no_buttons,
        )
        from gateway.telegram_skills import list_personal_skills
        own_skills = list_personal_skills(state["home"], state["user_id"])
        from gateway.telegram_personal_settings import effective_auto_load_skill_names
        selected_skills = effective_auto_load_skill_names(state["home"], state["user_id"], settings=settings)
        selected_mcp = list(settings.get("selected_mcp_servers") or [])
        mcp_mode = settings.get("mcp_mode", "inherit")
        instruction_value = lambda key: _instruction_summary(settings.get(key))

        def pill(label: str, name: str, style: str | None = None) -> str:
            if no_buttons:
                return ""
            return rich_button(label, kind="callback", value=f"ps:{state['id']}:{name}", style=style)

        def instruction_actions(name: str, key: str) -> str:
            pills = [pill("Edit", f"edit-{name}")]
            if settings.get(key):
                pills.append(pill("Remove", f"remove-{name}", "danger"))
            return " ".join(pills)

        def toggle(name: str, enabled: bool) -> str:
            return pill("Turn off" if enabled else "Turn on", f"{name}-toggle",
                        "danger" if enabled else "success")

        user_name = state.get("user_name", "Telegram name") or "Telegram name"
        user_id = str(state.get("user_id") or "")
        name_action = ("" if no_buttons else
                       (rich_button(user_name, kind="profile", value=user_id)
                        if user_id.isdecimal() else ""))
        # The badge sits right after the setting name in the Setting cell,
        # never in the Actions column; the Auto fallback toggle pill stays
        # in Actions, it is the toggle action, not the badge.
        def badge(kind: str) -> str:
            if no_buttons:
                return ""
            return _settings_badge(kind, f"badge:{kind}")

        def entry(label, value, actions="", badge_kind=None, *, group_kind=None):
            """One home row plus its ordering kind as data (see
            _order_home_rows): the badge kind, or the parent's kind for
            a badge-less sub-row. Rendering never feeds back into order."""
            badge_html = badge(badge_kind) if badge_kind else ""
            row = ((label, value, actions, badge_html) if badge_html
                   else (label, value, actions))
            return (group_kind if group_kind is not None else badge_kind, row)

        # Triggers are per-group chat settings, so the DM row states that
        # honestly instead of showing a group trigger word; there is no group
        # for the Triggers card to open here. Auto fallback is profile-wide
        # config; the toggle pill renders only for the owner. Streaming
        # response is the same shape: a profile-wide Beta, DM-only, off by
        # default, owner-toggleable.
        auto_fallback = self._auto_fallback_enabled(state["home"])
        fallback_actions = toggle("auto-fallback", auto_fallback) if state.get("is_owner") else ""
        # Compression engine is profile-wide config, same shape as Auto
        # fallback: the current engine shows for everyone, the Open pill
        # into the picker renders only for the owner.
        compression_engine = self._compression_engine(state["home"])
        compression_engine_actions = (pill("Open", "compression-engine", "primary")
                                      if state.get("is_owner") else "")
        streaming_response = self._streaming_response_enabled(state["home"])
        streaming_actions = toggle("streaming-response", streaming_response) if state.get("is_owner") else ""
        streaming_status = self._streaming_status_enabled(state["home"])
        streaming_status_actions = toggle("streaming-status", streaming_status) if state.get("is_owner") else ""
        threaded_replies = self._threaded_replies_enabled(state["home"])
        threaded_actions = toggle("threaded-replies", threaded_replies) if state.get("is_owner") else ""
        message_edits = self._message_edits_enabled(state["home"])
        message_edits_actions = toggle("message-edits", message_edits) if state.get("is_owner") else ""
        ack_fast_path = self._ack_fast_path_enabled(state["home"])
        ack_fast_path_actions = toggle("ack-fast-path", ack_fast_path) if state.get("is_owner") else ""
        model_picker_filters = model_picker_filters_enabled(state["home"])
        model_picker_filters_actions = toggle("model-picker-filters", model_picker_filters) if state.get("is_owner") else ""
        footer_badges = self._footer_badges_enabled(state["home"])
        footer_badges_actions = toggle("footer-badges", footer_badges) if state.get("is_owner") else ""
        # New style only shows while the Footer badges beta is on: the style
        # means nothing when no badges render. Owner-only toggle, like its parent.
        link_style = self._footer_badges_link_style_enabled(state["home"]) if footer_badges else False
        link_style_actions = toggle("footer-badges-link-style", link_style) if state.get("is_owner") else ""
        task_end_line = self._task_end_line_enabled(state["home"])
        task_end_transport = self._task_end_line_transport(state["home"])
        task_end_value = ("On · LLM call" if task_end_transport == "llm"
                          else "On · Offline (Drain3)") if task_end_line else "Off"
        task_end_line_actions = (pill("Open", "task-end-line", "primary")
                                 if state.get("is_owner") else "")
        voice_note_task = self._voice_note_task_enabled(state["home"])
        voice_note_task_actions = toggle("voice-note-task", voice_note_task) if state.get("is_owner") else ""
        health_daemon = self._health_daemon_enabled(state["home"])
        health_daemon_actions = toggle("provider-health-daemon", health_daemon) if state.get("is_owner") else ""
        # Digest is profile-wide config; the Beta row opens its settings
        # screen (owner-only). A configured time means enabled.
        digest_configured = self._digest_time(state["home"]) if state.get("is_owner") else None
        from plugins.platforms.telegram.time_picker import format_clock_time
        digest_value = (f"Daily at {format_clock_time(digest_configured)}" if digest_configured
                        else "Off" if state.get("is_owner") else "Owner only")
        digest_actions = pill("Open", "digest", "primary") if state.get("is_owner") else ""
        # Dream Mode is profile-wide config like Digest; the Beta row opens
        # its settings screen (owner-only). Default off.
        dream_enabled, dream_time = (self._dream_settings(state["home"])
                                     if state.get("is_owner") else (False, ""))
        dream_value = (f"Nightly at {format_clock_time(dream_time)}" if dream_enabled
                       else "Off" if state.get("is_owner") else "Owner only")
        dream_actions = pill("Open", "dream", "primary") if state.get("is_owner") else ""
        # Debate is profile-wide config; the Beta row opens its settings
        # screen (owner-only). Ready means both fighting models are set.
        debate_ready = self._debate_settings(state["home"]).ready if state.get("is_owner") else False
        debate_value = ("Ready" if debate_ready
                        else "Models not set" if state.get("is_owner") else "Owner only")
        debate_actions = pill("Open", "debate", "primary") if state.get("is_owner") else ""
        # Autonomous mode is invisible to non-owners: unlike the rows above
        # (state visible, toggle owner-only), these rows — and the explainer
        # below — render only for the owner, at every emission point.
        autonomous_mode = self._autonomous_mode_enabled(state["home"]) if state.get("is_owner") else False
        autonomous_actions = toggle("autonomous-mode", autonomous_mode) if state.get("is_owner") else ""
        autonomous_badges = self._autonomous_badges_enabled(state["home"]) if state.get("is_owner") else True
        autonomous_badges_actions = toggle("autonomous-badges", autonomous_badges) if state.get("is_owner") else ""
        entries = [
            entry("Name", user_name, name_action),
            entry("Private skill library", f"{len(own_skills)} skills",
             pill("View", "skills", "primary")),
            entry("Auto-load skills", f"{len(selected_skills)}",
             pill("Manage", "skills", "primary")),
            entry("MCP servers", "Profile defaults" if mcp_mode == "inherit" else
             f"Personal selection · {len(selected_mcp)}: {', '.join(map(str, selected_mcp)) or 'None'}",
             pill("Manage", "mcp")),
            entry("Default provider", settings.get("default_provider") or "Profile default", ""),
            entry("Search instructions", instruction_value("search_instructions"),
             instruction_actions("search", "search_instructions")),
            entry("Memory", "On" if settings.get("memory_enabled", True) else "Off",
             toggle("memory", bool(settings.get("memory_enabled", True)))),
            entry("Self-learning", "On" if settings.get("self_learning_enabled", True) else "Off",
             toggle("learning", bool(settings.get("self_learning_enabled", True)))),
            entry("Message reactions", "On" if settings.get("reactions_enabled", True) else "Off",
             toggle("reactions", bool(settings.get("reactions_enabled", True)))),
            entry("Turn activity trail", "On" if settings.get("activity_trail_enabled", False) else "Off",
             toggle("activity-trail", bool(settings.get("activity_trail_enabled", False)))),
            entry("File downloads", "Automatic" if settings.get("attachment_download_mode", "auto") == "auto" else "Manual",
             pill("Open", "attachments")),
            entry("Triggers", "Per group — use /trigger", "", badge_kind="new"),
            entry("Auto fallback", "On" if auto_fallback else "Off", fallback_actions, badge_kind="new"),
            entry("Compression engine", compression_engine, compression_engine_actions, badge_kind="new"),
            entry("Streaming response", "On" if streaming_response else "Off", streaming_actions, badge_kind="beta"),
            entry("Streaming status", "On" if streaming_status else "Off", streaming_status_actions, badge_kind="beta"),
            entry("Threaded replies", "On" if threaded_replies else "Off", threaded_actions, badge_kind="beta"),
            entry("Message edits", "On" if message_edits else "Off", message_edits_actions, badge_kind="beta"),
            entry("Acknowledgement fast path", "On" if ack_fast_path else "Off", ack_fast_path_actions, badge_kind="beta"),
            entry("Model picker filters", "On" if model_picker_filters else "Off", model_picker_filters_actions, badge_kind="beta"),
            entry("Footer badges", "On" if footer_badges else "Off", footer_badges_actions, badge_kind="beta"),
            *([entry("New style", "On" if link_style else "Off", link_style_actions, group_kind="beta")] if footer_badges else []),
            entry("Task-end line", task_end_value, task_end_line_actions, badge_kind="beta"),
            entry("Voice note to task", "On" if voice_note_task else "Off", voice_note_task_actions, badge_kind="beta"),
            entry("Provider health daemon", "On" if health_daemon else "Off", health_daemon_actions, badge_kind="beta"),
            entry("Digest", digest_value, digest_actions, badge_kind="beta"),
            entry("Dream Mode", dream_value, dream_actions, badge_kind="beta"),
            entry("Debate", debate_value, debate_actions, badge_kind="beta"),
        ]
        if state.get("is_owner"):
            entries.append(entry("Autonomous mode", "On" if autonomous_mode else "Off",
                         autonomous_actions, badge_kind="new"))
            entries.append(entry("Autonomous badges", "On" if autonomous_badges else "Off",
                         autonomous_badges_actions, group_kind="new"))
        # Live Voice is owner-only global config; the access pill edits
        # this same message into the Live settings card (skills pattern),
        # and its Back to settings returns here.
        entries.append(entry("Live Voice",
                     "Voice chat settings" if state.get("is_owner")
                     else "Owner only",
                     pill("Open", "live", "primary") if state.get("is_owner") else "",
                     badge_kind="new"))
        rows = _order_home_rows(entries)
        if note:
            rows.append(("Status", note, ""))
        if no_buttons:
            rows.append(("Note", "This card was sent without buttons, so the settings above are read-only.", ""))
        text = settings_page_html(
            "Personal settings",
            "These preferences apply only to your Telegram account in this profile.",
            rows,
        )
        if no_buttons:
            return text, None
        if state.get("help_origin") is not None:
            markup.rows.extend(inline_markup([
                [("Back to help", f"ps:{state['id']}:back-help", "primary")],
            ]).rows)
        self._move_close_last(markup)
        return text, markup

    @staticmethod
    def _move_close_last(markup: Any) -> Any:
        """Keep the existing Close callback and style, but put its row last."""
        if markup is None:
            return markup
        close_entry = None
        row_type = type(markup.rows[0]) if markup.rows else None
        for row in list(markup.rows):
            for wrapped in list(row.buttons):
                button = getattr(wrapped, "button", wrapped)
                if getattr(button, "text", None) == "Close":
                    close_entry = wrapped
                    row.buttons.remove(wrapped)
                    if not row.buttons:
                        markup.rows.remove(row)
                    break
            if close_entry is not None:
                break
        if close_entry is not None:
            if row_type is not None:
                markup.rows.append(row_type(buttons=[close_entry]))
        return markup

    async def _show_attachment_settings(self, state: dict[str, Any], note: str = "") -> None:
        state["control_action"] = "attachments"
        state["control_page"] = 0

        settings = load_personal_settings(state["home"], state["user_id"])
        mode = str(settings.get("attachment_download_mode", "auto"))
        mode_label = "Automatic" if mode == "auto" else "Manual"
        from plugins.platforms.telegram.mtproto_rich import rich_button
        from plugins.platforms.telegram.rich_ui import settings_page_html

        def mode_pill(label: str, name: str, active: bool) -> str:
            return rich_button(label, kind="callback", value=f"ps:{state['id']}:{name}",
                               style="success" if active else None)

        rows = [
            ("Mode", mode_label,
             f"{mode_pill('Automatic', 'download-mode-auto', mode == 'auto')} "
             f"{mode_pill('Manual', 'download-mode-explicit', mode == 'explicit')}"),
        ]
        if note:
            rows.append(("Status", note, ""))
        text = settings_page_html(
            "File download settings",
            "These file download preferences apply only to your Telegram account in this profile.",
            rows,
        )
        action = lambda value: f"ps:{state['id']}:{value}"
        choice_rows = [[
            ("Automatic" + (" ✓" if mode == "auto" else ""), action("download-mode-auto"), "success" if mode == "auto" else None),
            ("Manual" + (" ✓" if mode == "explicit" else ""), action("download-mode-explicit"), "success" if mode == "explicit" else None),
        ]]
        choice_rows.extend([
            [("‹ Personal settings", action("home"), "primary")],
            [("Close", action("close"), "danger")],
        ])
        await self._edit(state, text, inline_markup(choice_rows))

    async def _send_home_card(self, source: Any, text: str, markup: Any, reply_to: Any) -> str:
        """Send the home card once; returns the sent message id."""
        response = await self.adapter._mtproto_rich_request(send_request(
            self.adapter._peer_for(source.chat_id), text,
            reply_to=int(reply_to) if reply_to is not None else (int(source.thread_id) if source.thread_id else None),
            top_msg_id=int(source.thread_id) if source.thread_id else None,
            reply_markup=markup,
        ))
        return self.adapter._sent_message_id(response)

    async def open(self, source: Any, *, reply_to: Any = None, message_id: Any = None,
                   help_origin: tuple[str, int] | None = None,
                   invocation_message_id: Any = None) -> None:
        self._prune()
        if not self._is_private(source):
            await self.adapter.send(
                source.chat_id,
                "Personal settings are private. Open a direct chat with this bot and send `/settings`.",
                reply_to=reply_to,
                metadata={"thread_id": source.thread_id} if source.thread_id else None,
            )
            return
        if not source.user_id:
            await self.adapter.send(source.chat_id, "Telegram could not identify your account for personal settings.", reply_to=reply_to)
            return
        home = self._home(source)
        if self._health_daemon_enabled(str(home)):
            # Lazy boot integration: an enabled beta restarts its loop on
            # the first settings open after a gateway restart.
            from plugins.platforms.telegram import provider_health_daemon

            provider_health_daemon.ensure_daemon(home)
        key = self._owner_key(home, source)
        state_id = self._owner_state.get(key)
        state = self._states.get(state_id) if state_id is not None else None
        if state is None:
            state = self._new_state(source, home, message_id=message_id)
        elif message_id is not None:
            # The help card becomes the settings card when opened from an inline button.
            state["message_id"] = str(message_id)
        state["created_at"] = time.monotonic()
        state["user_name"] = str(source.user_name or "Telegram name")
        try:
            invocation_id = int(invocation_message_id)
        except (TypeError, ValueError):
            invocation_id = 0
        state["invocation_message_id"] = str(invocation_id) if invocation_id > 0 else None
        # Explicit /settings and non-help entry points must not inherit an old help target.
        state["help_origin"] = help_origin
        state["no_buttons"] = False
        text, markup = self._home_view(state)
        if message_id is not None:
            await self._edit(state, text, markup)
            return
        # A fresh entry (a /settings command or control-center tap) always
        # sends a fresh card where the user is. An earlier card's stored
        # message_id must not turn this into a silent edit of that old card
        # far up the chat: the edit lands out of sight, and an unchanged
        # card raises MessageNotModifiedError, which _edit swallows — so the
        # user sees no response at all. The new card becomes the live one;
        # the old card's buttons stop working via the _state_for_callback
        # message_id check.
        metadata = {"thread_id": source.thread_id} if source.thread_id else {}
        try:
            state["message_id"] = await self._send_home_card(source, text, markup, reply_to)
        except Exception:
            logger.warning("Could not open Telegram personal settings", exc_info=True)
            if markup is not None:
                # The buttoned card may be what the send rejected, whatever
                # the cause: retry once without buttons before giving up.
                # This actual-failure retry is the only button-free path.
                try:
                    state["no_buttons"] = True
                    text, markup = self._home_view(state)
                    state["message_id"] = await self._send_home_card(source, text, markup, reply_to)
                    return
                except Exception:
                    logger.warning("Could not open Telegram personal settings without buttons", exc_info=True)
            await self.adapter.send(source.chat_id, "Could not open personal settings. Please try again.", reply_to=reply_to, metadata=metadata)

    def _state_for_callback(self, state_id: int, source: Any, event: Any) -> tuple[Optional[dict[str, Any]], Any]:
        state, bound, _reason = self._callback_state(state_id, source, event)
        return state, bound

    def _callback_state(self, state_id: int, source: Any, event: Any):
        """(state, bound_source, exact_refusal_reason). Expiry never refuses:
        a soft-expired live card returns its state for status refresh."""
        self._prune()
        state = self._states.get(state_id)
        if not state:
            return None, source, ("This settings card is no longer live; "
                                  "open /settings for a fresh card.")
        if self._callback_requires_private and not self._is_private(source):
            return None, source, "Personal settings are available only in your private chat."
        if state["profile"] != str(getattr(source, "profile", "") or ""):
            return None, source, "This settings card belongs to another profile."
        if state["chat_id"] != str(getattr(source, "chat_id", "") or ""):
            return None, source, "This settings card belongs to another chat."
        if state["user_id"] != str(getattr(source, "user_id", "") or ""):
            return None, source, "This settings card belongs to another account."
        if state.get("message_id") != str(getattr(event, "message_id", "") or ""):
            return None, source, "This settings card is a different message."
        expected_thread = str(state.get("thread_id") or "")
        incoming_thread = str(getattr(source, "thread_id", "") or "")
        if incoming_thread and incoming_thread != expected_thread:
            return None, source, "This settings card belongs to another topic."
        bound_source = source
        if not incoming_thread and expected_thread:
            try:
                from gateway.session_identity import replace_source
                bound_source = replace_source(source, thread_id=expected_thread)
            except (TypeError, ValueError):
                return None, source, "This settings card belongs to another topic."
        try:
            if str(self._home(bound_source)) != state["home"]:
                return None, source, "This settings card belongs to another profile."
        except Exception:
            return None, source, "The active profile for this settings card could not be resolved."
        return state, bound_source, ""

    async def _delete_attached_menu_and_command(self, state: dict[str, Any], source: Any, event: Any) -> None:
        """Delete only this authorized card and its explicitly tracked command message."""
        menu_id = str(state.get("message_id") or "")
        if (not menu_id or menu_id != str(getattr(event, "message_id", "") or "")
                or state.get("chat_id") != str(source.chat_id)
                or state.get("user_id") != str(source.user_id or "")
                or state.get("thread_id") != (str(source.thread_id) if source.thread_id else None)):
            return
        deleted = await card_lifecycle.delete_card_message(
            self.adapter, state["chat_id"], menu_id,
            [state.get("invocation_message_id")])
        if not deleted:
            raise RuntimeError("Telegram message deletion is unavailable")

    async def _handle_close(self, state_id: int, event: Any, source: Any) -> None:
        """Close always deletes, even expired/stateless; exact reasons only.

        DM is instant (a known card of another account/chat/message still
        refuses exactly); group needs profile owner or an allowed user.
        """
        self._prune()
        state = self._states.get(state_id)
        if state is not None:
            if state.get("chat_id") != str(getattr(source, "chat_id", "") or ""):
                await self._answer(event, "This settings card belongs to another chat.")
                return
            if state.get("message_id") != str(getattr(event, "message_id", "") or ""):
                await self._answer(event, "This settings card is a different message.")
                return
        is_owner, is_allowed = card_lifecycle.owner_or_allowed(self.adapter, source)
        reason = card_lifecycle.close_refusal_reason(
            source,
            card_user_id=state.get("user_id") if state and card_lifecycle.is_dm(source) else None,
            is_owner=is_owner, is_allowed=is_allowed)
        if reason:
            await self._answer(event, reason)
            return
        await self._answer(event)
        extra = [state.get("invocation_message_id")] if state else []
        deleted = await card_lifecycle.delete_card_message(
            self.adapter, getattr(source, "chat_id", ""),
            getattr(event, "message_id", ""), extra)
        if deleted:
            if state is not None:
                self._drop_state(state["id"])
        elif state is not None:
            # Retryable: keep the live card, refreshed, Close still on it.
            card_lifecycle.rearm(state)
            await self._render_home(
                state, note="Close could not delete this card; tap Close again.")

    async def handle_callback(self, event: Any, source: Any, data: str) -> bool:
        if not data.startswith("ps:"):
            return False
        parts = data.split(":", 2)
        if len(parts) != 3:
            await self._answer(event, "This settings action is unavailable.")
            return True
        try:
            state_id = int(parts[1])
        except ValueError:
            await self._answer(event, "This settings action is unavailable.")
            return True
        action = parts[2]
        if action == "close":
            if not source.user_id:
                await self._answer(event, "Telegram could not identify your account for this card.")
                return True
            await self._handle_close(state_id, event, source)
            return True
        if not self._is_private(source) or not source.user_id:
            await self._answer(event, "Personal settings are available only in your private chat.")
            return True
        state, source, reason = self._callback_state(state_id, source, event)
        if state is None:
            await self._answer(event, reason)
            return True
        if action.startswith("badge:"):
            # A badge tap is a toast only: answer it first (Telethon answers
            # a callback query exactly once, so a later answer would be a
            # silent no-op) and never rotate the state, or the tap would
            # invalidate every button on the card.
            from plugins.platforms.telegram.rich_ui import _BADGE_TOASTS

            toast = _BADGE_TOASTS.get(action.partition(":")[2])
            if toast is None:
                await self._answer(event, "This settings action is unavailable.")
            else:
                await self._answer(event, toast, alert=False)
            return True
        # The event loop can schedule overlapping callback requests while an edit/export is
        # awaiting Telegram. Rotate synchronously so a second tap cannot repeat that operation.
        self._rotate_callback_state(state)
        await self._answer(event)
        if card_lifecycle.card_expired(state["created_at"]):
            # 45-minute soft expiry: status-check-first, adjust the card to
            # current status, re-arm. The stale tap never executes and
            # expiry is never a refusal.
            self._cancel_pending(state, source)
            card_lifecycle.rearm(state)
            await self._render_home(state, note=card_lifecycle.REFRESHED_NOTICE)
            return True
        card_lifecycle.rearm(state)
        try:
            await self._dispatch_action(state, source, event, action)
        except Exception:
            logger.exception("Telegram personal-settings action failed")
            self._cancel_pending(state, source)
            await self._render_home(state, note="This action failed safely; no other account's settings were changed.")
        return True

    async def _open_live_settings(self, state, source):
        """Edit this card into Live Voice settings (owner-only)."""
        if not state.get("is_owner"):
            await self._render_home(
                state, note="Live Voice settings are owner-only.")
            return
        live_ui = getattr(self.adapter, "_live_settings_ui", None)
        if not callable(live_ui):
            await self._render_home(
                state, note="Live Voice settings are unavailable.")
            return
        self._push_control_frame(source, state)
        self._cancel_pending(state, source)
        self._drop_state(state["id"])
        handoff = {"message_id": state.get("message_id"),
                   "from_personal": True}
        if state.get("invocation_message_id") is not None:
            handoff["invocation_message_id"] = state["invocation_message_id"]
        await live_ui().open(source, **handoff)


    async def _open_skills_settings(self, state, source):
        self._push_control_frame(source, state)
        self._cancel_pending(state, source)
        self._drop_state(state["id"])
        handoff = {"message_id": state.get("message_id")}
        if state.get("invocation_message_id") is not None:
            handoff["invocation_message_id"] = state["invocation_message_id"]
        await self.adapter._skills_ui().open(source, **handoff)

    async def _dispatch_mcp_action(self, state: dict[str, Any], source: Any, event: Any, action: str) -> None:
        """MCP selection/add actions, split out of ``_dispatch_action``."""
        if action == "mcp":
            self._push_control_frame(source, state)
            await self._show_mcp(state)
            return
        if action == "mcp-inherit":
            save_personal_mcp_settings(state["home"], state["user_id"], {"mcp_mode": "inherit", "selected_mcp_servers": []})
            await self._show_mcp(state, "Using profile MCP defaults again.")
            return
        if action.startswith("mcp-toggle:"):
            await self._toggle_mcp(state, action.partition(":")[2])
            return
        if action.startswith("mcp-page:"):
            try:
                page = int(action.partition(":")[2])
            except ValueError:
                page = 0
            await self._show_mcp(state, page=page)
            return
        if action == "mcp-add":
            self._push_control_frame(source, state)
            await self._start_mcp_add(state, source)
            return
        if action == "mcp-add-confirm":
            try:
                await self._save_mcp(state, source)
            except ValueError as exc:
                state.pop("pending_mcp", None)
                await self._show_mcp(state, str(exc) or "That MCP configuration could not be saved.")
            return
        await self._answer(event, "This settings action is unavailable.")

    async def _dispatch_action(self, state: dict[str, Any], source: Any, event: Any, action: str) -> None:
        home, user_id = state["home"], state["user_id"]
        if action == "back-help" and state.get("help_origin") is not None:
            from plugins.platforms.telegram.rich_ui import help_view
            view, page = state["help_origin"]
            text, markup = help_view(view, page, skill_commands=self.adapter._help_skill_commands(source))
            await self._edit(state, text, markup)
            self._drop_state(state["id"])
            return
        if action == "home":
            state["pending_mode"] = None
            self._pending.pop(self._pending_key(Path(home), source), None)
            await self._render_home(state)
            return
        if action == "close":
            await self._delete_attached_menu_and_command(state, source, event)
            self._drop_state(state["id"])
            return
        if action == "attachments":
            self._push_control_frame(source, state)
            await self._show_attachment_settings(state)
            return
        if action == "compression-engine":
            await self._open_compression_engine(state, source)
            return
        if action.startswith("compression-engine-set:"):
            await self._set_compression_engine_from_callback(state, action.partition(":")[2])
            return
        if action == "task-end-line":
            await self._open_task_end_line(state, source)
            return
        if action == "task-end-line-enable":
            await self._set_task_end_line_from_screen(state, True)
            return
        if action == "task-end-line-disable":
            await self._set_task_end_line_from_screen(state, False)
            return
        if action.startswith("task-end-line-transport:"):
            await self._set_task_end_transport_from_screen(
                state, action.partition(":")[2])
            return
        if action == "digest":
            await self._open_digest(state, source)
            return
        if action == "digest-disable":
            await self._disable_digest(state)
            return
        if action == "digest-edit-time":
            await self._edit_digest_time(state, source)
            return
        if action == "digest-enter-time":
            await self._enter_digest_time(state, source)
            return
        if action.startswith("digest-time-set:"):
            await self._set_digest_preset(state, action.partition(":")[2], source)
            return
        if action == "digest-logs":
            await self._show_digest_log_summary(state)
            return
        if action == "dream":
            await self._open_dream(state, source)
            return
        if action == "dream-enable":
            await self._set_dream_enabled(state, True)
            return
        if action == "dream-disable":
            await self._set_dream_enabled(state, False)
            return
        if action == "dream-edit-time":
            await self._edit_dream_time(state, source)
            return
        if action == "dream-enter-time":
            await self._enter_dream_time(state, source)
            return
        if action.startswith("dream-time-set:"):
            await self._set_dream_preset(state, action.partition(":")[2], source)
            return
        if action == "dream-lessons":
            await self._show_dream_lessons(state)
            return
        if action == "dream-lessons-delete":
            await self._confirm_delete_dream_lessons(state)
            return
        if action == "dream-lessons-delete-confirm":
            await self._delete_dream_lessons(state)
        if action == "debate":
            state["pending_mode"] = None
            state.pop("debate_pending", None)
            self._pending.pop(self._pending_key(Path(home), source), None)
            await self._open_debate(state, source)
            return
        if action.startswith("debate-"):
            parts = action.split(":")
            try:
                if parts[0] == "debate-modify" and len(parts) == 2:
                    await self._modify_debate_side(state, source, parts[1])
                    return
                if parts[0] == "debate-providers" and len(parts) == 3:
                    await self._modify_debate_side(state, source, parts[1], int(parts[2]))
                    return
                if parts[0] == "debate-provider" and len(parts) == 3:
                    await self._debate_provider_models(state, source, parts[1], int(parts[2]))
                    return
                if parts[0] == "debate-models" and len(parts) == 4:
                    await self._debate_provider_models(
                        state, source, parts[1], int(parts[2]), int(parts[3]))
                    return
                if parts[0] == "debate-model" and len(parts) == 4:
                    await self._save_debate_model(
                        state, source, parts[1], int(parts[2]), int(parts[3]))
                    return
                if parts[0] == "debate-type-model" and len(parts) == 3:
                    await self._type_debate_model(state, source, parts[1], int(parts[2]))
                    return
            except ValueError:
                pass
            await self._show_debate(state)
            return
        if action == "activity-trail-toggle":
            current = load_personal_settings(home, user_id)
            enabled = not bool(current.get("activity_trail_enabled", False))
            save_personal_settings(home, user_id, {"activity_trail_enabled": enabled})
            await self._render_home(
                state,
                note=f"Turn activity trail {'enabled' if enabled else 'disabled'} for your Telegram account in this profile.",
            )
            return
        if action in {"auto-fallback-toggle", "streaming-response-toggle", "threaded-replies-toggle",
                      "message-edits-toggle", "ack-fast-path-toggle", "model-picker-filters-toggle",
                      "footer-badges-toggle", "footer-badges-link-style-toggle",
                      "task-end-line-toggle", "voice-note-task-toggle",
                      "autonomous-mode-toggle", "autonomous-badges-toggle",
                      "provider-health-daemon-toggle"}:
            await self._toggle_profile_setting(state, action)
            return
        if action in {"download-mode-auto", "download-mode-explicit"}:
            mode = "auto" if action.endswith("auto") else "explicit"
            save_personal_settings(home, user_id, {"attachment_download_mode": mode})
            await self._show_attachment_settings(state, "File download preference saved for your account in this profile.")
            return
        if action.startswith("download-threshold:"):
            from gateway.telegram_personal_settings import ATTACHMENT_DOWNLOAD_THRESHOLDS_BYTES
            try:
                selected_mib = int(action.partition(":")[2])
            except ValueError:
                selected_mib = -1
            selected_bytes = selected_mib * 1024 * 1024
            if selected_bytes not in ATTACHMENT_DOWNLOAD_THRESHOLDS_BYTES:
                await self._answer(event, "That download threshold is unavailable.")
                return
            save_personal_settings(home, user_id, {"attachment_auto_download_threshold_bytes": selected_bytes})
            await self._show_attachment_settings(state, "Auto-download threshold saved.")
            return
        if action.startswith("explicit-limit:"):
            from gateway.telegram_personal_settings import ATTACHMENT_EXPLICIT_DOWNLOAD_LIMITS_BYTES
            try:
                selected_mib = int(action.partition(":")[2])
            except ValueError:
                selected_mib = -1
            selected_bytes = selected_mib * 1024 * 1024
            if selected_bytes not in ATTACHMENT_EXPLICIT_DOWNLOAD_LIMITS_BYTES:
                await self._answer(event, "That explicit download limit is unavailable.")
                return
            save_personal_settings(home, user_id, {"attachment_explicit_download_limit_bytes": selected_bytes})
            await self._show_attachment_settings(state, "Explicit receive limit saved for your account in this profile.")
            return
        if action in {"memory-on", "memory-off", "learning-on", "learning-off",
                      "memory-toggle", "learning-toggle", "reactions-toggle"}:
            field = ("memory_enabled" if action.startswith("memory-") else
                     "self_learning_enabled" if action.startswith("learning-") else "reactions_enabled")
            current = load_personal_settings(home, user_id)
            enabled = (not bool(current.get(field, True)) if action.endswith("toggle")
                       else action.endswith("on"))
            save_personal_settings(home, user_id, {field: enabled})
            if action == "learning-toggle" and state.get("control_action") == "learnings":
                # Toggled from the combined Learnings screen: stay there
                # (same as the fallback menu) instead of bouncing home.
                from plugins.platforms.telegram.rich_ui import learnings_view
                text, markup = learnings_view(
                    load_personal_settings(home, user_id), state["id"])
                await self._edit(state, text, markup)
            else:
                await self._render_home(state)
            return
        if action == "remove-search":
            save_personal_settings(home, user_id, {"search_instructions": ""})
            await self._render_home(state, note="Search instructions removed.")
            return
        if action == "edit-search":
            self._push_control_frame(source, state)
            mode = "search_instructions"
            state["pending_mode"] = mode
            self._pending[self._pending_key(Path(home), source)] = {"state_id": state["id"], "mode": mode}
            title = "Search instructions"
            scope = "Used when you ask `/search`."
            text = (f"# {title}\n\n*{scope}*\n\n"
                    "Send a message or a .md/.txt file now to replace these instructions. Choose Cancel or send `/cancel` "
                    "to keep the current text.\n\nOnly this Telegram account in this profile is affected.")
            await self._edit(state, text, inline_markup([[("Cancel", f"ps:{state['id']}:home", "danger")]]))
            return
        if action in {"learnings", "learning", "overview"}:
            if state.get("control_action") != "learnings":
                self._push_control_frame(source, state)
            from plugins.platforms.telegram.rich_ui import learnings_view
            state["control_action"] = "learnings"
            state["control_page"] = 0
            text, markup = learnings_view(load_personal_settings(home, user_id), state["id"])
            await self._edit(state, text, markup)
            return
        if action in {"your-data", "export"}:
            if state.get("control_action") != "your-data":
                self._push_control_frame(source, state)
            from plugins.platforms.telegram.rich_ui import your_data_view
            state["control_action"] = "your-data"
            state["control_page"] = 0
            text, markup = your_data_view(state["id"])
            await self._edit(state, text, markup)
            return
        if action == "live":
            await self._open_live_settings(state, source)
            return
        if action == "skills":
            await self._open_skills_settings(state, source)
            return
        if action == "mcp" or action.startswith("mcp-"):
            await self._dispatch_mcp_action(state, source, event, action)
            return
        if action.startswith("export-preferences"):
            await self._show_export_confirm(state, "preferences")
            return
        if action.startswith("export-credentials"):
            await self._show_export_confirm(state, "credentials")
            return
        if action.startswith("export-all"):
            await self._show_export_confirm(state, "all")
            return
        if action.startswith("export-confirm:"):
            scope = action.partition(":")[2]
            if scope not in {"preferences", "credentials", "all"}:
                await self._answer(event, "Unknown export scope.")
                return
            await self._perform_export(state, source, scope)
            return
        if action == "import":
            state["pending_mode"] = "import-file"
            self._pending[self._pending_key(Path(home), source)] = {"state_id": state["id"], "mode": "import-file"}
            from plugins.platforms.telegram.rich_ui import import_prompt_view
            text, markup = import_prompt_view(state["id"])
            await self._edit(state, text, markup)
            return
        if action == "import-confirm":
            await self._apply_import(state, source)
            return
        if action == "import-cancel":
            self._cancel_pending(state, source)
            from plugins.platforms.telegram.rich_ui import your_data_view
            state["control_action"] = "your-data"
            state["control_page"] = 0
            text, markup = your_data_view(
                state["id"], note="Import cancelled; no data was changed.")
            await self._edit(state, text, markup)
            return
        await self._answer(event, "This settings action is unavailable.")

    async def handle_message(self, event: Any, source: Any, text: str) -> bool:
        """Consume the next private reply only when that same user started an edit/import."""
        if not self._is_private(source) or not source.user_id:
            return False
        self._prune()
        home = self._home(source)
        key = self._pending_key(home, source)
        pending = self._pending.get(key)
        if not pending:
            return False
        state = self._states.get(pending["state_id"])
        if not state:
            self._pending.pop(key, None)
            return False
        stripped = str(text or "").strip()
        if stripped.lower() == "/cancel":
            self._cancel_pending(state, source)
            await self._render_home(state, note="Cancelled; no changes were made.")
            return True
        mode = pending["mode"]
        message = getattr(event, "message", None)
        if mode == "search_instructions" and getattr(message, "document", None) is not None:
            return await self._receive_instructions_file(event, source, state, mode)
        if mode == "digest-time" and not stripped.startswith("/"):
            return await self._save_digest_time(state, source, stripped)
        if mode == "dream-time" and not stripped.startswith("/"):
            return await self._save_dream_time(state, source, stripped)
        if mode == "debate-model" and not stripped.startswith("/"):
            return await self._save_typed_debate_model(state, source, stripped)
        if stripped.startswith("/") and mode not in {"import-file"}:
            if mode in {"digest-time", "dream-time", "debate-model"}:
                self._cancel_pending(state, source)
            return False
        if mode == "search_instructions":
            save_personal_settings(home, source.user_id, {mode: stripped})
            self._cancel_pending(state, source)
            await self._render_home(state, note="Instructions saved for this Telegram account.")
            return True
        if mode == "mcp-add-json":
            if len(stripped) > 12000:
                await self._edit(state, "# MCP configuration too large\n\nSend a JSON object under 12,000 characters or `/cancel`.",
                                 inline_markup([[("Cancel", f"ps:{state['id']}:home", "danger")]]))
                return True
            try:
                payload = json.loads(stripped)
                name, config = self._validate_mcp_payload(payload)
                existing = dict(self._load_profile_mcp(state["home"]))
                existing.update(load_personal_settings(state["home"], source.user_id).get("personal_mcp_servers") or {})
                if name in existing:
                    raise ValueError("That server name already exists in profile or personal settings; use a new name.")
            except Exception as exc:
                await self._edit(state, f"# MCP configuration not accepted\n\n{self._safe_error(exc)}\n\nCorrect the JSON or send `/cancel`.",
                                 inline_markup([[("Cancel", f"ps:{state['id']}:home", "danger")]]))
                return True
            self._cancel_pending(state, source, keep_payload=True)
            state["pending_mode"] = "mcp-add-confirm"
            state["pending_mcp"] = {"name": name, "config": config}
            summary = self._mcp_summary(name, config)
            text = (
                "# Confirm MCP configuration\n\n"
                + summary
                + "\n\n*Saved only to this account. The server may start a local process or contact a remote endpoint when used; it is selected only for your turns.*"
            )
            await self._edit(state, text, inline_markup([[("Save MCP configuration", f"ps:{state['id']}:mcp-add-confirm", "primary"),
                                                          ("Cancel", f"ps:{state['id']}:home", "danger")]]))
            return True
        if mode == "import-file":
            return await self._receive_import(event, source, state, stripped)
        return False

    async def _receive_instructions_file(self, event: Any, source: Any, state: dict[str, Any], mode: str) -> bool:
        """Save a sent document's plain-text contents as the pending instructions field.

        Any file that decodes as clean UTF-8 is accepted (.md/.txt and the
        rest); binary files are rejected. The edit stays open after a
        rejection so the user can retry with another file or typed text.
        """
        message = getattr(event, "message", None)
        declared = int(getattr(getattr(message, "file", None), "size", 0) or 0)
        if declared > INSTRUCTIONS_FILE_MAX_BYTES:
            await self._edit(state, "# Instructions file too large\n\nSend a text file under 100 KB or `/cancel`.",
                             inline_markup([[("Cancel", f"ps:{state['id']}:home", "danger")]]))
            return True
        paths, _types, note = await self.adapter._cache_inbound_media(message)
        if note or not paths:
            await self._edit(state, "# Instructions file not received\n\nThe attachment could not be downloaded. Try another file or cancel.",
                             inline_markup([[("Cancel", f"ps:{state['id']}:home", "danger")]]))
            return True
        try:
            raw = await asyncio.to_thread(Path(paths[0]).read_bytes)
        except OSError:
            await self._edit(state, "# Instructions file not received\n\nThe attachment could not be read. Try another file or cancel.",
                             inline_markup([[("Cancel", f"ps:{state['id']}:home", "danger")]]))
            return True
        finally:
            try:
                await asyncio.to_thread(Path(paths[0]).unlink, missing_ok=True)
            except OSError:
                logger.debug("Could not remove cached instructions file", exc_info=True)
        if len(raw) > INSTRUCTIONS_FILE_MAX_BYTES:
            await self._edit(state, "# Instructions file too large\n\nSend a text file under 100 KB or `/cancel`.",
                             inline_markup([[("Cancel", f"ps:{state['id']}:home", "danger")]]))
            return True
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            await self._edit(state, "# Instructions file not accepted\n\nThat file is not plain text. Send a .md or .txt file or `/cancel`.",
                             inline_markup([[("Cancel", f"ps:{state['id']}:home", "danger")]]))
            return True
        text = text.strip()
        if not text:
            await self._edit(state, "# Instructions file is empty\n\nThat file has no text in it. Send a file with instructions or `/cancel`.",
                             inline_markup([[("Cancel", f"ps:{state['id']}:home", "danger")]]))
            return True
        save_personal_settings(state["home"], source.user_id, {mode: text})
        self._cancel_pending(state, source)
        await self._render_home(state, note=f"Instructions saved from file ({len(text):,} characters).")
        return True

    def _cancel_pending(self, state: dict[str, Any], source: Any, *, keep_payload: bool = False) -> None:
        self._pending.pop(self._pending_key(Path(state["home"]), source), None)
        state["pending_mode"] = None
        if not keep_payload:
            state.pop("pending_mcp", None)
            pending_import = state.pop("pending_import", None) or {}
            if pending_import.get("path"):
                try:
                    Path(pending_import["path"]).unlink(missing_ok=True)
                except OSError:
                    logger.debug("Could not clean cancelled personal import archive", exc_info=True)

    async def _show_mcp(self, state: dict[str, Any], note: str = "", *, page: Optional[int] = None) -> None:
        from plugins.platforms.telegram.rich_ui import mcp_servers_view
        settings = load_personal_settings(state["home"], state["user_id"])
        selected = set(settings.get("selected_mcp_servers") or [])
        servers = dict(self._load_profile_mcp(state["home"]))
        servers.update(settings.get("personal_mcp_servers") or {})
        names = sorted(servers)
        state["mcp_names"] = names
        if page is not None:
            state["mcp_page"] = page
        state["control_action"] = "mcp"
        state["control_page"] = max(0, int(state.get("mcp_page", 0) or 0))
        complete = getattr(self.adapter, "_complete_control_frame", None)
        if callable(complete):
            complete({"kind": "personal", "action": "mcp", "page": state["control_page"]})
        text, markup = mcp_servers_view(
            [(name, name in selected) for name in names], state["id"],
            note=note, page=state.get("mcp_page", 0),
        )
        await self._edit(state, text, markup)

    async def open_mcp(self, source: Any, *, message_id: Any = None, reply_to: Any = None) -> bool:
        """Open this Telegram user's existing private MCP selection view."""
        if not self._is_private(source) or not source.user_id:
            return False
        await self.open(source, message_id=message_id, reply_to=reply_to)
        state_id = self._owner_state.get(self._owner_key(self._home(source), source))
        state = self._states.get(state_id) if state_id is not None else None
        if not state:
            return False
        self._push_control_frame(source, state)
        await self._show_mcp(state)
        return True

    async def open_custom_mcp(self, source: Any, *, message_id: Any = None) -> bool:
        """Open this Telegram user's existing private custom-MCP setup flow."""
        if not self._is_private(source) or not source.user_id:
            return False
        await self.open(source, message_id=message_id)
        state_id = self._owner_state.get(self._owner_key(self._home(source), source))
        state = self._states.get(state_id) if state_id is not None else None
        if not state:
            return False
        self._push_control_frame(source, state)
        await self._start_mcp_add(state, source)
        return True

    async def _start_mcp_add(self, state: dict[str, Any], source: Any) -> None:
        state["pending_mode"] = "mcp-add-json"
        self._pending[self._pending_key(Path(state["home"]), source)] = {
            "state_id": state["id"], "mode": "mcp-add-json",
        }
        text = (
            "# Add a custom MCP server\n\n"
            "**Remote**\n`{\"name\":\"server-name\",\"config\":{\"url\":\"https://…\"}}`\n\n"
            "**Local**\nInclude `command` and `args` for a stdio server.\n\n"
            "*Use `${ENV_NAME}` for profile secrets; never paste tokens here.*\n"
            "*Private to this account. Exact non-secret details are reviewed before saving; "
            "the server runs only when selected and used.*"
        )
        await self._edit(state, text, inline_markup([[('Cancel', f"ps:{state['id']}:home", "danger")]]))

    @staticmethod
    def _load_profile_mcp(home: str) -> dict[str, Any]:
        from hermes_cli.config import read_user_config_raw
        cfg = read_user_config_raw(Path(home) / "config.yaml")
        servers = cfg.get("mcp_servers", {}) if isinstance(cfg, dict) else {}
        return servers if isinstance(servers, dict) else {}

    async def _toggle_mcp(self, state: dict[str, Any], raw_index: str) -> None:
        try:
            index = int(raw_index)
            name = state["mcp_names"][index]
        except (TypeError, ValueError, IndexError, KeyError):
            await self._show_mcp(state, "That MCP selection expired. Open the list again.")
            return
        settings = load_personal_settings(state["home"], state["user_id"])
        selected = set(settings.get("selected_mcp_servers") or [])
        if name in selected:
            selected.remove(name)
        else:
            selected.add(name)
        save_personal_mcp_settings(state["home"], state["user_id"], {
            "mcp_mode": "selected", "selected_mcp_servers": sorted(selected),
        })
        await self._show_mcp(state)

    async def _show_export_confirm(self, state: dict[str, Any], scope: str) -> None:
        from plugins.platforms.telegram.rich_ui import export_confirm_view
        text, markup = export_confirm_view(state["id"], scope)
        await self._edit(state, text, markup)

    async def _perform_export(self, state: dict[str, Any], source: Any, scope: str) -> None:
        if not self._is_private(source):
            await self._render_home(state, note="Exports can only be sent in a private chat.")
            return
        tmpdir = Path(tempfile.mkdtemp(prefix="hermes-telegram-export-"))
        try:
            try:
                tmpdir.chmod(0o700)
            except OSError:
                pass
            out = tmpdir / ("personal-preferences.json" if scope == "preferences" else f"hermes-{scope}.zip")
            if scope == "preferences":
                payload = {
                    "kind": "hermes.telegram.personal-settings",
                    "version": 1,
                    "settings": public_personal_settings(load_personal_settings(state["home"], state["user_id"])),
                }
                out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                out.chmod(0o600)
            elif scope == "credentials":
                self._create_credentials_archive(state, out)
            else:
                await asyncio.to_thread(self._create_full_backup, state["home"], out)
            client = self.adapter._client
            if client is None:
                raise RuntimeError("Telegram is disconnected")
            caption = {
                "preferences": "Your Telegram personal settings only (no credentials).",
                "credentials": "Credential archive — plaintext secret material. Keep it secure.",
                "all": "Full Hermes profile backup — may contain credentials and Telegram session data.",
            }[scope]
            thread_id = source.thread_id
            await client.send_file(
                self.adapter._peer_for(source.chat_id), str(out), caption=caption,
                reply_to=int(thread_id) if thread_id else None,
            )
            await self._render_home(state, note="Export sent to this private chat. The temporary archive was removed.")
        except Exception as exc:
            logger.warning("Telegram personal export failed (%s)", type(exc).__name__, exc_info=True)
            await self._render_home(state, note="Export failed safely; no other user's data was changed.")
        finally:
            try:
                for child in tmpdir.iterdir():
                    child.unlink(missing_ok=True)
                tmpdir.rmdir()
            except OSError:
                logger.debug("Could not remove temporary Telegram export directory", exc_info=True)

    def _create_credentials_archive(self, state: dict[str, Any], out: Path) -> None:
        home = Path(state["home"]).resolve()
        candidates = [home / ".env", home / "auth.json", home / "vault.key", home / "vault.json.enc"]
        try:
            session_path = self.adapter._session_file().resolve()
            if session_path.is_relative_to(home):
                candidates.append(session_path)
        except Exception:
            logger.debug("Could not resolve profile Telegram session for credential export", exc_info=True)
        files = []
        for item in candidates:
            try:
                resolved = item.resolve(strict=True)
                if resolved.is_relative_to(home) and resolved.is_file():
                    files.append((resolved, resolved.relative_to(home)))
            except (OSError, ValueError):
                continue
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, relative in files:
                archive.write(path, arcname=relative.as_posix())
        out.chmod(0o600)

    @staticmethod
    def _create_full_backup(home: str, out: Path) -> None:
        from gateway.run import _profile_runtime_scope
        from hermes_cli.backup import run_backup
        with _profile_runtime_scope(Path(home)):
            ok = run_backup(Namespace(output=str(out)))
        if not ok or not out.is_file():
            raise RuntimeError("Profile backup was incomplete")
        try:
            out.chmod(0o600)
        except OSError:
            pass

    async def _receive_import(self, event: Any, source: Any, state: dict[str, Any], text: str) -> bool:
        message = getattr(event, "message", None)
        file_path: Optional[str] = None
        if getattr(message, "document", None) is not None:
            paths, _types, note = await self.adapter._cache_inbound_media(message)
            if note or not paths:
                await self._edit(state, "# Import not received\n\nThe attachment could not be cached. Try another file or cancel.",
                                 inline_markup([[("Cancel", f"ps:{state['id']}:import-cancel", "danger")]]))
                return True
            file_path = paths[0]
        elif text.startswith("{"):
            file_path = None
        else:
            return False
        try:
            if file_path and Path(file_path).suffix.lower() == ".zip":
                preview = self._preview_backup(Path(file_path))
                state["pending_import"] = {"kind": "backup", "path": file_path, "preview": preview}
            else:
                if file_path:
                    raw = Path(file_path).read_text(encoding="utf-8")
                else:
                    raw = text
                payload = json.loads(raw)
                if not isinstance(payload, dict) or payload.get("kind") != "hermes.telegram.personal-settings" or payload.get("version") != 1:
                    raise ValueError("This JSON is not a supported personal-settings export.")
                changes = _validated_changes(payload.get("settings", {}))
                current = load_personal_settings(state["home"], state["user_id"])
                changed = {key: value for key, value in changes.items() if current.get(key) != value}
                state["pending_import"] = {"kind": "preferences", "changes": changed, "preview": self._preference_import_summary(changed)}
                if file_path:
                    Path(file_path).unlink(missing_ok=True)
        except Exception as exc:
            if file_path:
                Path(file_path).unlink(missing_ok=True)
            await self._edit(state, f"# Import not accepted\n\n{self._safe_error(exc)}\n\nNo data was changed. Send a supported file or `/cancel`.",
                             inline_markup([[("Cancel", f"ps:{state['id']}:import-cancel", "danger")]]))
            return True
        state["pending_mode"] = "import-confirm"
        details = state["pending_import"]["preview"]
        self._pending[self._pending_key(Path(state["home"]), source)] = {"state_id": state["id"], "mode": "import-confirm"}
        await self._edit(state, "# Import preview\n\n" + details + "\n\n*Nothing is imported until you confirm.*",
                         inline_markup([[("Confirm import", f"ps:{state['id']}:import-confirm", "primary"),
                                         ("Cancel", f"ps:{state['id']}:import-cancel", "danger")]]))
        return True

    @staticmethod
    def _preview_backup(path: Path) -> str:
        from hermes_cli import backup
        from plugins.platforms.telegram.rich_ui import _code_cell, rich_table
        if not zipfile.is_zipfile(path):
            raise ValueError("The attachment is not a ZIP archive.")
        with zipfile.ZipFile(path, "r") as archive:
            ok, reason = backup._validate_backup_zip(archive)
            if not ok:
                raise ValueError(reason)
            prefix = backup._detect_prefix(archive)
            names = [name for name in archive.namelist() if not name.endswith("/")]
        display = [name[len(prefix):] if prefix and name.startswith(prefix) else name for name in names]
        credentials = sum(1 for name in display if Path(name).name in {".env", "auth.json", "vault.key", "vault.json.enc"} or name.endswith(".session"))
        telegram = sum(1 for name in display if "telegram" in name.lower())
        rows = [
            ("Target", "Active profile"),
            ("Files", str(len(display))),
            ("Credential/session files", str(credentials)),
            ("Telegram-related paths", str(telegram)),
            ("Overwrite scope", "Files with matching paths"),
        ]
        table = rich_table(("Field", "Value"), rows)
        sample = "\n".join(f"- `{_code_cell(name)}`" for name in display[:12]) or "_No files in the archive._"
        if len(display) > 12:
            sample += f"\n- … and {len(display) - 12} more files"
        return (table + "\n\n**Sample paths**\n\n" + sample
                + "\n\n*The gateway will not be restarted by this import flow.*")

    @staticmethod
    def _preference_import_summary(changes: dict[str, Any]) -> str:
        from plugins.platforms.telegram.rich_ui import rich_table
        if not changes:
            return "_No preference values differ from your current settings._"
        rows = []
        for key, value in changes.items():
            label = key.replace("_", " ").title()
            if "instruction" in key:
                summary = f"{len(str(value))} characters"
            elif key in {"default_model", "default_provider", "mcp_mode"}:
                summary = str(value)
            elif isinstance(value, list):
                summary = f"{len(value)} items"
            elif isinstance(value, bool):
                summary = "On" if value else "Off"
            else:
                summary = str(value)
            rows.append((label, summary))
        return ("*Target: this Telegram account's personal settings only.*\n\n"
                + rich_table(("Field", "Incoming value"), rows))

    async def _apply_import(self, state: dict[str, Any], source: Any) -> None:
        pending = state.get("pending_import")
        if not pending:
            await self._render_home(state, note="Import preview expired. Please upload the file again.")
            return
        try:
            if pending["kind"] == "preferences":
                changes = pending["changes"]
                if changes:
                    save_personal_settings(state["home"], state["user_id"], changes)
                summary = f"Imported {len(changes)} personal preference field(s)."
            else:
                restored = await asyncio.to_thread(self._apply_backup_without_restart, state["home"], pending["path"])
                summary = f"Imported {restored} file(s) into this profile. The gateway was not restarted."
            self._cancel_pending(state, source)
            state.pop("pending_import", None)
            path = pending.get("path")
            if path:
                Path(path).unlink(missing_ok=True)
            await self._render_home(state, note=summary)
        except Exception as exc:
            logger.warning("Telegram personal import failed (%s)", type(exc).__name__, exc_info=True)
            self._cancel_pending(state, source)
            await self._render_home(state, note=f"Import failed safely: {self._safe_error(exc)}")

    @staticmethod
    def _apply_backup_without_restart(home: str, archive_path: str) -> int:
        from hermes_cli import backup
        target = Path(home).resolve()
        archive_path = Path(archive_path).resolve()
        if not archive_path.is_file() or not zipfile.is_zipfile(archive_path):
            raise ValueError("The backup archive is missing or invalid.")
        with backup._backup_operation_lock(target):
            with zipfile.ZipFile(archive_path, "r") as archive:
                ok, reason = backup._validate_backup_zip(archive)
                if not ok:
                    raise ValueError(reason)
                prefix = backup._detect_prefix(archive)
                members = [name for name in archive.namelist() if not name.endswith("/")]
                restored, _external, errors, _runtime, _shrunk = backup._import_members(
                    archive, members, prefix, target, len(members),
                )
        if errors:
            raise RuntimeError(f"{len(errors)} file(s) could not be restored")
        return int(restored)

    def _validate_mcp_payload(self, payload: Any) -> tuple[str, dict[str, Any]]:
        if not isinstance(payload, dict):
            raise ValueError("Expected a JSON object with `name` and `config`.")
        name = str(payload.get("name") or "").strip()
        config = payload.get("config")
        if not _MCP_NAME_RE.fullmatch(name):
            raise ValueError("MCP name must start with a letter and contain only letters, numbers, dot, underscore, or hyphen (max 64 characters).")
        if not isinstance(config, dict):
            raise ValueError("`config` must be an object.")
        validate_personal_mcp_config(name, config)
        return name, json.loads(json.dumps(config))

    @staticmethod
    def _safe_error(exc: BaseException) -> str:
        try:
            from hermes_cli.mcp_config import redact_mcp_probe_text
            return redact_mcp_probe_text(str(exc))[:800]
        except Exception:
            return str(exc).replace("\n", " ")[:800]

    @staticmethod
    def _mcp_summary(name: str, config: dict[str, Any]) -> str:
        transport = "HTTP/SSE" if config.get("url") else "stdio"
        lines = [f"**Name:** `{name}`", f"**Transport:** {transport}"]
        if config.get("url"):
            lines.append(f"**Endpoint:** `{str(config['url'])[:500]}`")
        else:
            lines.append(f"**Command:** `{str(config.get('command') or '')[:300]}`")
            args = config.get("args") or []
            lines.append(f"**Arguments:** `{json.dumps(args, ensure_ascii=False)[:800]}`")
        env_keys = sorted((config.get("env") or {}).keys()) if isinstance(config.get("env"), dict) else []
        if env_keys:
            lines.append("**Environment names:** " + ", ".join(f"`{name}`" for name in env_keys))
        headers = sorted((config.get("headers") or {}).keys()) if isinstance(config.get("headers"), dict) else []
        if headers:
            lines.append("**Headers:** " + ", ".join(f"`{name}`" for name in headers) + " (values hidden)")
        return "\n".join(lines)

    async def _save_mcp(self, state: dict[str, Any], source: Any) -> None:
        pending = state.get("pending_mcp")
        if not pending:
            await self._show_mcp(state, "MCP confirmation expired; nothing was saved.")
            return
        name, config = pending["name"], dict(pending["config"])
        config.setdefault("enabled", True)
        settings = load_personal_settings(state["home"], state["user_id"])
        personal_servers = dict(settings.get("personal_mcp_servers") or {})
        if name in personal_servers or name in self._load_profile_mcp(state["home"]):
            raise ValueError("An MCP with that name already exists in profile or personal settings")
        personal_servers[name] = config
        selected = set(settings.get("selected_mcp_servers") or [])
        selected.add(name)
        from hermes_cli import mcp_catalog
        if mcp_catalog.get_entry(name) is not None:
            raise ValueError("This MCP name is reserved by the curated catalog")
        save_personal_mcp_settings(state["home"], state["user_id"], {
            "mcp_mode": "selected", "selected_mcp_servers": sorted(selected),
            "personal_mcp_servers": personal_servers,
        })
        self._cancel_pending(state, source)
        await self._show_mcp(state, f"Saved `{name}` privately and selected it for your Telegram account. It will be available on your next turn.")
