"""Gateway slash command for the digest (V3 item 6): ``/digest``.

Instant and deterministic — collected locally, no model call. The
automatic digest at the configured time is the agent turn (cron job,
last-used model); this command renders the same sources directly and
advances the last-digest cursor. ``/digest logs`` is the one-click
offline log summary (item 12) over the current logs.
"""

from __future__ import annotations

import asyncio
import logging
import time

from gateway.platforms.event import MessageEvent

logger = logging.getLogger(__name__)


class GatewayDigestCommandsMixin:
    """``/digest`` instant digest and ``/digest logs`` log summary."""

    async def _handle_digest_command(self, event: MessageEvent) -> str | None:
        from gateway.digest import (
            collect_digest, render_digest_html, render_digest_text, write_cursor,
        )

        home = self._resolve_profile_home_for_source(event.source)
        args = event.get_command_args().strip().lower().split()
        if args and args[0] in ("logs", "log", "errors"):
            from agent.log_summarizer import render_summary, summarize_log_files

            summary = await asyncio.to_thread(summarize_log_files, home, top_n=15)
            text = render_summary(summary, title="Log summary (current logs)")
            if await self._send_telegram_command_card(
                    event, title="Log summary", text=text):
                return None
            return text
        until = time.time()
        data = await asyncio.to_thread(collect_digest, home, until=until)
        write_cursor(home, until, kind="manual")
        text = render_digest_text(data)
        if await self._send_telegram_command_card(
                event, title="Digest", html=render_digest_html(data), text=text):
            return None
        return text
