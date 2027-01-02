"""Task-end line settings screen for the Telegram personal settings UI.

The Beta row on the settings home card opens this dedicated screen
(owner-only, same shape as Digest/Dream): the on/off switch plus the
verdict-clause transport choice, named plainly — ``LLM call`` makes one
extra auxiliary model call per qualifying turn; ``Offline (Drain3)``
makes no model call and mines the clause from the counted facts and
the final reply with the offline Drain template miner
(``agent/log_summarizer.py``). The counted facts (time, edits,
commands, messages, turn, tokens) are code accounting either way.
"""
from __future__ import annotations

import logging
from html import escape
from typing import Any

from plugins.platforms.telegram.mtproto_rich import inline_markup, rich_button

logger = logging.getLogger(__name__)

_TRANSPORT_LABELS = {"llm": "LLM call", "offline": "Offline (Drain3)"}


class TaskEndLineSettingsMixin:
    """Task-end line screen methods for ``TelegramPersonalSettingsUI``."""

    async def _open_task_end_line(self, state: dict[str, Any], source: Any) -> None:
        if not state.get("is_owner"):
            await self._render_home(
                state, note="Only the profile owner can change the task-end line.")
            return
        self._cancel_pending(state, source)
        if state.get("control_action") != "task-end-line":
            self._push_control_frame(source, state)
        await self._show_task_end_line(state)

    async def _show_task_end_line(self, state: dict[str, Any], note: str = "") -> None:
        state["control_action"] = "task-end-line"
        state["control_page"] = 0
        enabled = self._task_end_line_enabled(state["home"])
        transport = self._task_end_line_transport(state["home"])
        badge = rich_button("● Enabled" if enabled else "Disabled",
                            kind="disabled",
                            style="success" if enabled else "danger")
        lines = [
            f"<h1>Task-end line {badge}</h1>",
            "<p>One factual line at the end of a working turn: verdict, "
            "time, edits, commands, messages, turn, tokens. The counted "
            "facts are code accounting, no model involved.</p>",
            f"<p>Verdict transport: <b>{escape(_TRANSPORT_LABELS[transport])}</b></p>",
            "<p><b>LLM call</b> — one extra auxiliary model call per "
            "qualifying turn writes the verdict clause.</p>",
            "<p><b>Offline (Drain3)</b> — no model call. The clause is "
            "mined offline from the counted facts and the final reply; "
            "it is a template of what the reply said, not a semantic "
            "judgement.</p>",
        ]
        if note:
            lines.append(f"<p>{escape(note)}</p>")
        action = lambda value: f"ps:{state['id']}:{value}"
        rows = [
            [("Disable" if enabled else "Enable",
              action("task-end-line-disable" if enabled else "task-end-line-enable"),
              "danger" if enabled else "success")],
            [("LLM call" + (" ✓" if transport == "llm" else ""),
              action("task-end-line-transport:llm"),
              "success" if transport == "llm" else None),
             ("Offline (Drain3)" + (" ✓" if transport == "offline" else ""),
              action("task-end-line-transport:offline"),
              "success" if transport == "offline" else None)],
            [("‹ Back", action("home"), "primary"),
             ("Close", action("close"), "danger")],
        ]
        await self._edit(state, "".join(lines), inline_markup(rows))

    async def _set_task_end_line_from_screen(
            self, state: dict[str, Any], enabled: bool) -> None:
        if not state.get("is_owner"):
            await self._render_home(
                state, note="Only the profile owner can change the task-end line.")
            return
        self._set_task_end_line(state["home"], enabled)
        await self._show_task_end_line(
            state, f"Task-end line {'enabled' if enabled else 'disabled'} "
                   "for this profile.")

    async def _set_task_end_transport_from_screen(
            self, state: dict[str, Any], transport: str) -> None:
        if not state.get("is_owner"):
            await self._render_home(
                state, note="Only the profile owner can change the task-end line.")
            return
        if transport not in _TRANSPORT_LABELS:
            await self._show_task_end_line(state, "Unknown transport.")
            return
        self._set_task_end_line_transport(state["home"], transport)
        await self._show_task_end_line(
            state, f"Verdict transport: {_TRANSPORT_LABELS[transport]}.")
