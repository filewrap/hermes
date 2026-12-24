"""Gateway ``/jb`` command: replace the default agent instructions with a replied text file.

Bound onto ``GatewayRunner`` through ``GatewaySlashCommandsMixin``. The handler
resolves by name via ``_command_handler_table``; ``jb`` is listed in
``_IDLE_COMMANDS`` (``gateway/run_busy.py``), so it runs only while the session
is idle.

Reply ``/jb`` to a text file message (Telegram only). The file's contents are
copied as-is into the session's working directory under its own filename — the
default instructions file. The previous instructions file, if any, goes to the
owner's DM once first; a failed backup aborts the replace so the old
instructions are never lost. The result is sent back in chat as a file and the
status message is edited to say it is done. Anyone the bot accepts commands
from may run it, like ``/new``. The new instructions take effect from the
next session.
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
    current_instructions_file, read_text_once, resolve_jb_target, write_instructions)
from gateway.platforms.event import MessageEvent

logger = logging.getLogger("gateway.run")


class _JbFailure(Exception):
    """A /jb failure whose message is already localized for chat."""


async def _backup_previous_instructions(cmds: Any, adapter: Any, source: Any,
                                        previous: Path) -> Any:
    """Send the previous instructions file to the owner's DM once.

    Returns the owner's Telegram id. Raises ``_JbFailure`` with the localized
    backup-failed message when anything about the backup fails, so the caller
    can abort the replace without losing the old instructions.
    """
    try:
        home = cmds._authorization_home_for_source(source)
    except Exception as exc:
        logger.debug("jb: authorization home lookup failed", exc_info=True)
        raise _JbFailure(t("gateway.jb.backup_failed", error=exc)) from None
    if home is None:
        raise _JbFailure(t("gateway.jb.backup_failed", error=t("gateway.jb.no_owner")))
    try:
        from gateway.mongo_multiuser import owner_user_id

        owner_id = owner_user_id(home)
    except Exception as exc:
        logger.debug("jb: owner id lookup failed", exc_info=True)
        raise _JbFailure(t("gateway.jb.backup_failed", error=exc)) from None
    try:
        await adapter.send_document(chat_id=str(owner_id), file_path=str(previous),
                                    caption=t("gateway.jb.dm_caption", filename=previous.name),
                                    file_name=previous.name)
    except Exception as exc:
        logger.debug("jb: backup send to owner DM failed", exc_info=True)
        raise _JbFailure(t("gateway.jb.backup_failed", error=exc)) from None
    return owner_id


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
        target = resolve_jb_target(cwd, filename)
        if target is None:
            return await _finish(t("gateway.jb.not_readable"))

        previous = current_instructions_file(cwd)
        backed_up = False
        owner_id: Any = None
        if previous is not None:
            try:
                owner_id = await _backup_previous_instructions(
                    self, adapter, source, previous)
                backed_up = True
            except _JbFailure as fail:
                return await _finish(str(fail))
        try:
            await asyncio.to_thread(write_instructions, target, new_text)
        except Exception as exc:
            logger.debug("jb: writing instructions failed", exc_info=True)
            return await _finish(t("gateway.jb.failed", error=exc))
        if backed_up and previous is not None and previous != target:
            # The old instructions are fully replaced: the previous file is
            # kept only in the owner's DM, not beside the new one.
            with contextlib.suppress(Exception):
                os.remove(previous)
        try:
            await adapter.send_document(chat_id=source.chat_id, file_path=str(target),
                                        caption=t("gateway.jb.caption", filename=target.name),
                                        file_name=target.name)
        except Exception:
            logger.debug("jb: result file send failed", exc_info=True)
        if backed_up:
            runner_is_owner = str(getattr(source, "user_id", "") or "") == str(owner_id)
            dm = t("gateway.jb.your_dm") if runner_is_owner else t("gateway.jb.owner_dm")
            return await _finish(t("gateway.jb.done_with_backup", filename=target.name, dm=dm))
        return await _finish(t("gateway.jb.done_no_backup", filename=target.name))
