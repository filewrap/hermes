"""Gateway ``/jb`` command: replace the default agent instructions with a replied text file.

Bound onto ``GatewayRunner`` through ``GatewaySlashCommandsMixin``. The handler
resolves by name via ``_command_handler_table``; ``jb`` is listed in
``_IDLE_COMMANDS`` (``gateway/run_busy.py``), so it runs only while the session
is idle.

Reply ``/jb`` to a text file message (Telegram only). The replied filename
is irrelevant: its contents replace ``AGENTS.md`` in the session's working
directory, the name the prompt builder loads. There is ONE main backup,
identical to the default instructions, created once before the first replace
under ``<home>/jb-backups/`` and sent to the owner's DM; a failed backup
send aborts the replace untouched. Later /jb runs never touch it and save
no new backups; they only point at the message it was first sent in. The
replied target file is also saved persistently under its own name and sent
back in chat. Anyone the bot accepts commands from may run it, like
``/new``. The new instructions take effect from the next session.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path
from typing import Any

from agent.i18n import t
from gateway.config import Platform
from gateway.jb_instructions import (
    JB_TARGET_NAME, backup_message_link, current_instructions_file,
    ensure_main_backup, jb_backup_dir, main_backup_state, read_text_once,
    record_backup_message, save_target, stale_instruction_files,
    verify_backup, write_instructions)
from gateway.platforms.event import MessageEvent

logger = logging.getLogger("gateway.run")


class _JbFailure(Exception):
    """A /jb failure whose message is already localized for chat."""


def _jb_state_home(cmds: Any, source: Any) -> Path:
    """Persistent home for /jb backups: authorization home, else launch home.

    Non-multiplexed hosts have no authorization home; that must not abort
    /jb — the launch (root) home is directly accessible after restart.
    """
    try:
        home = cmds._authorization_home_for_source(source)
    except Exception:
        logger.debug("jb: authorization home lookup failed", exc_info=True)
        home = None
    if home is not None:
        return Path(home)
    from hermes_cli.config_providers import global_provider_home

    return Path(global_provider_home())


def _resolve_owner_id(cmds: Any, source: Any) -> str | None:
    """Owner Telegram id: authorization home, then launch home, then runner.

    No no-owner abort: on a non-multiplexed host the launch home carries the
    owner config, and failing that the DM goes to whoever ran /jb.
    """
    from gateway.mongo_multiuser import owner_user_id

    homes: list[Path] = []
    try:
        home = cmds._authorization_home_for_source(source)
        if home is not None:
            homes.append(Path(home))
    except Exception:
        logger.debug("jb: authorization home lookup failed", exc_info=True)
    try:
        from hermes_cli.config_providers import global_provider_home

        launch = Path(global_provider_home())
        if launch not in homes:
            homes.append(launch)
    except Exception:
        logger.debug("jb: launch home lookup failed", exc_info=True)
    for home in homes:
        try:
            return str(owner_user_id(home))
        except Exception:
            continue
    runner = str(getattr(source, "user_id", "") or "").strip()
    return runner or None


async def _send_checked(adapter: Any, **kwargs: Any) -> Any:
    """Send a document; raise _JbFailure unless the result says success.

    Telegram send_document returns SendResult(success=False, ...) instead of
    raising — an unchecked result is how a failed backup DM once read as done.
    """
    try:
        result = await adapter.send_document(**kwargs)
    except Exception as exc:
        raise _JbFailure(t("gateway.jb.backup_failed", error=exc)) from None
    if result is None or not getattr(result, "success", False):
        error = getattr(result, "error", None) or "send failed"
        raise _JbFailure(t("gateway.jb.backup_failed", error=error))
    return result


class GatewayJbCommandsMixin:
    """Gateway ``/jb`` command handler."""

    async def _handle_jb_command(self, event: MessageEvent) -> str | None:
        """Handle /jb — replace the default agent instructions with a replied text file."""
        source = event.source
        reply_to = getattr(event, "reply_to_message_id", None)

        async def _reply(text: str) -> str | None:
            if await self._send_telegram_command_card(
                event, title="JB", text=text,
            ):
                return None
            return text

        if not reply_to:
            return await _reply(t("gateway.jb.usage"))
        if getattr(source, "platform", None) != Platform.TELEGRAM:
            return await _reply(t("gateway.jb.not_telegram"))
        adapter = self._delivery_adapter_for(source)
        if not adapter:
            return await _reply(t("gateway.jb.no_adapter"))
        try:
            reply_id = int(str(reply_to).strip())
        except (TypeError, ValueError):
            return await _reply(t("gateway.jb.no_file"))

        status_id: str | None = None
        try:
            sent = await adapter.send(
                str(source.chat_id), t("gateway.jb.working"),
                metadata=self._thread_metadata_for_source(source))
            if sent is not None and getattr(sent, "success", False):
                status_id = getattr(sent, "message_id", None)
        except Exception:
            logger.debug("jb: status message send failed", exc_info=True)
            status_id = None

        async def _finish(text: str) -> str | None:
            if status_id:
                try:
                    await adapter.edit_message(str(source.chat_id), status_id, text)
                    return None
                except Exception:
                    logger.debug("jb: status message edit failed", exc_info=True)
            return await _reply(text)

        try:
            downloaded = await adapter.download_message_file(source, reply_id)
        except Exception as exc:
            logger.debug("jb: file download failed", exc_info=True)
            return await _finish(t("gateway.jb.download_failed", error=exc))
        if not downloaded.get("ok"):
            return await _finish(t("gateway.jb.download_failed",
                                   error=downloaded.get("error") or t("gateway.jb.no_file")))
        cached_path = downloaded.get("cached_path")
        filename = downloaded.get("file_name")
        if not cached_path or not filename:
            return await _finish(t("gateway.jb.no_file"))
        new_text = await asyncio.to_thread(read_text_once, cached_path)
        if new_text is None:
            return await _finish(t("gateway.jb.not_readable"))

        from hermes_cli.init_command import _resolve_session_cwd

        cwd = _resolve_session_cwd(self._session_key_for_source(source))
        # Filename is irrelevant: content always lands in AGENTS.md.
        target = Path(cwd) / JB_TARGET_NAME
        home = _jb_state_home(self, source)
        owner_id = _resolve_owner_id(self, source)

        # The ONE main backup: created once from the default instructions
        # before the first replace, identical to them. Later runs verify
        # hash identity, leave it untouched, save no new backups.
        previous = current_instructions_file(cwd)
        stale = stale_instruction_files(cwd)
        state = await asyncio.to_thread(main_backup_state, home)
        backup: Path | None = None
        created = False
        try:
            if state is not None:
                backup = jb_backup_dir(home) / state["file"]
                if not await asyncio.to_thread(verify_backup, home, backup):
                    raise OSError("main backup missing or hash mismatch")
            elif previous is not None:
                backup, created = await asyncio.to_thread(
                    ensure_main_backup, home, previous)
            saved_target = await asyncio.to_thread(
                save_target, home, filename, new_text)
        except Exception as exc:
            logger.debug("jb: main backup/target failed", exc_info=True)
            return await _finish(t("gateway.jb.backup_failed", error=exc))

        # First creation: backup DM must go; failure aborts untouched.
        # Persist the sent message reference for later-run notices.
        if created and backup is not None:
            if not owner_id:
                return await _finish(t("gateway.jb.backup_failed",
                                       error=t("gateway.jb.no_owner")))
            try:
                sent = await _send_checked(
                    adapter, chat_id=str(owner_id), file_path=str(backup),
                    caption=t("gateway.jb.dm_caption", filename=backup.name),
                    file_name=backup.name)
            except _JbFailure as fail:
                return await _finish(str(fail))
            message_id = getattr(sent, "message_id", None)
            if message_id:
                await asyncio.to_thread(
                    record_backup_message, home, str(owner_id), str(message_id))
                state = await asyncio.to_thread(main_backup_state, home)

        try:
            await asyncio.to_thread(write_instructions, target, new_text)
        except Exception as exc:
            logger.debug("jb: writing instructions failed", exc_info=True)
            return await _finish(t("gateway.jb.failed", error=exc))
        # Neutralize stale candidates only now, after the main backup
        # exists, so the new AGENTS.md is what the prompt builder loads.
        for old in stale:
            with contextlib.suppress(Exception):
                os.remove(old)
        # Send the replied target back under its own name, result checked.
        try:
            await _send_checked(
                adapter, chat_id=source.chat_id, file_path=str(saved_target),
                caption=t("gateway.jb.caption", filename=filename),
                file_name=filename)
        except _JbFailure:
            logger.debug("jb: result file send failed", exc_info=True)
        if created:
            runner_is_owner = str(getattr(source, "user_id", "") or "") == str(owner_id)
            dm = t("gateway.jb.your_dm") if runner_is_owner else t("gateway.jb.owner_dm")
            return await _finish(t("gateway.jb.done_with_backup", filename=filename, dm=dm))
        if backup is not None:
            link = backup_message_link(state)
            if link:
                return await _finish(t(
                    "gateway.jb.done_backup_already_sent_link",
                    filename=filename, link=link))
            number = str((state or {}).get("message_id") or "")
            return await _finish(t(
                "gateway.jb.done_backup_already_sent_number",
                filename=filename, number=number or "?"))
        return await _finish(t("gateway.jb.done_no_backup", filename=filename))
