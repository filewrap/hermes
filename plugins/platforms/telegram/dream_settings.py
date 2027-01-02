"""Dream Mode settings screen for the Telegram personal settings UI (V3 item 7).

The Beta row on the settings home card opens this screen: tiny
description, highlighted Enabled badge when on, full explanation in
collapsibles below, Enable/Disable + Edit time + View lessons in one
row, Back + Close in the second. Default off; the configured time is
kept across enable/disable. Edit time opens the shared time picker.
Saving syncs the cron job through :func:`gateway.dream.sync_dream_job`.
Lessons are readable and deletable here, and live in a plain file
(``dream/lessons.md``) the owner can also read or delete directly.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any

from plugins.platforms.telegram.mtproto_rich import inline_markup, rich_button
from plugins.platforms.telegram.time_picker import (
    DREAM_PRESETS, format_clock_time, parse_time_input, time_picker_rows)

logger = logging.getLogger(__name__)


class DreamSettingsMixin:
    """Dream screen methods for ``TelegramPersonalSettingsUI`` (duck-typed host)."""

    @staticmethod
    def _dream_settings(home: str):
        from gateway.dream import dream_settings

        return dream_settings(home)

    def _dream_origin(self, state: dict[str, Any]) -> dict:
        return {
            "platform": "telegram",
            "chat_id": str(state.get("chat_id") or state.get("user_id") or ""),
            "chat_name": None,
            "thread_id": None,
            "user_id": str(state.get("user_id") or ""),
            "scope_id": None,
        }

    async def _sync_dream_job(self, state: dict[str, Any]) -> None:
        from gateway.dream import sync_dream_job

        await asyncio.to_thread(
            sync_dream_job, state["home"], origin=self._dream_origin(state))

    def _dream_owner_only(self, state: dict[str, Any]) -> bool:
        return bool(state.get("is_owner"))

    async def _open_dream(self, state: dict[str, Any], source: Any) -> None:
        if not self._dream_owner_only(state):
            await self._render_home(state, note="Only the profile owner can change Dream Mode.")
            return
        # Opening (including Cancel/Back from Enter time or the picker)
        # ends any pending time entry: a later message must not be
        # swallowed as a time after the owner cancelled.
        self._cancel_pending(state, source)
        if state.get("control_action") != "dream":
            self._push_control_frame(source, state)
        await self._show_dream(state)

    async def _show_dream(self, state: dict[str, Any], note: str = "") -> None:
        from gateway.dream import read_state

        state["control_action"] = "dream"
        state["control_page"] = 0
        enabled, configured = self._dream_settings(state["home"])
        badge = rich_button("● Enabled" if enabled else "Disabled",
                            kind="disabled",
                            style="success" if enabled else "danger")
        lines = [
            f"<h1>Dream Mode {badge}</h1>",
            "<p>Nightly lessons from the day's finished work.</p>",
            f"<p>Time: <b>{escape(format_clock_time(configured))}</b> nightly"
            + ("." if enabled else ". Off; enable it to run at this time.")
            + "</p>",
        ]
        dream_state = read_state(state["home"])
        if dream_state.get("last_run_at"):
            stamp = datetime.fromtimestamp(
                float(dream_state["last_run_at"])).strftime("%Y-%m-%d %H:%M")
            lines.append(
                f"<p>Last run: {escape(stamp)} "
                f"({escape(str(dream_state.get('last_outcome') or 'unknown'))}, "
                f"{int(dream_state.get('last_tasks') or 0)} task(s), "
                f"{int(dream_state.get('last_sessions') or 0)} session(s)).</p>")
        if note:
            lines.append(f"<p>{escape(note)}</p>")
        lines.append(
            "<details><summary>How it works</summary>"
            "<p>Once a night, Hermes re-reads the day's finished work — "
            "completed kanban tasks and sessions that did tool work — and "
            "looks for lessons across tasks: repeated patterns, "
            "corrections, what worked and what to avoid. Lessons are "
            "saved to <b>dream/lessons.md</b>, and memory or skill "
            "updates go through the same background-review limits as "
            "normal learning. No code is edited and nothing is fixed "
            "unattended. A night with no finished work is skipped "
            "silently, with no model call. A short report arrives in "
            "this DM after each run.</p></details>"
            "<details><summary>Limits</summary>"
            "<p>Caps per night: 24 review steps, 15 minutes. There is "
            "no Dream token cap of its own; the background-review "
            "input-token budget still applies (your configured "
            "auxiliary.background_review.max_input_tokens, or the "
            "context-derived default). Lessons stay readable and "
            "deletable below.</p></details>")
        action = lambda value: f"ps:{state['id']}:{value}"
        toggle = (("Disable", action("dream-disable"), "danger") if enabled
                  else ("Enable", action("dream-enable"), "success"))
        rows = [
            [toggle, ("Edit time", action("dream-edit-time"), "primary"),
             ("View lessons", action("dream-lessons"), None)],
            [("‹ Back", action("home"), "primary"),
             ("Close", action("close"), "danger")],
        ]
        await self._edit(state, "".join(lines), inline_markup(rows))

    async def _set_dream_enabled(self, state: dict[str, Any], enabled: bool) -> None:
        if not self._dream_owner_only(state):
            await self._render_home(state, note="Only the profile owner can change Dream Mode.")
            return
        from gateway.dream import set_dream_enabled

        _enabled, configured = await asyncio.to_thread(
            set_dream_enabled, state["home"], enabled)
        await self._sync_dream_job(state)
        await self._show_dream(
            state,
            f"Dream Mode on, nightly at {format_clock_time(configured)}."
            if enabled else
            "Dream Mode disabled. The nightly job was removed; lessons are kept.")

    async def _edit_dream_time(self, state: dict[str, Any], source: Any) -> None:
        """Open the shared time picker: preset buttons plus Enter time."""
        if not self._dream_owner_only(state):
            await self._render_home(state, note="Only the profile owner can change Dream Mode.")
            return
        self._push_control_frame(source, state)
        _enabled, configured = self._dream_settings(state["home"])
        text = ("<h1>Dream Mode time</h1><p>Pick a time, or enter one.</p>"
                f"<p>Now: <b>{escape(format_clock_time(configured))}</b> nightly.</p>")
        rows = time_picker_rows(
            f"ps:{state['id']}:dream", DREAM_PRESETS, configured,
            back_action=f"ps:{state['id']}:dream",
            close_action=f"ps:{state['id']}:close")
        await self._edit(state, text, inline_markup(rows))

    async def _enter_dream_time(self, state: dict[str, Any], source: Any) -> None:
        if not self._dream_owner_only(state):
            await self._render_home(state, note="Only the profile owner can change Dream Mode.")
            return
        state["pending_mode"] = "dream-time"
        self._pending[self._pending_key(Path(state["home"]), source)] = {
            "state_id": state["id"], "mode": "dream-time"}
        text = ("# Dream Mode time\n\n"
                "*Send a time, for example 11pm, 3:00 AM, 03:00, or nightly 11. "
                "Send `/cancel` to keep the current setting.*")
        await self._edit(state, text, inline_markup(
            [[("Cancel", f"ps:{state['id']}:dream", "danger")]]))

    async def _set_dream_preset(self, state: dict[str, Any], value: str,
                                source: Any = None) -> None:
        if not self._dream_owner_only(state):
            await self._render_home(state, note="Only the profile owner can change Dream Mode.")
            return
        from gateway.dream import set_dream_time

        configured = parse_time_input(value)
        if configured is None:
            await self._show_dream(state, "That is not a valid time.")
            return
        await asyncio.to_thread(set_dream_time, state["home"], configured)
        await self._sync_dream_job(state)
        if source is not None:
            self._cancel_pending(state, source)
        enabled, _time = self._dream_settings(state["home"])
        await self._show_dream(
            state,
            f"Dream Mode time set to {format_clock_time(configured)} nightly."
            + ("" if enabled else " Dream Mode is still off; enable it to run."))

    async def _save_dream_time(self, state: dict[str, Any], source: Any,
                               text: str) -> bool:
        """Consume the owner's time reply; True when handled."""
        from gateway.dream import set_dream_time

        configured = parse_time_input(text)
        if configured is None:
            await self._edit(
                state,
                "# Dream Mode time\n\n*That is not a valid time. Send a "
                "time like 11pm, 3:00 AM, or 03:00, or `/cancel`.*",
                inline_markup([[("Cancel", f"ps:{state['id']}:dream", "danger")]]))
            return True
        await asyncio.to_thread(set_dream_time, state["home"], configured)
        await self._sync_dream_job(state)
        self._cancel_pending(state, source)
        enabled, _time = self._dream_settings(state["home"])
        await self._show_dream(
            state,
            f"Dream Mode time set to {format_clock_time(configured)} nightly."
            + ("" if enabled else " Dream Mode is still off; enable it to run."))
        return True

    async def _show_dream_lessons(self, state: dict[str, Any], note: str = "") -> None:
        if not self._dream_owner_only(state):
            await self._render_home(state, note="Only the profile owner can change Dream Mode.")
            return
        from gateway.dream import read_lessons

        state["control_action"] = "dream"
        lessons = await asyncio.to_thread(read_lessons, state["home"])
        badge = rich_button("Lessons", kind="disabled", style="primary")
        lines = [f"<h1>Dream Mode {badge}</h1>"]
        if note:
            lines.append(f"<p>{escape(note)}</p>")
        if lessons.strip():
            lines.append("<p>Latest lessons from <b>dream/lessons.md</b>:</p>")
            lines.extend(f"<p>{escape(line)}</p>"
                         for line in lessons.strip().splitlines() if line.strip())
        else:
            lines.append("<p>No lessons yet. They appear here after the "
                         "first nightly run with finished work.</p>")
        action = lambda value: f"ps:{state['id']}:{value}"
        rows = []
        if lessons.strip():
            rows.append([("Delete lessons", action("dream-lessons-delete"), "danger")])
        rows.append([("‹ Back", action("dream"), "primary"),
                     ("Close", action("close"), "danger")])
        await self._edit(state, "".join(lines), inline_markup(rows))

    async def _confirm_delete_dream_lessons(self, state: dict[str, Any]) -> None:
        if not self._dream_owner_only(state):
            await self._render_home(state, note="Only the profile owner can change Dream Mode.")
            return
        badge = rich_button("Delete", kind="disabled", style="danger")
        body = (f"<h1>Dream Mode {badge}</h1>"
                "<p>Delete <b>dream/lessons.md</b> permanently? "
                "Memory and skill updates already saved are not undone.</p>")
        action = lambda value: f"ps:{state['id']}:{value}"
        await self._edit(state, body, inline_markup([
            [("Delete permanently", action("dream-lessons-delete-confirm"), "danger")],
            [("Cancel", action("dream-lessons"), "primary")],
            [("Close", action("close"), "danger")],
        ]))

    async def _delete_dream_lessons(self, state: dict[str, Any]) -> None:
        if not self._dream_owner_only(state):
            await self._render_home(state, note="Only the profile owner can change Dream Mode.")
            return
        from gateway.dream import delete_lessons

        deleted = await asyncio.to_thread(delete_lessons, state["home"])
        await self._show_dream_lessons(
            state, "Lessons deleted." if deleted else "There were no lessons to delete.")
