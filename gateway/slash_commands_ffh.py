"""Time-travel sessions: ``/ffh`` fork-from-here and reply-address routing (V3 item 9).

Replying to a message with ``/ffh [text]`` forks that message's session from
that exact message, in the same chat: the main session and the fork then live
side by side. After that a reply is an address — replying to a main-session
message routes to main, replying to a fork message routes to the fork, by
saved platform message id (both sides: the owner's messages and Hermes' sent
messages are recorded from now on). Plain messages follow the chat's
active-session pointer in DM; in a group plain messages stay on main and only
a reply or a command reaches a fork. ``/ffh`` itself works in group and DM
alike — it is profile/session related, never DM-only.

State transitions (per chat lane, persisted in ``gateway.ffh`` state):

- no forks -> ``/ffh`` reply: fork created, main = the replied session,
  active = fork, chat binding switches to the fork, the ``[text]`` (if any)
  runs as the fork's first turn.
- reply to main message: binding + active move to main.
- reply to fork message: binding + active move to that fork.
- plain DM message: binding moves to active when they differ.
- plain group message: binding moves to main when they differ.
- Switch button / ``/ffh switch <id>`` / ``/resume``: binding + active move
  to the chosen session.
- reply to a deleted fork's message: no route switch; the quoted pair is
  injected into the active session's turn instead of a refusal.
- deleting the parent leaves the fork standing (its history was copied at
  fork time); deleting a fork leaves main and sibling forks standing.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from datetime import datetime
from typing import Any, Optional

from gateway.config import Platform
from gateway.ffh import fork_label, load_state, record_address, save_state
from gateway.platforms.event import MessageEvent
from gateway.run_topics import TopicLinkedElsewhere
from gateway.session import SessionSource
from gateway.session_transcript import TranscriptReadError

logger = logging.getLogger("gateway.run")

# Commands whose own target decides the session; reply routing must not move
# the binding out from under them. /ffh reads the reply itself.
_FFH_ROUTE_EXEMPT_COMMANDS = frozenset({"ffh", "new", "clear", "reset", "resume", "sessions", "start"})


def _is_telegram(source: Any) -> bool:
    return getattr(source, "platform", None) == Platform.TELEGRAM


def _is_dm(source: Any) -> bool:
    return str(getattr(source, "chat_type", "") or "") in {"dm", "direct", "private"}


class GatewayFfhCommandsMixin:
    """``/ffh`` plus the reply-address routing every Telegram turn passes."""

    # ------------------------------------------------------------------ state

    def _ffh_load(self, source: SessionSource):
        store = self.persistence
        return store, load_state(store, source)

    async def _ffh_bound_session_id(self, source: SessionSource) -> Optional[str]:
        entry = await self.async_session_store.get_or_create_session(source)
        return entry.session_id if entry else None

    # ------------------------------------------------------------- addressing

    async def _ffh_locate_message(self, source: SessionSource, state: dict,
                                  message_id: str) -> tuple[Optional[str], Optional[list], Optional[int]]:
        """``(session_id, history, index)`` for a platform message id in this chat.

        The address index answers first; the transcript fallback (the row's own
        ``platform_message_id``) covers messages from before the index existed,
        searching the chat's known sessions: bound, main, active, then forks.
        History/index come back only when the transcript was read.
        """
        addressed = state["addresses"].get(str(message_id))
        candidates: list[str] = []
        bound = await self._ffh_bound_session_id(source)
        for sid in (addressed, bound, state.get("main"), state.get("active"),
                    *state["forks"].keys()):
            if sid and sid not in candidates:
                candidates.append(sid)
        for sid in candidates:
            try:
                history = await self.async_session_store.load_transcript(sid)
            except TranscriptReadError:
                continue
            for index, msg in enumerate(history):
                if str(msg.get("message_id") or "") == str(message_id):
                    return sid, history, index
            if sid == addressed:
                # Indexed but not in the transcript (a card, a chunk, a deleted
                # session): the address still names its session.
                return sid, None, None
        return (addressed, None, None) if addressed else (None, None, None)

    async def _ffh_tip(self, store, session_id: Optional[str]) -> Optional[str]:
        """The live continuation of *session_id* (compression rotates the id;
        pointers and addresses must follow to the tip, never switch back to a
        retired segment)."""
        if not session_id or store is None:
            return session_id
        try:
            return await store.aio.lineage.tip(session_id) or session_id
        except Exception:
            logger.debug("ffh: lineage tip lookup failed", exc_info=True)
            return session_id

    async def _ffh_session_exists(self, session_id: str) -> bool:
        store = self.persistence
        if store is None or not session_id:
            return False
        try:
            return await store.aio.sessions.get(session_id) is not None
        except Exception:
            logger.debug("ffh: session existence check failed", exc_info=True)
            return False

    # -------------------------------------------------------------- switching

    async def _ffh_switch_binding(self, source: SessionSource, session_key: str,
                                  target_id: str, *, reason: str) -> bool:
        """Point the chat lane at *target_id* (the /resume switch core, minus
        the conversation-boundary clear: hopping between main and fork is one
        conversation in two sessions, so chat-scoped overrides stay)."""
        current = await self.async_session_store.get_or_create_session(source)
        if current is None:
            return False
        if current.session_id == target_id:
            return True
        if await self._telegram_topic_switch_conflict(source, target_id) is not None:
            return False
        from approval import preapproved
        carried = preapproved.held(session_key)
        with self._telegram_topic_publication(source):
            new_entry = await self.async_session_store.switch_session(session_key, target_id)
            if not new_entry:
                return False
            try:
                await self._follow_telegram_topic_switch(
                    source, new_entry, reason=reason, departed=current)
            except TopicLinkedElsewhere:
                return False
        self._clear_session_boundary_security_state(session_key)
        preapproved.resume(session_key, carried)
        self._evict_cached_agent(session_key)
        return True

    async def _ffh_activate(self, source: SessionSource, session_key: str, store, state: dict,
                            target_id: str, *, reason: str) -> bool:
        """Switch the binding to *target_id* and make it the active pointer."""
        if not await self._ffh_switch_binding(source, session_key, target_id, reason=reason):
            return False
        if state.get("active") != target_id:
            state["active"] = target_id
            save_state(store, source, state)
        return True

    # --------------------------------------------------------- inbound routing

    async def _ffh_route_inbound(self, event: MessageEvent, source: SessionSource,
                                 session_key: str) -> None:
        """Route one admitted Telegram message before the busy/idle split.

        Reply = address. Plain DM follows the active pointer; plain group
        stays on main. When a turn is already running and this message
        addresses the other session, it queues for that session instead of
        steering/interrupting the running one (``event._ffh_queue_only``).
        Never raises: a routing failure leaves today's behaviour untouched.
        """
        if not _is_telegram(source) or getattr(event, "internal", False):
            return
        command = event.get_command()
        if command and command.lower() in _FFH_ROUTE_EXEMPT_COMMANDS:
            return
        try:
            async with self._async_profile_scope_for_source(source):
                await self._ffh_route_inbound_scoped(event, source, session_key)
        except Exception:
            logger.warning("ffh: inbound routing failed; keeping bound session", exc_info=True)

    async def _ffh_route_inbound_scoped(self, event, source, session_key) -> None:
        store, state = self._ffh_load(source)
        if store is None:
            return
        bound = await self._ffh_bound_session_id(source)
        if not bound:
            return
        # First sight of this lane: the bound session is main and active.
        changed = False
        if not state.get("main"):
            state["main"] = bound
            changed = True
        if not state.get("active"):
            state["active"] = bound
            changed = True
        # Compression rotated a pointer's session: follow to the live tip.
        for pointer in ("main", "active"):
            tip = await self._ffh_tip(store, state.get(pointer))
            if tip and tip != state.get(pointer):
                state[pointer] = tip
                changed = True
        target: Optional[str] = None
        reply_to = str(getattr(event, "reply_to_message_id", "") or "")
        if reply_to:
            addressed, _history, _index = await self._ffh_locate_message(source, state, reply_to)
            addressed = await self._ffh_tip(store, addressed)
            if addressed and addressed != bound:
                if await self._ffh_session_exists(addressed):
                    target = addressed
                else:
                    # Deleted fork: stay on the active session and inject the
                    # quoted pair into its turn — never a refusal.
                    target = state.get("active") if _is_dm(source) else state.get("main")
                    self._ffh_inject_deleted_quote(event, addressed)
                    if addressed not in state["deleted"]:
                        state["deleted"].append(addressed)
                        changed = True
            elif addressed:
                target = addressed
        if target is None and not reply_to:
            target = state.get("active") if _is_dm(source) else state.get("main")
        # The owner's own message id addresses whichever session it lands in.
        landed = target or bound
        if record_address(state, getattr(event, "message_id", None), landed):
            changed = True
        if changed:
            save_state(store, source, state)
        if not target or target == bound:
            return
        if not await self._ffh_session_exists(target):
            return
        if self._is_session_running(session_key):
            if event.get_command():
                # A command mid-turn keeps today's busy dispatch on the bound
                # session; only plain turns queue for the addressed session.
                return
            # The other session's turn is running on this lane: queue behind
            # it; routing re-runs when the queued event drains.
            event._ffh_queue_only = True
            return
        await self._ffh_activate(source, session_key, store, state, target, reason="ffh-reply")

    @staticmethod
    def _ffh_inject_deleted_quote(event: MessageEvent, deleted_session_id: str) -> None:
        """Carry the deleted fork's quoted pair into the active turn. The reply
        context injection already quotes ``reply_to_text``; this adds the
        provenance line so the model knows the fork itself is gone."""
        quoted = str(getattr(event, "quoted_text", "") or getattr(event, "reply_to_text", "") or "").strip()
        note = ("[The fork session this message belonged to was deleted. "
                "The quoted message above is kept here as context.]")
        if quoted and quoted not in (event.text or ""):
            event.text = f"{event.text}\n\n[Quoted from the deleted fork: \"{quoted}\"]\n{note}"
        else:
            event.text = f"{event.text}\n\n{note}"
        logger.info("ffh: reply to deleted fork %s injected into active session", deleted_session_id)

    # ------------------------------------------------------ outbound recording

    async def _ffh_record_outbound(self, event: MessageEvent, session_key: str,
                                   message_ids: list) -> None:
        """Record Hermes' sent Telegram message ids against the session that
        produced them, so a reply to Hermes' own message routes back to it.
        Called by the adapter delivery path with every delivered id."""
        source = getattr(event, "source", None)
        ids = [str(mid) for mid in (message_ids or []) if str(mid or "").strip()]
        if source is None or not ids or not _is_telegram(source):
            return
        try:
            async with self._async_profile_scope_for_source(source):
                store, state = self._ffh_load(source)
                if store is None:
                    return
                bound = self.session_store.peek_session_id(session_key)
                if not bound:
                    return
                changed = False
                for mid in ids:
                    changed = record_address(state, mid, bound) or changed
                if changed:
                    save_state(store, source, state)
                await self._ffh_stamp_outbound_row(store, bound, ids[-1])
        except Exception:
            logger.debug("ffh: outbound recording failed", exc_info=True)

    async def _ffh_stamp_outbound_row(self, store, session_id: str, platform_message_id: str) -> None:
        """Persist the sent id on the session's latest assistant row too
        (``platform_message_id``), so the transcript itself carries the address
        and not only the ffh index. Best-effort."""
        stamp = getattr(store.messages, "stamp_platform_message_id", None)
        if not callable(stamp):
            return
        try:
            await asyncio.to_thread(stamp, session_id, platform_message_id)
        except Exception:
            logger.debug("ffh: outbound row stamp failed", exc_info=True)

    # ------------------------------------------------------------ fork parent

    async def _ffh_fork_parent(self, source: SessionSource, session_id: Optional[str]) -> Optional[str]:
        """The parent session id when *session_id* is a fork, else None.

        Walks up through compression segments to the fork root: the ffh record
        names it, and the session row's ``_branched_from`` marker covers forks
        made by /branch. A deleted parent still names the fork — the badge
        survives the parent.
        """
        if not session_id or not _is_telegram(source):
            return None
        store, state = self._ffh_load(source)
        seen: set[str] = set()
        current: Optional[str] = session_id
        while current and current not in seen and len(seen) < 16:
            seen.add(current)
            info = state["forks"].get(current)
            if info and info.get("parent"):
                return info["parent"]
            if store is None:
                return None
            try:
                record = await store.aio.sessions.get(current)
            except Exception:
                logger.debug("ffh: fork parent lookup failed", exc_info=True)
                return None
            if record is None:
                return None
            branched_from = getattr(record, "branched_from", None)
            if branched_from:
                return str(branched_from)
            current = str(getattr(record, "parent_session_id", "") or "") or None
        return None

    # ---------------------------------------------------------------- /ffh

    async def _handle_ffh_command(self, event: MessageEvent) -> str | None:
        """Plain-handler form (busy/idle tables, non-canonical dispatch): the
        fork/switch still happens; a prompt text is answered with the fork
        confirmation instead of running as a turn."""
        handled, result = await self._ffh_dispatch(event, event.source,
                                                     self._session_key_for_source(event.source))
        if handled:
            return result
        return ("Fork created and active. Send your next message to continue in the fork, "
                "or reply to a main-session message to return to main.")

    async def _ffh_dispatch(self, event: MessageEvent, source: SessionSource,
                            session_key: str) -> tuple[bool, Optional[str]]:
        """``(handled, reply)``; ``(False, None)`` rewrites ``event.text`` to
        the fork prompt and falls through to the agent turn in the fork."""
        if not _is_telegram(source):
            return True, "/ffh works on Telegram, where a reply addresses a session."
        args = (event.get_command_args() or "").strip()
        first, _, rest = args.partition(" ")
        if first.lower() == "switch":
            return True, await self._ffh_switch_command(event, source, session_key, rest.strip())
        if first.lower() in {"help", "-h", "--help"}:
            return True, self._ffh_help_text()
        return await self._ffh_fork_command(event, source, session_key, args)

    @staticmethod
    def _ffh_help_text() -> str:
        return (
            "Fork from here: reply to any message in this chat with /ffh and your "
            "new text. The session forks from that exact message, in this chat; "
            "main and fork then run side by side.\n"
            "- Reply to a main-session message to talk to main.\n"
            "- Reply to a fork message to talk to the fork.\n"
            "- Plain messages follow the active session in DM; in a group they "
            "stay on main.\n"
            "- Switch any time with the Switch buttons, /sessions, /resume, or "
            "/ffh switch <session id>."
        )

    async def _ffh_switch_command(self, event, source, session_key, target_id: str) -> str | None:
        if not target_id:
            return "Usage: /ffh switch <session id> — or pick Switch in /sessions."
        store, state = self._ffh_load(source)
        if store is None:
            return self._session_db_unavailable_reply()
        denied = await self._resume_access_denied_reply(
            source, target_id, target_id, allow_all=False, allow_cross_room=False)
        if denied is not None:
            return denied
        if not await self._ffh_activate(source, session_key, store, state, target_id,
                                         reason="ffh-switch"):
            return "Could not switch to that session in this chat."
        label = (state["forks"].get(target_id) or {}).get("label") or ""
        kind = f"fork {label}".strip() if target_id in state["forks"] else (
            "main session" if target_id == state.get("main") else "session")
        text = f"Active session: {kind} ({target_id}). Plain messages now go there" + (
            "." if _is_dm(source) else " when you reply to its messages; plain group messages stay on main.")
        buttons = self._ffh_switch_buttons(state, target_id)
        if await self._send_telegram_command_card(
                event, title="Session switched", text=text, buttons=buttons,
                copies=(("Copy session id", target_id),)):
            return None
        return text

    def _ffh_switch_buttons(self, state: dict, active_id: str) -> tuple[tuple[str, str], ...]:
        """Switch buttons for the other side(s): main plus each live fork."""
        buttons: list[tuple[str, str]] = []
        main_id = state.get("main")
        if main_id and main_id != active_id:
            buttons.append(("Switch to main", f"hm:ffh:switch:{main_id}"))
        for sid, info in state["forks"].items():
            if sid != active_id and sid not in state["deleted"]:
                label = info.get("label") or sid
                buttons.append((f"Switch to fork {label}", f"hm:ffh:switch:{sid}"))
        return tuple(buttons[:6])

    async def _ffh_fork_command(self, event, source, session_key, prompt: str) -> tuple[bool, Optional[str]]:
        store, state = self._ffh_load(source)
        if store is None:
            return True, self._session_db_unavailable_reply()
        reply_to = str(getattr(event, "reply_to_message_id", "") or "")
        if not reply_to:
            return True, ("Reply to the message you want to fork from, with /ffh and your new "
                          "text. The fork starts from that exact message, in this chat.")
        parent_id, history, index = await self._ffh_locate_message(source, state, reply_to)
        if not parent_id or history is None or index is None:
            return True, ("That message is not part of a session in this chat, so there is "
                          "nothing to fork from. Reply to a message from the main or a fork "
                          "session.")
        if not await self._ffh_session_exists(parent_id):
            return True, ("That session was deleted, so it cannot be forked. Reply to it "
                          "without /ffh and the quoted message joins the active session.")
        denied = await self._resume_access_denied_reply(
            source, parent_id, parent_id, allow_all=False, allow_cross_room=False)
        if denied is not None:
            return True, denied
        replied = history[index]
        # Through-message copy: an assistant message is included; a user
        # message is the fork point itself, so the copy stops before it and
        # the prompt (or the original text, when no prompt was given) is
        # asked again in the fork.
        through = index + 1 if replied.get("role") != "user" else index
        copied = history[:through]
        turn_index = sum(1 for msg in history[:index + 1] if msg.get("role") == "user")
        label = fork_label(state, parent_id, turn_index)
        fork_id = await self._ffh_create_fork(
            event, source, session_key, store, state,
            parent_id=parent_id, copied=copied, label=label)
        if fork_id is None:
            return True, "Could not create the fork session."
        run_prompt = prompt or (str(replied.get("content") or "").strip()
                                if replied.get("role") == "user" else "")
        if run_prompt:
            event.text = run_prompt
            # The fork answer replies to the /ffh message itself, in the fork.
            return False, None
        text = (f"Fork {label} created from that message and is now active. "
                f"Reply to a fork message to talk to the fork; reply to a main-session "
                f"message to return to main.")
        sent, card_id = await self._send_telegram_command_card_with_id(
            event, title=f"Fork {label}", text=text,
            buttons=self._ffh_switch_buttons(state, fork_id),
            copies=(("Copy fork session id", fork_id), ("Copy parent session id", parent_id)))
        if card_id:
            record_address(state, card_id, fork_id)
            save_state(store, source, state)
        return True, None if sent else text

    async def _ffh_create_fork(self, event, source, session_key, store, state, *,
                               parent_id: str, copied: list, label: str) -> Optional[str]:
        """Create the fork session, copy history through the fork point, record
        lineage, and switch the chat onto it. Main stays where it was."""
        from persistence.conversation.sessions import NewSession, SessionLineageKind

        from gateway.slash_commands_session import _branch_message

        current = await self.async_session_store.get_or_create_session(source)
        fork_id = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        origin = None
        with contextlib.suppress(Exception):
            import json as _json
            origin = _json.loads(_json.dumps((current.origin or source).to_dict()))
        parent = await store.aio.sessions.get(parent_id)
        parent_title = await store.aio.sessions.get_title(parent_id)
        title = f"{parent_title} ({label})" if parent_title else f"Fork {label}"
        try:
            await store.aio.sessions.create(NewSession(
                session_id=fork_id,
                source=source.platform.value if source.platform else "telegram",
                model=(self.config.get("model", {}) or {}).get("default")
                if isinstance(getattr(self, "config", None), dict) else None,
                parent_session_id=parent_id, lineage_kind=SessionLineageKind.BRANCH,
                user_id=source.user_id, session_key=session_key, chat_id=source.chat_id,
                chat_type=source.chat_type, thread_id=source.thread_id, origin=origin,
                display_name=current.display_name if current else None,
                system_prompt=(parent.system_prompt if parent else None) or None))
        except Exception:
            logger.error("ffh: fork session create failed", exc_info=True)
            return None
        if copied:
            from session_rules.recovery import without_projected_orphans
            with contextlib.suppress(Exception):
                # Copied rows keep no platform_message_id (_branch_message drops
                # it): the original messages keep addressing the parent.
                await store.aio.messages.append_batch(
                    fork_id, [_branch_message(msg) for msg in without_projected_orphans(copied)],
                    chunk_rows=500)
        with contextlib.suppress(Exception):
            await store.aio.sessions.set_title(fork_id, title)
        if not state.get("main"):
            state["main"] = parent_id
        state["forks"][fork_id] = {"parent": parent_id, "label": label}
        state["active"] = fork_id
        # The /ffh message itself addresses the fork.
        record_address(state, getattr(event, "message_id", None), fork_id)
        save_state(store, source, state)
        if not await self._ffh_switch_binding(source, session_key, fork_id, reason="ffh-fork"):
            logger.warning("ffh: fork %s created but the chat could not switch to it", fork_id)
            return None
        logger.info("ffh: fork %s (label %s) created from %s in chat %s",
                    fork_id, label, parent_id, source.chat_id)
        return fork_id

    # ------------------------------------------------------------- listings

    async def _ffh_enrich_listing_rows(self, source: SessionSource, rows: list[dict]) -> None:
        """Stamp fork lineage onto /sessions + /resume rows in place."""
        if not _is_telegram(source) or not rows:
            return
        try:
            _store, state = self._ffh_load(source)
            for row in rows:
                sid = str(row.get("id") or "")
                info = state["forks"].get(sid)
                if info:
                    row["ffh_parent"] = info.get("parent") or ""
                    row["ffh_label"] = info.get("label") or ""
                elif sid and sid == state.get("main"):
                    row["ffh_main"] = True
                elif sid and sid == state.get("active"):
                    row["ffh_active"] = True
        except Exception:
            logger.debug("ffh: listing enrichment failed", exc_info=True)

    def _ffh_note_resume_switch(self, source: SessionSource, target_id: str) -> None:
        """A /resume switch also moves the active pointer, so plain DM
        messages follow the session the owner just resumed."""
        if not _is_telegram(source):
            return
        try:
            store, state = self._ffh_load(source)
            if store is None:
                return
            if not state.get("main"):
                state["main"] = target_id
            state["active"] = target_id
            save_state(store, source, state)
        except Exception:
            logger.debug("ffh: resume pointer update failed", exc_info=True)

    def _ffh_note_new_session(self, source: SessionSource, session_id: str) -> None:
        """/new (or an in-place /branch) starts a fresh mainline: main and
        active move to it, so plain messages never switch back to the session
        the owner just left. Forks stay addressable by reply."""
        if not _is_telegram(source) or not session_id:
            return
        try:
            store, state = self._ffh_load(source)
            if store is None:
                return
            state["main"] = session_id
            state["active"] = session_id
            save_state(store, source, state)
        except Exception:
            logger.debug("ffh: new-session pointer update failed", exc_info=True)

    def _ffh_note_session_deleted(self, source: SessionSource, session_id: str) -> None:
        """Tombstone a deleted fork so replies to its messages inject the
        quoted pair; a deleted parent leaves forks and pointers repaired."""
        if not _is_telegram(source):
            return
        try:
            store, state = self._ffh_load(source)
            if store is None:
                return
            changed = False
            if session_id in state["forks"] and session_id not in state["deleted"]:
                state["deleted"].append(session_id)
                changed = True
            if state.get("active") == session_id:
                state["active"] = state.get("main")
                changed = True
            if changed:
                save_state(store, source, state)
        except Exception:
            logger.debug("ffh: delete tombstone failed", exc_info=True)


