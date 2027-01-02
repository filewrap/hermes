"""Gateway slash commands for saved memories: /memory (review + approval gate)
and /memories plus /memory all (list every saved memory).

The Telegram listing carries owner-only Modify/Remove buttons per entry
(V3 item 2): Remove asks confirmation first; Modify arms a pending edit the
owner's next plain message completes, and Cancel or any other command drops
it. Memory stays per profile (personal scope in an authorized DM, profile
scope elsewhere) — the listing token captures the exact store directory and
limits it showed, so a deferred tap re-opens that scope, never the ambient
one. The tap handler re-checks ownership before calling in here; the armed
state also binds to the arming user, so a group member's message can neither
complete nor cancel the owner's edit.

Split out of ``gateway/slash_commands.py`` (already over the 2,000-line ratchet);
bound onto ``GatewayRunner`` through ``GatewaySlashCommandsMixin``. Origin
internals are imported lazily inside the bodies to avoid the import cycle.
"""

from __future__ import annotations

import logging

from agent.i18n import t
from gateway.platforms.event import MessageEvent

logger = logging.getLogger(__name__)


class GatewayMemoriesCommandsMixin:
    """Review pending memory writes; list every saved memory in full."""

    async def _handle_memory_command(self, event: MessageEvent) -> str | None:
        """Handle /memory — review pending memory writes + toggle the approval gate. Entries are small
        enough to review inline, so the full flow works on every platform."""

        async def _reply(text: str) -> str | None:
            if await self._send_telegram_command_card(
                event, title="Memory", text=text):
                return None
            return text
        from gateway.slash_commands import _pending_card_lines  # facade seam (see root AGENTS.md)
        from hermes_cli.write_approval_commands import handle_pending_subcommand
        from tools import write_approval as wa
        from tools.memory_tool import load_on_disk_store
        args = event.get_command_args().strip().split()
        if args and args[0].lower() == "all":
            # /memory all is the /memories listing (rich collapsibles on Telegram).
            return await self._handle_memories_command(event)
        # Apply approved writes against a fresh on-disk store (the gateway has no long-lived agent;
        # the store persists to the same MEMORY/USER.md and honors the configured char limits).
        out = handle_pending_subcommand(
            wa.MEMORY, args, memory_store=load_on_disk_store(),
            set_mode_fn=self._write_approval_setter("memory", event))
        reply = out if out is not None else t("gateway.memory.unknown_subcommand")
        return await _reply(_pending_card_lines(wa.MEMORY, reply))

    def _memories_page_state(self) -> dict:
        """Short-lived listing-page tokens (pruned like the sessions tokens)."""
        import time

        state = getattr(self, "_memories_page_tokens", None)
        if state is None:
            state = {}
            self._memories_page_tokens = state
        now = time.monotonic()
        for token in [tok for tok, v in state.items() if now - v.get("created_at", 0) > 300]:
            del state[token]
        return state

    def _rich_memories_listing(self, rows, *, title: str = "Memories", store=None
                               ) -> tuple[str | None, tuple[tuple[str, str], ...]]:
        """Rich Telegram listing for *rows* (collapsibles, 10/page); ``None`` html when empty.

        Registers a short-lived page token so Prev/Next buttons can re-render the
        same listing without re-reading the store, and Modify/Remove taps can
        re-open the exact store scope (directory + limits + flags) the listing
        showed. The plain-text listing stays the fallback for non-Telegram
        surfaces.
        """
        from plugins.platforms.telegram.command_cards import memories_listing_html
        import secrets
        import time

        if not rows:
            return None, ()
        token = secrets.token_hex(4)
        state = {"rows": list(rows), "title": title, "created_at": time.monotonic()}
        if store is not None:
            state.update({
                "memory_dir": str(store._dir()),
                "memory_char_limit": store.memory_char_limit,
                "user_char_limit": store.user_char_limit,
                "memory_enabled": store.memory_enabled,
                "user_profile_enabled": store.user_profile_enabled,
            })
        self._memories_page_state()[token] = state
        html = memories_listing_html(list(rows), page=1, page_token=token, title=title)
        return html, ()

    async def _enrich_memory_provenance(self, rows) -> None:
        """Fill missing platform/chat on listing rows from the recorded session.

        Entries learned before provenance carried platform/chat still name
        their session; the session row holds the real platform (``source`` /
        ``origin_json``), chat id/type, and display name. Derivation is
        display-only (never written back) and best-effort: a session that is
        gone, or an entry with no record at all, keeps "not recorded"."""
        from tools.memory_tool import memory_provenance_display

        session_db = getattr(self, "_session_db", None)
        cache: dict[str, dict | None] = {}
        for row in rows:
            provenance = dict(row.get("provenance") or {})
            if provenance.get("platform") and (provenance.get("chat_name")
                                               or provenance.get("chat_id")):
                continue
            session_id = str(provenance.get("session_id") or "")
            if not session_id or session_db is None:
                continue
            if session_id not in cache:
                cache[session_id] = await self._memory_session_row(session_db, session_id)
            session = cache[session_id]
            if not session:
                continue
            origin = session.get("origin") if isinstance(session.get("origin"), dict) else {}
            derived = {
                "platform": origin.get("platform") or session.get("source"),
                "chat_id": origin.get("chat_id") or session.get("chat_id"),
                "chat_name": origin.get("chat_name") or session.get("display_name"),
                "chat_type": origin.get("chat_type") or session.get("chat_type"),
                "thread_id": origin.get("thread_id") or session.get("thread_id"),
            }
            for field, value in derived.items():
                if value and not provenance.get(field):
                    provenance[field] = str(value)
            row["provenance"] = provenance or None
            row["provenance_display"] = memory_provenance_display(
                provenance, row.get("observed_date"))

    @staticmethod
    async def _memory_session_row(session_db, session_id: str) -> dict | None:
        """One session row as a dict (async door first, sync fallback), or None."""
        import json

        try:
            record = await session_db.aio.sessions.get(session_id)
            row = record.as_session_row() if record is not None else None
        except Exception:  # health: allow BLE001 -- derivation is best-effort; a failed lookup means "not recorded"
            logger.debug("Memory provenance session lookup failed", exc_info=True)
            try:
                row = session_db.get_session(session_id)
            except Exception:  # health: allow BLE001 -- same best-effort derivation boundary
                logger.debug("Memory provenance session fallback failed", exc_info=True)
                return None
        if not isinstance(row, dict):
            return None
        origin = row.get("origin_json")
        if isinstance(origin, str) and origin:
            try:
                parsed = json.loads(origin)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                row = {**row, "origin": parsed}
        return row

    def render_memories_listing_page(self, token: str, page: int) -> tuple[str, tuple] | None:
        """Re-render a registered memories listing at *page* for a Prev/Next tap."""
        from plugins.platforms.telegram.command_cards import memories_listing_html

        entry = self._memories_page_state().get(str(token or ""))
        if entry is None:
            return None
        html = memories_listing_html(
            entry["rows"], page=page, page_token=str(token or ""),
            title=entry.get("title") or "Memories")
        return html, ()

    async def _handle_memories_command(self, event: MessageEvent) -> str | None:
        """Handle /memories — list every saved memory in full.

        Same store/scope as /memory (``load_on_disk_store()``: personal scope in an
        authorized DM, profile scope elsewhere). On Telegram the reply is a rich
        card of one collapsible per entry, 10 per page; elsewhere the plain-text
        listing (also in full, no tables).
        """
        from tools.memory_tool import format_memories_text, list_memories, load_on_disk_store

        store = load_on_disk_store()
        rows = list_memories(store)
        await self._enrich_memory_provenance(rows)
        text = format_memories_text(rows)
        html, copies = self._rich_memories_listing(rows, title="Memories", store=store)
        if await self._send_telegram_command_card(
                event, title="Memories", html=html, text=text, copies=copies):
            return None
        return text

    # -- Owner Modify / Remove on listing entries (V3 item 2) ------------------

    def _memory_store_for_listing(self, state: dict):
        """Fresh store for the exact scope a listing token captured."""
        from pathlib import Path

        from tools.memory_tool import load_on_disk_store
        from tools.memory_tool_store import MemoryStore

        memory_dir = state.get("memory_dir")
        if not memory_dir:
            return load_on_disk_store()
        store = MemoryStore(
            int(state.get("memory_char_limit") or 2200),
            int(state.get("user_char_limit") or 1375),
            memory_enabled=bool(state.get("memory_enabled", True)),
            user_profile_enabled=bool(state.get("user_profile_enabled", True)),
            memory_dir=Path(str(memory_dir)))
        store.load_from_disk()
        return store

    def _memory_listing_row(self, token: str, entry_index: int):
        """``(state, row)`` for a listing entry, or ``(None, None)`` when the
        listing expired or the index is out of range."""
        state = self._memories_page_state().get(str(token or ""))
        rows = (state or {}).get("rows") or []
        if state is None or not 0 <= int(entry_index) < len(rows):
            return None, None
        return state, rows[int(entry_index)]

    def _memory_entry_still_present(self, state: dict, row: dict) -> bool:
        """True when the exact entry the listing showed is still in the store.
        An entry changed or removed since the listing is never touched through
        the stale row — the owner is told plainly and re-lists."""
        store = self._memory_store_for_listing(state)
        return str(row.get("raw_text") or "") in store.entries(str(row.get("target") or "memory"))

    def _memories_remove_confirms(self) -> dict:
        """Single-use remove-confirm tokens (pruned like the listing tokens)."""
        import time

        state = getattr(self, "_memories_remove_confirm_tokens", None)
        if state is None:
            state = {}
            self._memories_remove_confirm_tokens = state
        now = time.monotonic()
        for token in [tok for tok, v in state.items() if now - v.get("created_at", 0) > 300]:
            del state[token]
        return state

    def arm_memory_remove(self, source, token: str, page: int, entry_index: int):
        """Arm a remove confirmation: ``(confirm_token, row)`` or None when the
        listing expired or the entry changed since it was listed. The caller
        (Telegram tap handler) has already checked the tapper is the owner."""
        import secrets
        import time

        state, row = self._memory_listing_row(token, entry_index)
        if row is None or not self._memory_entry_still_present(state, row):
            return None
        confirm_token = secrets.token_hex(8)
        self._memories_remove_confirms()[confirm_token] = {
            "listing_token": str(token or ""), "page": int(page or 1),
            "entry_index": int(entry_index), "target": str(row.get("target") or "memory"),
            "raw_text": str(row.get("raw_text") or ""),
            "user_id": str(getattr(source, "user_id", "") or ""),
            "created_at": time.monotonic(),
        }
        return confirm_token, row

    async def remove_memory_confirmed(self, source, confirm_token: str) -> dict | None:
        """Run an armed remove; ``None`` for an unknown/expired token or a
        different user than the one who armed it. Otherwise an outcome dict
        (``status`` removed/stale/failed, ``message``, listing position)."""
        armed = self._memories_remove_confirms().pop(str(confirm_token or ""), None)
        if armed is None or armed["user_id"] != str(getattr(source, "user_id", "") or ""):
            return None
        state = self._memories_page_state().get(armed["listing_token"]) or {}
        store = self._memory_store_for_listing(state)
        result = store.remove(armed["target"], armed["raw_text"],
                              matched_entry=armed["raw_text"])
        if result.get("success"):
            store.drop_entry_origin(armed["target"], armed["raw_text"])
            await self._refresh_memories_listing(armed["listing_token"], state)
            return {"status": "removed", "message": "Memory removed.",
                    "page_token": armed["listing_token"], "page": armed["page"]}
        stale = "no longer" in str(result.get("error") or "")
        return {"status": "stale" if stale else "failed",
                "message": ("This entry changed since the listing was made, so it was "
                            "not removed. Run /memories again." if stale else
                            f"Memory was not removed: {result.get('error') or 'unknown error'}"),
                "page_token": armed["listing_token"], "page": armed["page"]}

    async def _refresh_memories_listing(self, token: str, state: dict) -> None:
        """Re-read a listing's rows after an edit/remove so paging and further
        taps see current entries (the token keeps its captured scope)."""
        if not token or state is None or token not in self._memories_page_state():
            return
        from tools.memory_tool import list_memories

        rows = list_memories(self._memory_store_for_listing(state))
        await self._enrich_memory_provenance(rows)
        state["rows"] = rows

    def _pending_memory_modifies(self) -> dict:
        pending = getattr(self, "_pending_memory_modify", None)
        if pending is None:
            pending = {}
            self._pending_memory_modify = pending
        return pending

    def _memory_modify_key(self, source) -> str:
        key_fn = getattr(self, "_session_key_for_source", None)
        if callable(key_fn):
            try:
                return str(key_fn(source))
            except Exception:  # health: allow BLE001 -- fall back to the chat-scoped key below
                logger.debug("Session key resolution failed for memory modify", exc_info=True)
        platform = getattr(getattr(source, "platform", None), "value", None) or "telegram"
        return f"{platform}:{getattr(source, 'chat_id', '')}:{getattr(source, 'thread_id', '') or ''}"

    def arm_memory_modify(self, source, token: str, page: int, entry_index: int):
        """Arm a pending modify for one listing entry; the row, or None when
        the listing expired or the entry changed since it was listed. The
        owner's next plain message in this chat becomes the new text; Cancel
        or any command drops the pending edit. Caller checked ownership."""
        import time

        state, row = self._memory_listing_row(token, entry_index)
        if row is None or not self._memory_entry_still_present(state, row):
            return None
        key = self._memory_modify_key(source)
        # One pending prompt per chat: a modify supersedes an armed rename,
        # so the owner's next message cannot be eaten by the older prompt.
        renames = getattr(self, "_pending_session_renames", None)
        if isinstance(renames, dict):
            renames.pop(key, None)
        self._pending_memory_modifies()[key] = {
            "user_id": str(getattr(source, "user_id", "") or ""),
            "target": str(row.get("target") or "memory"),
            "raw_text": str(row.get("raw_text") or ""),
            "listing_token": str(token or ""), "page": int(page or 1),
            "listing_state": dict(state),
            "created_at": time.monotonic(),
        }
        return row

    def cancel_memory_modify(self, source) -> bool:
        """Drop the pending modify for this chat (Cancel button). Only the
        user who armed it can cancel it; True when one was dropped."""
        key = self._memory_modify_key(source)
        pending = self._pending_memory_modifies().get(key)
        if pending is None or pending["user_id"] != str(getattr(source, "user_id", "") or ""):
            return False
        self._pending_memory_modifies().pop(key, None)
        return True

    async def _hm_memory_modify_reply(self, event: MessageEvent, source,
                                      quick_key: str) -> str | None:
        """Consume the owner's next message for a pending memory modify.

        Plain text from the arming user replaces the entry in place (same
        position, owner provenance with the real platform/chat). ``/cancel``
        drops the edit with a reply; any other command drops it silently and
        proceeds as a command. Other users' messages never touch it. The
        pending edit is cleared before applying, so it can never stay open
        past the owner's next message."""
        pending = self._pending_memory_modifies().get(quick_key)
        if pending is None:
            return None
        import time

        if time.monotonic() - pending.get("created_at", 0) > 300:
            self._pending_memory_modifies().pop(quick_key, None)
            return None
        if pending["user_id"] != str(getattr(source, "user_id", "") or ""):
            return None
        text = str(getattr(event, "text", "") or "").strip()
        if not text:
            return None
        self._pending_memory_modifies().pop(quick_key, None)
        if text == "/cancel":
            return "Memory modification cancelled."
        if text.startswith("/"):
            return None  # any other command cancels the edit and runs normally
        from gateway.run_unknown_command import is_owner_sender

        if not is_owner_sender(self, source):
            return "Only the configured owner can modify memories."
        if any(line.strip() == "§" for line in text.splitlines()):
            return ("Memory was not changed: a line containing only § is the memory "
                    "entry separator. Send the new text without it.")
        state = pending.get("listing_state") or {}
        store = self._memory_store_for_listing(state)
        result = store.replace(pending["target"], pending["raw_text"], text,
                               matched_entry=pending["raw_text"])
        if not result.get("success"):
            error = str(result.get("error") or "unknown error")
            if "no longer" in error:
                return ("This entry changed since the listing was made, so it was "
                        "not modified. Run /memories again.")
            return f"Memory was not changed: {error}"
        store.drop_entry_origin(pending["target"], pending["raw_text"])
        platform = getattr(getattr(source, "platform", None), "value", None) or "telegram"
        store.record_entry_origin(
            pending["target"], text, "owner", platform=str(platform),
            chat_id=str(getattr(source, "chat_id", "") or "") or None,
            chat_name=getattr(source, "chat_name", None),
            chat_type=getattr(source, "chat_type", None),
            thread_id=str(getattr(source, "thread_id", "") or "") or None,
            replace=True)
        listing_state = self._memories_page_state().get(pending["listing_token"])
        if listing_state is not None:
            await self._refresh_memories_listing(pending["listing_token"], listing_state)
        return "Memory updated."
