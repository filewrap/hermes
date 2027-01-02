"""Gateway slash command for the Two-Brain Debate (V3 item 8): ``/debate``.

``/debate <topic>`` starts a debate between the pinned For/Against models
(Settings → Debate (Beta) on Telegram chooses them, provider first then
model). The live rich card lands in the same chat and is edited after every
speech; the run itself is a background task so the chat stays usable while
the fighters argue. Rounds run on the auxiliary direct caller only — see
:mod:`gateway.debate` for the requester rule.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from gateway.platforms.event import MessageEvent

logger = logging.getLogger(__name__)

_USAGE = (
    "Usage: /debate <topic>\n"
    "Two pinned models argue the topic — For and Against — and a judge gives "
    "the verdict. Choose the fighting models in Settings → Debate (Beta): "
    "Modify For / Modify Against, provider first, then model."
)


class GatewayDebateCommandsMixin:
    """``/debate <topic>`` with a live card edited per round."""

    async def _handle_debate_command(self, event: MessageEvent) -> str | None:
        from gateway.debate import (
            DebateState, debate_settings, render_debate_html,
            render_debate_text, resolve_judge_route, run_debate, unset_message,
        )

        topic = event.get_command_args().strip()
        if not topic:
            if await self._send_telegram_command_card(
                    event, title="Two-Brain Debate", text=_USAGE):
                return None
            return _USAGE
        home = Path(self._resolve_profile_home_for_source(event.source))
        settings = debate_settings(home)
        if not settings.ready:
            text = unset_message(settings)
            if await self._send_telegram_command_card(
                    event, title="Two-Brain Debate", text=text):
                return None
            return text

        initial = DebateState(topic=topic, settings=settings,
                              judge_route=resolve_judge_route(home, settings))
        sent, message_id = await self._send_telegram_command_card_with_id(
            event, title="Two-Brain Debate", html=render_debate_html(initial),
            text=render_debate_text(initial))

        async def _on_update(state) -> None:
            if sent and message_id:
                await self._edit_telegram_command_card(
                    event, message_id=message_id, title="Two-Brain Debate",
                    html=render_debate_html(state))
            elif state.status in ("complete", "failed"):
                # No live card on this surface: the final text is the record.
                await self._send_debate_final(event, render_debate_text(state))

        async def _run() -> None:
            try:
                from gateway.run import _async_profile_runtime_scope

                async with _async_profile_runtime_scope(home):
                    await run_debate(topic, settings, home=home,
                                     on_update=_on_update)
            except Exception:
                logger.exception("Debate run failed")
                if sent and message_id:
                    failed = DebateState(
                        topic=topic, settings=settings, status="failed",
                        judge_route=initial.judge_route,
                        note="The debate stopped on an internal error; "
                             "nothing was saved.")
                    await self._edit_telegram_command_card(
                        event, message_id=message_id, title="Two-Brain Debate",
                        html=render_debate_html(failed))

        task = asyncio.create_task(_run())
        tasks = getattr(self, "_debate_tasks", None)
        if tasks is None:
            tasks = self._debate_tasks = set()
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return None

    async def _send_debate_final(self, event: MessageEvent, text: str) -> None:
        """Plain final message for surfaces without a live rich card."""
        source = getattr(event, "source", None)
        if source is None:
            return
        try:
            adapter = self._delivery_adapter_for(source)
            await adapter.send(str(source.chat_id), text,
                               metadata=self._thread_metadata_for_source(source))
        except Exception:
            logger.debug("Debate final send failed", exc_info=True)
