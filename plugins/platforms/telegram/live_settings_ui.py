"""Owner-only Telegram settings card for Live Voice (group or DM).

One dedicated card (callback prefix ``lv:``) for everything Live Voice
needs: the assistant user session, the Gemini transport (API key or
ephemeral token), model, voice (with preview), persona, behaviour and
feature toggles, and a plain A-to-Z guide. It opens in groups and in
DM; only the owner may tap it. It follows the skills card precedent
(:class:`TelegramSkillsUI`): the personal-settings card lifecycle
(state bound to profile/user/chat/message, callback rotation, pending
next-message inputs) with its own views and dispatch.

Persistence is ``voice_live.*`` in the global root ``config.yaml`` through
the same raw-read / atomic-write pattern the personal-settings card
uses for profile-wide toggles. Secrets (assistant session string, API
key, token URL) are written only: never logged, echoed, or shown —
every view reports present/absent only. Search is a pending input
scoped to this card's state and to the view it was started from; it
never filters anything outside this card.
"""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .mtproto_rich import inline_markup, rich_page_footer, send_request
from .personal_settings_ui import TelegramPersonalSettingsUI
from .rich_ui import _BADGE_TOASTS, _settings_badge, settings_page_html

logger = logging.getLogger(__name__)

_PAGE_SIZE = 8
_PENDING_TTL_SECONDS = 600
_SEARCH_VIEWS = {"home", "model", "voice", "behaviour", "persona", "features"}

# (config key, label, default, plain explanation) under voice_live.behaviour.
_BEHAVIOUR = (
    ("greet_on_join", "Greet on join", True,
     "Speak a short greeting when Live Voice joins the call."),
    ("in_call_messages", "In-call messages", True,
     "Post short text notes in the voice-chat pane while the call is live."),
    ("self_mute", "Self-mute when idle", True,
     "Mute the assistant account between replies."),
    ("barge_in", "Barge-in", True,
     "Stop speaking when someone talks over the reply."),
    ("transcript_save", "Save transcript", True,
     "Keep the call transcript with the session afterwards."),
    ("transcript_post", "Post transcript", False,
     "Post each spoken reply as a plain chat line during the call."),
    ("announce_participants", "Announce participants", True,
     "Announce participants joining and leaving, in the call only."),
)

# (config key, label, default, plain explanation, badge kind or "")
# under voice_live.* directly.
_FEATURES = (
    ("grounding", "Grounding", False,
     "Ground replies with search. Free tier: 5k grounded requests "
     "per month.", ""),
    ("translate_mode", "Translate mode", False,
     "Translate speech live. Free translate limit: 20k TPM.", ""),
    ("name_trigger", "Name trigger", False,
     "Only respond when the persona name is spoken.", "beta"),
    ("auto_join", "Auto-join", False,
     "Join when the owner joins or starts a voice chat.", "beta"),
    ("vision", "Vision", False,
     "Let Live Voice see voice-chat camera/screen video and images "
     "shown during the call.", "beta"),
)
_FEATURE_KEYS = {key for key, _l, _d, _desc, _b in _FEATURES}

# (config key, label, plain one-line description) for voice_live.persona.
# Edited text lands in voice_live.persona_texts[key].
_PERSONAS = (
    ("default", "Default Isha", "Warm and direct, the usual Isha."),
    ("blunt", "Blunt", "Short, straight, no sugar-coating."),
    ("sweet", "Sweet", "Gentle, kind and encouraging."),
    ("professional", "Professional", "Formal, precise and business-like."),
    ("funny", "Funny/Bakchod", "Playful banter and jokes."),
    ("strict_teacher", "Strict Teacher", "Firm, corrective, lesson-first."),
    ("calm", "Calm/Night", "Slow, soft and quiet for night calls."),
    ("custom", "Custom", "Your own persona text, edited below."),
)
_PERSONA_KEYS = {key for key, _l, _d in _PERSONAS}

# model -> (type, plain fact). Facts only from repo docs/comments plus
# the verified free limits; unknown limits are said plainly.
_MODEL_INFO = {
    "gemini-3.8-live": ("standard",
        "Default free-tier Live model. Free Live limit: 65k TPM."),
    "gemini-4-live": ("standard",
        "Free-tier Live model. Free Live limit: 65k TPM."),
    "gemini-3.8-live-extended-thinking": ("thinking",
        "Extended-thinking Live model. Exact free limits are not "
        "documented in this repo."),
    "gemini-3.1-flash-live-preview": ("standard",
        "Preview free-tier Live model. Exact free limits are not "
        "documented in this repo."),
    "gemini-4-live-translate": ("translate",
        "Translation Live model. Free translate limit: 20k TPM."),
    "gemini-3.5-transcribe-live": ("transcribe",
        "Transcription Live model. Exact free limits are not "
        "documented in this repo."),
    "gemini-3.5-live-translate-preview": ("translate",
        "Preview translation Live model. Free translate limit: "
        "20k TPM."),
    "gemini-2.5-flash-native-audio-preview-12-2025": ("standard",
        "Luvi token model. The Luvi mint endpoint constrains its "
        "tokens to this model."),
    "gemini-2.5-flash-preview-native-audio-dialog": ("standard",
        "Luvi fallback model, returned by the Luvi mint endpoint "
        "beside its token model."),
}
_BEHAVIOUR_KEYS = {key for key, _label, _default, _desc in _BEHAVIOUR}

# (config value, label, plain explanation) for voice_live.transport.
_TRANSPORTS = (
    ("api_key", "Gemini",
     "Connect to Gemini Live directly with a Google/Gemini API key."),
    ("ephemeral_token", "Luvi",
     "Mint short-lived tokens from the Luvi endpoint and connect "
     "with those instead of a long-lived key."),
)

_INPUTS = {
    # mode: (title, prompt body, view to return to, is_secret)
    "session": (
        "Replace assistant session",
        "Send the assistant account's Telethon string session in your "
        "next message. A bot account cannot join a group call, so Live "
        "Voice joins as this user account. The string is saved to "
        "config and never shown again. Delete your message after "
        "sending it.",
        "session", True),
    "api-key": (
        "Add or change Gemini API key",
        "Send the Google/Gemini API key in your next message. It is "
        "saved to config and never shown again. Delete your message "
        "after sending it. If the host already has GOOGLE_API_KEY or "
        "GEMINI_API_KEY set, Live Voice reuses that and this override "
        "is optional.",
        "transport", True),
    "token-url": (
        "Add or change Luvi token URL",
        "Send the Luvi token endpoint URL in your next message "
        "(https://…). It is saved to config and never shown again. "
        "Delete your message after sending it.",
        "transport", True),
    "translate-language": (
        "Translate language",
        "Send the language to translate into in your next message "
        "(for example Hindi, English, Spanish).",
        "features", False),
    "max-minutes": (
        "Maximum call length",
        "Send the maximum call length in minutes (1 to 1440) in your "
        "next message. Live Voice leaves the call when it is reached.",
        "behaviour", False),
}

_GUIDE = (
    ("What Live Voice is",
     "Live Voice lets Hermes talk in a Telegram group voice chat. "
     "Hermes decides when to join and leave and does all the real "
     "work; Gemini Live is only the ears and mouth. Anything real — "
     "your data, files, memory, tasks, or actions — is routed back "
     "to Hermes during the call."),
    ("Setup, step by step",
     "1. Save an assistant session (Session). 2. Choose a transport "
     "and save its credential (Transport). 3. Pick a model, a voice "
     "and a persona. 4. Set behaviour and feature toggles. 5. Run "
     "/live test to check readiness. When it passes, use /live in a "
     "group to join its voice chat, /live status to check, /live "
     "schedule to plan a join, and /live stop to leave."),
    ("Where this card works",
     "This card opens in groups and in your direct chat with the "
     "bot, and only the owner can tap it. It is also under Live "
     "Voice in the main /settings card. Secrets are safer to paste "
     "in DM: anyone in a group can see a message you send there "
     "before it is deleted."),
    ("Assistant session",
     "A bot account cannot join a group call, so Live Voice joins "
     "as a user account. That account's Telethon string session is "
     "the door key. It is stored in config, never displayed, and "
     "only proves who joins the call — identity, memory, tools and "
     "approvals stay in Hermes. Use Test session to prove the saved "
     "session is still authorized and see as whom."),
    ("Transport: Gemini or Luvi",
     "Gemini connects straight to Gemini Live with a Google/Gemini "
     "key; a key already on the host (GOOGLE_API_KEY or "
     "GEMINI_API_KEY) is reused automatically. Luvi mints "
     "short-lived tokens from the Luvi endpoint, constrained to "
     "the Luvi model, so no long-lived key rides the connection. "
     "If Luvi quota is spent, the session falls back to Gemini "
     "once. Pick one; the selected transport is listed first and "
     "marked current."),
    ("Model and voice",
     "The model list is the free-tier Gemini Live models, each with "
     "its type (standard, thinking, translate or transcribe) and a "
     "plain fact line; the selected model is first and marked "
     "current. Free Live limit is 65k TPM and free translate limit "
     "is 20k TPM; where a model's exact free limits are not "
     "documented, the row says so. The voice list is the 30 "
     "prebuilt Gemini voices, paginated, selected first. Tap a "
     "voice, then Preview to hear a sample voice message, then Set "
     "to use it. Search filters only this card's list."),
    ("Persona",
     "Persona sets how the voice talks: Default Isha, Blunt, Sweet, "
     "Professional, Funny/Bakchod, Strict Teacher, Calm/Night, or "
     "Custom. The selected persona is first and marked current. "
     "Edit replaces that persona's text with your own wording."),
    ("Behaviour",
     "Greet on join speaks a short greeting. In-call messages post "
     "short text notes during the call. Self-mute mutes the "
     "assistant between replies. Barge-in stops the reply when "
     "someone talks over it. Save transcript keeps the transcript "
     "with the session; post transcript also posts it in the group. "
     "Announce participants announces joins and leaves in the call "
     "only. Maximum call length caps one call in minutes."),
    ("Features",
     "Grounding grounds replies with search (5k free per month). "
     "Translate mode translates speech live into the language you "
     "set (free translate limit 20k TPM). Name trigger, auto-join "
     "and vision are beta toggles. Changes apply to the next call."),
    ("Status, test and schedule",
     "/live status shows whether Live Voice is running or idle, "
     "with participants, chat, model, voice, transport and persona. "
     "/live test runs the readiness self-test and reports plainly; "
     "it never joins a call or prints a secret. /live schedule "
     "<when> [chat] plans a join, /live schedule list shows plans, "
     "and /live schedule cancel <id> removes one."),
    ("Secrets and privacy",
     "Session strings, API keys and token URLs are write-only here: "
     "every screen shows present or absent, never the value. After "
     "sending one, delete your message. This card is owner-only."),
    ("When something fails",
     "Not saved means that piece was never stored — add it in its "
     "section. Saved but not authorized means the session died; "
     "generate a fresh string session and replace it. A failed "
     "/live test names the exact piece. If the bridge is blocked, "
     "the host is missing the voice extra or its audio library; "
     "that is a host install step, not a settings change."),
)


def _plain(value: Any, limit: int = 300) -> str:
    return " ".join(str(value or "").split())[:limit]


class TelegramLiveSettingsUI(TelegramPersonalSettingsUI):
    """Live Voice settings on the settings-card lifecycle.

    Owner-only, but usable in groups and DM alike (like skills): the
    state binds owner/chat/message, and non-owner taps are refused.
    """

    _callback_requires_private = False

    # --- card plumbing ----------------------------------------------------
    @staticmethod
    def _button(state: dict[str, Any], label: str, action: str,
                style: str | None = None) -> tuple[str, str, str | None]:
        return (label, f"lv:{state['id']}:{action}", style)

    @staticmethod
    def _badge(kind: str) -> str:
        # Locked badge: bare kind word after the name, tap answers its
        # toast from _BADGE_TOASTS through the global badge: branch.
        return _settings_badge(kind, f"badge:{kind}")

    def _nav(self, state: dict[str, Any], back: str = "home",
             back_label: str = "Back to Live Voice") -> list[list[Any]]:
        label = back_label if back_label.startswith("←") else f"← {back_label}"
        return [
            [self._button(state, label, back, "primary")],
            [self._button(state, "Close", "close", "danger")],
        ]

    def _search_rows(self, state: dict[str, Any], view: str) -> list[list[Any]]:
        query = self._query(state, view)
        rows = [[self._button(state, "Search this list", f"search:{view}", "primary")]]
        if query:
            rows.append([self._button(state, "Clear search", f"clearsearch:{view}")])
        return rows

    @staticmethod
    def _query(state: dict[str, Any], view: str) -> str:
        queries = state.get("lv_queries") or {}
        return str(queries.get(view) or "")

    def _filtered(self, state: dict[str, Any], view: str,
                  rows: list[tuple[str, str, str, str]]) -> list[tuple[str, str, str, str]]:
        """Filter this card's rows for *view* by its own search query only."""
        query = self._query(state, view).casefold()
        if not query:
            return rows
        return [row for row in rows
                if query in f"{row[0]} {row[1]}".casefold()]

    def _page_slice(self, items: list[Any], page: int) -> tuple[list[Any], int, int]:
        pages = max(1, (len(items) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        return items[page * _PAGE_SIZE:(page + 1) * _PAGE_SIZE], page, pages

    def _pager(self, state: dict[str, Any], view: str, page: int,
               pages: int) -> list[list[Any]]:
        nav = []
        if page:
            nav.append(self._button(state, "Previous", f"{view}:{page - 1}", "primary"))
        if page + 1 < pages:
            nav.append(self._button(state, "Next", f"{view}:{page + 1}", "primary"))
        return [nav] if nav else []

    # --- config -------------------------------------------------------------
    @staticmethod
    def _cfg(home: str) -> dict[str, Any]:
        try:
            from hermes_cli.config import read_user_config_raw
            from plugins.platforms.telegram.live_voice.manager import global_home
            config = read_user_config_raw(global_home(Path(home)) / "config.yaml")
        except Exception:  # health: allow BLE001 -- unreadable config reads as unset; writes still fail closed
            logger.debug("Could not read voice_live config", exc_info=True)
            return {}
        section = config.get("voice_live") if isinstance(config, dict) else None
        return section if isinstance(section, dict) else {}

    @staticmethod
    def _write(home: str, updates: dict[str, Any] | None = None,
               behaviour: dict[str, Any] | None = None,
               persona_texts: dict[str, Any] | None = None) -> None:
        """Persist voice_live.* via the atomic config writer, fail-closed."""
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write
        from plugins.platforms.telegram.live_voice.manager import global_home
        path = global_home(Path(home)) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        section = cfg.get("voice_live")
        if not isinstance(section, dict):
            section = {}
            cfg["voice_live"] = section
        if updates:
            section.update(updates)
        if behaviour:
            current = section.get("behaviour")
            if not isinstance(current, dict):
                current = {}
                section["behaviour"] = current
            current.update(behaviour)
        if persona_texts:
            current = section.get("persona_texts")
            if not isinstance(current, dict):
                current = {}
                section["persona_texts"] = current
            current.update(persona_texts)
        atomic_config_write(path, cfg)

    @staticmethod
    def _behaviour(cfg: dict[str, Any]) -> dict[str, bool]:
        raw = cfg.get("behaviour") if isinstance(cfg.get("behaviour"), dict) else {}
        return {key: bool(raw.get(key, default))
                for key, _label, default, _desc in _BEHAVIOUR}

    @staticmethod
    def _features(cfg: dict[str, Any]) -> dict[str, bool]:
        return {key: bool(cfg.get(key, default))
                for key, _label, default, _desc, _badge in _FEATURES}

    @staticmethod
    def _persona(cfg: dict[str, Any]) -> str:
        raw = str(cfg.get("persona") or "").strip()
        if raw in _PERSONA_KEYS:
            return raw
        return "custom" if raw else "default"

    @staticmethod
    def _persona_label(key: str) -> str:
        return next((label for k, label, _d in _PERSONAS if k == key),
                    "Default Isha")

    @staticmethod
    def _max_minutes(cfg: dict[str, Any]) -> float:
        try:
            value = float(cfg.get("max_minutes") or 120)
        except (TypeError, ValueError):
            return 120.0
        return value if value > 0 else 120.0

    @staticmethod
    def _models() -> tuple[str, ...]:
        from .live_voice.gemini_live import LIVE_MODELS
        return LIVE_MODELS

    @staticmethod
    def _voices() -> tuple[tuple[str, str, str], ...]:
        from .live_voice.prompt import VOICES
        return VOICES

    def _model(self, cfg: dict[str, Any]) -> str:
        from .live_voice.gemini_live import resolve_model
        return resolve_model(str(cfg.get("model") or ""))

    def _voice(self, cfg: dict[str, Any]) -> str:
        from .live_voice.prompt import resolve_voice
        return resolve_voice(str(cfg.get("voice") or "")) or self._voices()[0][1]

    @staticmethod
    def _transport(cfg: dict[str, Any], status: dict[str, Any] | None = None) -> str:
        explicit = str(cfg.get("transport") or "").strip()
        if explicit in {value for value, _label, _desc in _TRANSPORTS}:
            return explicit
        token_present = bool(cfg.get("token_url")) or bool(
            (status or {}).get("token_url_present"))
        return "ephemeral_token" if token_present else "api_key"

    @staticmethod
    def _transport_label(value: str) -> str:
        return next((label for key, label, _desc in _TRANSPORTS if key == value),
                    "Gemini")

    def _credential_present(self, cfg: dict[str, Any], transport: str,
                            status: dict[str, Any] | None) -> bool:
        if transport == "ephemeral_token":
            return bool(cfg.get("token_url")) or bool(
                (status or {}).get("token_url_present"))
        return bool(cfg.get("gemini_api_key")) or bool(
            (status or {}).get("gemini_key_present"))

    def _session_saved(self, state: dict[str, Any], cfg: dict[str, Any],
                       status: dict[str, Any] | None) -> bool:
        if status is not None and "session_saved" in status:
            return bool(status["session_saved"])
        if str(cfg.get("assistant_session_string") or "").strip():
            return True
        raw = str(cfg.get("assistant_session") or "").strip()
        path = Path(raw).expanduser() if raw else (
            Path(state["home"]) / "voice" / "assistant.session")
        return path.exists()

    @staticmethod
    def _last_self_test(cfg: dict[str, Any]) -> str:
        raw = cfg.get("last_self_test")
        if isinstance(raw, dict) and raw:
            verdict = "Passed" if raw.get("ok") else "Failed"
            summary = _plain(raw.get("summary"), 160)
            at = _plain(raw.get("at"), 40)
            parts = [verdict] + ([summary] if summary else []) + ([at] if at else [])
            return " · ".join(parts)
        if isinstance(raw, str) and raw.strip():
            return _plain(raw, 200)
        return ""

    # --- manager --------------------------------------------------------------
    def _manager(self) -> Any:
        for attr in ("_live_voice_manager", "live_voice_manager", "_live_manager"):
            manager = getattr(self.adapter, attr, None)
            if manager is not None:
                return manager
        from .live_voice.manager import get_manager
        return get_manager()

    def _status(self) -> dict[str, Any] | None:
        try:
            status = self._manager().status()
        except Exception:  # health: allow BLE001 -- home falls back to config presence
            logger.debug("Live voice manager status unavailable", exc_info=True)
            return None
        return status if isinstance(status, dict) else None

    async def _probe(self, state: dict[str, Any]) -> dict[str, Any] | None:
        try:
            result = await self._manager().probe_status()
        except Exception:  # health: allow BLE001 -- probe failure is a plain result, never a crash
            logger.debug("Live voice session probe unavailable", exc_info=True)
            return None
        if not isinstance(result, dict):
            return None
        # Whitelist: only plain status fields ever reach the card/state.
        safe = {key: result.get(key) for key in (
            "state", "ready", "blocked_reason", "session_saved",
            "session_authorized", "assistant", "session_error",
            "gemini_key_present", "token_url_present",
            "bridge_blocked_reason", "chat_title")}
        state["lv_probe"] = safe
        return safe

    # --- open / callback / message ---------------------------------------------
    async def open(self, source: Any, *, reply_to: Any = None,
                   message_id: Any = None,
                   invocation_message_id: Any = None,
                   from_personal: bool = False) -> bool:
        """Open the Live Voice card here (group or DM), owner only."""
        self._prune()
        if not source.user_id:
            await self.adapter.send(
                source.chat_id,
                "Telegram could not identify your account for Live Voice settings.",
                reply_to=reply_to)
            return False
        home = self._home(source)
        old = self._owner_state.get(self._owner_key(home, source))
        if old is not None:
            self._drop_state(old)
        state = self._new_state(source, home, message_id=message_id)
        if not state.get("is_owner"):
            self._drop_state(state["id"])
            await self.adapter.send(
                source.chat_id,
                "Live Voice settings are owner-only.",
                reply_to=reply_to)
            return False
        state["lv_from_personal"] = bool(from_personal)
        state["lv_view"] = "home"
        state["lv_queries"] = {}
        state["lv_probe"] = None
        if invocation_message_id is not None:
            state["invocation_message_id"] = str(invocation_message_id)
        if message_id is not None:
            await self._render_home(state)
            return True
        text, markup = self._home_view(state)
        response = await self.adapter._mtproto_rich_request(send_request(
            self.adapter._peer_for(source.chat_id), text,
            reply_to=int(reply_to) if reply_to is not None else (
                int(source.thread_id) if source.thread_id else None),
            top_msg_id=int(source.thread_id) if source.thread_id else None,
            reply_markup=markup))
        state["message_id"] = self.adapter._sent_message_id(response)
        return True

    async def handle_callback(self, event: Any, source: Any, data: str) -> bool:
        if not data.startswith("lv:"):
            return False
        parts = data.split(":", 2)
        try:
            state_id = int(parts[1])
        except (ValueError, IndexError):
            await self._answer(event, "This Live Voice card is unavailable.")
            return True
        if not source.user_id:
            await self._answer(event, "Live Voice settings are owner-only.")
            return True
        bound = self._states.get(state_id)
        if bound is not None and str(source.user_id) != str(bound.get("user_id")):
            await self._answer(event, "Live Voice settings are owner-only.")
            return True
        state, source = self._state_for_callback(state_id, source, event)
        if state is None or len(parts) != 3:
            await self._answer(
                event, "This Live Voice card expired or belongs to another account/profile.")
            return True
        if not state.get("is_owner"):
            await self._answer(event, "Live Voice settings are owner-only.")
            return True
        action = parts[2]
        if action.startswith("badge:"):
            # Badge tap is a toast only; never rotate, or the tap would
            # invalidate every button on the card.
            toast = _BADGE_TOASTS.get(action.partition(":")[2])
            await self._answer(event, toast or "This Live Voice action is unavailable.")
            return True
        self._rotate_callback_state(state)
        await self._answer(event)
        try:
            await self._dispatch_action(state, source, event, action)
        except Exception:  # health: allow BLE001 -- card must recover plainly; detail stays in the log
            logger.warning("Telegram Live Voice settings action failed", exc_info=True)
            self._cancel_pending(state, source)
            await self._render_home(state, note="No change was applied.")
        return True

    async def _dispatch_action(self, state: dict[str, Any], source: Any,
                               event: Any, action: str) -> None:
        verb, _, argument = action.partition(":")
        handlers = {
            "home": self._home_action, "session": self._session_action,
            "transport": self._transport_action, "model": self._model_action,
            "voice": self._voice_action, "behaviour": self._behaviour_action,
            "persona": self._persona_action, "features": self._features_action,
            "diagnostics": self._diagnostics_action, "guide": self._guide_action,
            "search": self._search_action, "clearsearch": self._clear_search_action,
            "input": self._input_action, "test-session": self._test_session_action,
            "self-test": self._diagnostics_action,
            "transport-select": self._transport_select_action,
            "model-select": self._model_select_action,
            "voice-select": self._voice_select_action,
            "voice-detail": self._voice_detail_action,
            "voice-preview": self._voice_preview_action,
            "persona-select": self._persona_select_action,
            "persona-edit": self._persona_edit_action,
            "feature-toggle": self._feature_toggle_action,
            "toggle": self._toggle_action, "personal": self._personal_action,
        }
        if verb == "close":
            await self._delete_attached_menu_and_command(state, source, event)
            self._drop_state(state["id"])
            return
        handler = handlers.get(verb)
        if handler is None:
            await self._render_home(state, note="This action is unavailable.")
            return
        await handler(state, source, argument)

    async def handle_message(self, event: Any, source: Any, text: str) -> bool:
        """Consume only this card's pending input (group or DM)."""
        if not source.user_id:
            return False
        self._prune()
        key = self._pending_key(self._home(source), source)
        pending = self._pending.get(key)
        if not pending:
            return False
        state = self._states.get(pending["state_id"])
        if not state or not state.get("is_owner"):
            self._pending.pop(key, None)
            return False
        mode = str(pending.get("mode") or "")
        if time.monotonic() - state["created_at"] > _PENDING_TTL_SECONDS:
            self._cancel_pending(state, source)
            await self._render_home(
                state, note="Input expired. Choose the setting again to retry.")
            return True
        stripped = str(text or "").strip()
        if stripped.lower() == "/cancel":
            self._cancel_pending(state, source)
            await self._render_view(state, self._return_view(mode))
            return True
        if stripped.startswith("/"):
            # A real command wins; the pending input is dropped, never
            # treated as the secret/value.
            self._cancel_pending(state, source)
            return False
        if mode.startswith("lv-search:"):
            view = mode.partition(":")[2]
            self._cancel_pending(state, source)
            if view in _SEARCH_VIEWS:
                state.setdefault("lv_queries", {})[view] = stripped[:80]
                await self._render_view(state, view)
                return True
            return False
        if mode.startswith("lv-persona:"):
            key = mode.partition(":")[2]
            self._cancel_pending(state, source)
            if key not in _PERSONA_KEYS:
                return False
            if not stripped or len(stripped) > 2000:
                await self._render_persona(
                    state, note="Persona text must be 1 to 2000 characters.")
                return True
            await asyncio.to_thread(
                self._write, state["home"], None, None, {key: stripped})
            await self._render_persona(
                state, note=f"{self._persona_label(key)} text saved.")
            return True
        kind = mode.removeprefix("lv-input:")
        if kind not in _INPUTS:
            self._cancel_pending(state, source)
            return False
        if _INPUTS[kind][3]:
            await self._delete_secret_message(event, source)
        try:
            updates, note = self._validate_input(kind, stripped)
        except ValueError as exc:
            await self._render_prompt(state, kind, error=str(exc))
            return True
        self._cancel_pending(state, source)
        await asyncio.to_thread(self._write, state["home"], updates)
        await self._render_view(state, _INPUTS[kind][2], note=note)
        return True

    async def _delete_secret_message(self, event: Any, source: Any) -> None:
        """Best-effort removal of the just-sent secret from the DM."""
        message_id = getattr(getattr(event, "message", None), "id", None)
        delete = getattr(getattr(self.adapter, "_client", None),
                         "delete_messages", None)
        if not message_id or not callable(delete):
            return
        try:
            await delete(self.adapter._peer_for(source.chat_id), [int(message_id)])
        except Exception:  # health: allow BLE001 -- the prompt already told the owner to delete it
            logger.debug("Could not delete Live Voice secret message", exc_info=True)

    @staticmethod
    def _return_view(mode: str) -> str:
        if mode.startswith("lv-persona:"):
            return "persona"
        if mode.startswith("lv-search:"):
            view = mode.partition(":")[2]
            return view if view in _SEARCH_VIEWS else "home"
        kind = mode.removeprefix("lv-input:")
        return _INPUTS[kind][2] if kind in _INPUTS else "home"

    @staticmethod
    def _validate_input(kind: str, text: str) -> tuple[dict[str, Any], str]:
        """Parse one pending input into config updates; never echoes it."""
        value = text.strip()
        if kind == "session":
            if len(value) < 20 or re.search(r"\s", value):
                raise ValueError(
                    "That does not look like a string session. Send the "
                    "full string session, or /cancel.")
            return ({"assistant_session_string": value},
                    "Assistant session saved. Run Test session to prove it.")
        if kind == "api-key":
            if len(value) < 10 or re.search(r"\s", value):
                raise ValueError(
                    "That does not look like an API key. Send the key, or /cancel.")
            return {"gemini_api_key": value}, "API key saved."
        if kind == "token-url":
            parsed = urlparse(value)
            if parsed.scheme not in {"https", "http"} or not parsed.netloc:
                raise ValueError(
                    "Send a full http(s) token endpoint URL, or /cancel.")
            return {"token_url": value}, "Token URL saved."
        if kind == "translate-language":
            if not 2 <= len(value) <= 40 or not re.fullmatch(
                    r"[A-Za-z][A-Za-z \-]*", value):
                raise ValueError(
                    "Send a language name, for example Hindi, or /cancel.")
            return ({"translate_language": value},
                    f"Translate language set to {value}.")
        if kind == "max-minutes":
            try:
                minutes = float(value)
            except ValueError:
                raise ValueError(
                    "Send a number of minutes from 1 to 1440, or /cancel.") from None
            if not 1 <= minutes <= 1440:
                raise ValueError(
                    "Send a number of minutes from 1 to 1440, or /cancel.")
            stored: int | float = int(minutes) if minutes.is_integer() else minutes
            return {"max_minutes": stored}, f"Maximum call length set to {stored} minutes."
        raise ValueError("Unknown Live Voice input.")

    # --- actions ---------------------------------------------------------------
    async def _render_view(self, state: dict[str, Any], view: str,
                           note: str = "") -> None:
        renderers = {
            "home": self._render_home, "session": self._render_session,
            "transport": self._render_transport, "model": self._render_model,
            "voice": self._render_voice, "behaviour": self._render_behaviour,
            "persona": self._render_persona, "features": self._render_features,
            "guide": self._render_guide,
        }
        await renderers.get(view, self._render_home)(state, note=note)

    async def _home_action(self, state, source, argument):
        self._cancel_pending(state, source)
        await self._render_home(state)

    async def _session_action(self, state, source, argument):
        self._cancel_pending(state, source)
        await self._render_session(state)

    async def _transport_action(self, state, source, argument):
        self._cancel_pending(state, source)
        await self._render_transport(state)

    async def _model_action(self, state, source, argument):
        self._cancel_pending(state, source)
        await self._render_model(state, page=self._page_arg(argument))

    async def _voice_action(self, state, source, argument):
        self._cancel_pending(state, source)
        await self._render_voice(state, page=self._page_arg(argument))

    async def _behaviour_action(self, state, source, argument):
        self._cancel_pending(state, source)
        await self._render_behaviour(state)

    async def _persona_action(self, state, source, argument):
        self._cancel_pending(state, source)
        await self._render_persona(state)

    async def _features_action(self, state, source, argument):
        self._cancel_pending(state, source)
        await self._render_features(state)

    async def _diagnostics_action(self, state, source, argument):
        # Diagnostics submenu removed; stale buttons land home plainly.
        self._cancel_pending(state, source)
        await self._render_home(
            state, note="Diagnostics moved: use /live test.")

    async def _guide_action(self, state, source, argument):
        self._cancel_pending(state, source)
        await self._render_guide(state)

    @staticmethod
    def _page_arg(argument: str) -> int:
        try:
            return max(0, int(argument or 0))
        except (TypeError, ValueError):
            return 0

    async def _search_action(self, state, source, argument):
        view = argument if argument in _SEARCH_VIEWS else "home"
        self._cancel_pending(state, source)
        key = self._pending_key(Path(state["home"]), source)
        self._pending[key] = {"state_id": state["id"], "mode": f"lv-search:{view}"}
        state["pending_mode"] = f"lv-search:{view}"
        state["created_at"] = time.monotonic()
        text = (
            "<h1>Search this list</h1>"
            "<p>Send the search text in your next message. It filters "
            "only this card's list, nothing else. Send /cancel to stop. "
            "Expires in 10 minutes.</p>"
            f"<hr />{rich_page_footer(1, 1, 0)}")
        await self._edit(state, text, inline_markup(self._nav(
            state, back=view if view != "home" else "home",
            back_label="Back")))

    async def _clear_search_action(self, state, source, argument):
        view = argument if argument in _SEARCH_VIEWS else "home"
        state.setdefault("lv_queries", {}).pop(view, None)
        await self._render_view(state, view)

    async def _input_action(self, state, source, argument):
        if argument not in _INPUTS:
            await self._render_home(state, note="This action is unavailable.")
            return
        self._cancel_pending(state, source)
        key = self._pending_key(Path(state["home"]), source)
        self._pending[key] = {"state_id": state["id"], "mode": f"lv-input:{argument}"}
        state["pending_mode"] = f"lv-input:{argument}"
        state["created_at"] = time.monotonic()
        await self._render_prompt(state, argument)

    async def _render_prompt(self, state, kind, error=""):
        title, body, back, _secret = _INPUTS[kind]
        text = f"<h1>{escape(title)}</h1><p>{escape(body)}</p>"
        if error:
            text += f"<p>{escape(error)}</p>"
        text += ("<p>Send /cancel to stop. Expires in 10 minutes.</p>"
                 f"<hr />{rich_page_footer(1, 1, 0)}")
        await self._edit(state, text, inline_markup(self._nav(state, back=back)))

    async def _test_session_action(self, state, source, argument):
        probe = await self._probe(state)
        if probe is None:
            note = "Session test could not run: the Live Voice manager is unavailable."
        elif probe.get("session_authorized") and probe.get("assistant"):
            note = f"Session authorized as {_plain(probe['assistant'], 80)}."
        elif probe.get("session_authorized"):
            note = "Session authorized."
        elif probe.get("session_error"):
            note = _plain(probe["session_error"], 240)
        elif probe.get("blocked_reason"):
            note = _plain(probe["blocked_reason"], 240)
        else:
            note = "Session is saved but not authorized. Replace it with a fresh string session."
        await self._render_session(state, note=note)

    async def _transport_select_action(self, state, source, argument):
        if argument not in {value for value, _label, _desc in _TRANSPORTS}:
            await self._render_transport(state, note="This action is unavailable.")
            return
        # Pair the model with the transport: a Luvi model name left on
        # the Gemini transport (or the reverse) made the switch look
        # unapplied and kept the laggy session (live 2026-12-11).
        from .live_voice.gemini_live import LIVE_MODELS, LUVI_MODELS, LUVI_TOKEN_MODEL
        cfg = self._cfg(state["home"])
        model = self._model(cfg)
        updates: dict[str, Any] = {"transport": argument}
        if argument == "api_key" and model in LUVI_MODELS:
            updates["model"] = LIVE_MODELS[0]
        elif argument == "ephemeral_token" and model not in LUVI_MODELS:
            updates["model"] = LUVI_TOKEN_MODEL
        await asyncio.to_thread(self._write, state["home"], updates)
        status = self._status() or {}
        active = str(status.get("state") or "") == "live"
        note = (
            f"Transport set to {self._transport_label(argument)}"
            + (f", model set to {updates['model']}" if "model" in updates else "")
            + (". The current call keeps its session — leave and rejoin "
               "to apply." if active else ". Applies on the next join."))
        await self._render_transport(state, note=note)

    async def _model_select_action(self, state, source, argument):
        models = self._models()
        try:
            model = models[int(argument)]
        except (TypeError, ValueError, IndexError):
            await self._render_model(state, note="That model is no longer available.")
            return
        await asyncio.to_thread(self._write, state["home"], {"model": model})
        await self._render_model(state, note=f"Model set to {model}.")

    async def _voice_select_action(self, state, source, argument):
        voices = self._voices()
        try:
            voice = voices[int(argument)][1]
        except (TypeError, ValueError, IndexError):
            await self._render_voice(state, note="That voice is no longer available.")
            return
        await asyncio.to_thread(self._write, state["home"], {"voice": voice})
        await self._render_voice(state, note=f"Voice set to {voice}.")

    async def _voice_detail_action(self, state, source, argument):
        self._cancel_pending(state, source)
        await self._render_voice_detail(state, self._page_arg(argument))

    async def _voice_preview_action(self, state, source, argument):
        index = self._page_arg(argument)
        voices = self._voices()
        if index >= len(voices):
            await self._render_voice(state, note="That voice is no longer available.")
            return
        note = await self._send_voice_preview(state, source, voices[index][1])
        await self._render_voice_detail(state, index, note=note)

    async def _persona_select_action(self, state, source, argument):
        if argument not in _PERSONA_KEYS:
            await self._render_persona(state, note="This action is unavailable.")
            return
        await asyncio.to_thread(self._write, state["home"], {"persona": argument})
        await self._render_persona(
            state, note=f"Persona set to {self._persona_label(argument)}.")

    async def _persona_edit_action(self, state, source, argument):
        if argument not in _PERSONA_KEYS:
            await self._render_persona(state, note="This action is unavailable.")
            return
        self._cancel_pending(state, source)
        key = self._pending_key(Path(state["home"]), source)
        self._pending[key] = {"state_id": state["id"], "mode": f"lv-persona:{argument}"}
        state["pending_mode"] = f"lv-persona:{argument}"
        state["created_at"] = time.monotonic()
        label = self._persona_label(argument)
        text = (f"<h1>Edit {escape(label)}</h1>"
                "<p>Send the persona text in your next message. It is "
                "saved under this persona and used when it is selected. "
                "Send /cancel to stop. Expires in 10 minutes.</p>"
                f"<hr />{rich_page_footer(1, 1, 0)}")
        await self._edit(state, text, inline_markup(self._nav(state, back="persona")))

    async def _feature_toggle_action(self, state, source, argument):
        if argument not in _FEATURE_KEYS:
            await self._render_features(state, note="This action is unavailable.")
            return
        cfg = self._cfg(state["home"])
        enabled = not self._features(cfg)[argument]
        await asyncio.to_thread(self._write, state["home"], {argument: enabled})
        label = next(label for key, label, _d, _desc, _b in _FEATURES
                     if key == argument)
        await self._render_features(
            state, note=f"{label} {'on' if enabled else 'off'}.")

    # --- voice preview ---------------------------------------------------
    def _preview_path(self, state, voice: str) -> Path | None:
        try:
            from .live_voice.manager import global_home
            folder = global_home(Path(state["home"])) / "voice" / "previews"
        except Exception:  # health: allow BLE001 -- plain unavailable note
            return None
        for suffix in (".ogg", ".mp3", ".wav"):
            candidate = folder / f"{voice}{suffix}"
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        return folder / f"{voice}.ogg"

    async def _send_voice_preview(self, state, source, voice: str) -> str:
        """Send a NEW notice: voice detail caption + preview voice note."""
        path = self._preview_path(state, voice)
        if path is None:
            return "Voice preview is unavailable on this host."
        if not path.is_file():
            reason = await self._generate_preview(state, voice, path)
            # A wav fallback may have landed beside the ogg target.
            cached = self._preview_path(state, voice)
            if cached is not None and cached.is_file():
                path = cached
            elif reason:
                return f"Preview for {voice} could not be generated: {reason}"
        label = gender = ""
        for v_label, v_name, v_gender in self._voices():
            if v_name == voice:
                label, gender = v_label, v_gender
                break
        detail = " · ".join(part for part in (label, gender) if part)
        caption = (f"{voice} preview" + (f" — {detail}" if detail else "")
                   + ".\nHear it first, then Set voice on the detail card.")
        try:
            if path.suffix == ".wav" and callable(
                    getattr(self.adapter, "send_audio", None)):
                await self.adapter.send_audio(
                    str(source.chat_id), str(path), caption=caption)
            elif callable(getattr(self.adapter, "send_voice", None)):
                await self.adapter.send_voice(
                    str(source.chat_id), str(path), caption=caption)
            else:
                await self.adapter._client.send_file(
                    self.adapter._peer_for(source.chat_id), str(path),
                    voice_note=path.suffix != ".wav", caption=caption)
        except Exception:  # health: allow BLE001 -- plain note, no detail
            logger.warning("Voice preview send failed", exc_info=True)
            return f"Preview for {voice} could not be sent here."
        return f"Preview sent for {voice}."

    async def _generate_preview(self, state, voice: str, path: Path) -> str:
        """One short Live sample cached under voice/previews/.

        Returns "" on success, else a plain reason (quota, timeout, no
        transport) for the card. Uses the selected transport: Luvi
        (mint model auto-used by the client) or Gemini, with the
        client's quota fallback to the other side. No ffmpeg on the
        host is not a blocker: the sample caches as wav instead.
        Key/token never logged.
        """
        try:
            from .live_voice.gemini_live import (
                GeminiLiveClient, GeminiLiveConfig, GeminiLiveError)
            from .live_voice.manager import gemini_api_key, token_url
            cfg = self._cfg(state["home"])
            key = gemini_api_key(cfg)
            mint = token_url(cfg)  # "" when transport is Gemini
            if not key and not mint:
                return "no Luvi or Gemini transport is configured."

            async def _no_tool(name, args):
                return ""

            client = GeminiLiveClient(GeminiLiveConfig(
                api_key=key, model=self._model(cfg), voice=voice,
                system_instruction="You are a voice preview. Speak only "
                                   "the requested line, warmly.",
                token_url=mint), _no_tool)
            pcm = bytearray()
            try:
                await asyncio.wait_for(client.open(), 20)
                await client.send_turn(
                    f"Say exactly: Hi, I am {voice}. This is how I "
                    "sound in a voice chat. Tap Set voice if you "
                    "want me on the next call.")

                async def _collect():
                    async for event in client.events():
                        if event.kind == "audio":
                            pcm.extend(event.pcm)
                            if len(pcm) >= 24000 * 2 * 25:  # 25s cap
                                return
                        elif event.kind == "turn_complete" and pcm:
                            return
                try:
                    await asyncio.wait_for(_collect(), 30)
                except (TimeoutError, asyncio.TimeoutError):
                    if not pcm:
                        raise
                    # Audio arrived but no turn_complete (socket drop
                    # mid-sample): keep what we heard, do not discard.
                    logger.warning(
                        "Voice preview sample ended without "
                        "turn_complete; using %d PCM bytes", len(pcm))
            finally:
                await client.close()
            if not pcm:
                return "the model sent no audio for the sample."
            await asyncio.to_thread(
                path.parent.mkdir, parents=True, exist_ok=True)
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg:
                proc = await asyncio.create_subprocess_exec(
                    ffmpeg, "-y", "-f", "s16le", "-ar", "24000", "-ac", "1",
                    "-i", "pipe:0", "-c:a", "libopus", str(path),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL)
                await asyncio.wait_for(proc.communicate(bytes(pcm)), 30)
                if proc.returncode == 0 and await asyncio.to_thread(
                        lambda: path.is_file() and path.stat().st_size > 0):
                    return ""
                logger.warning("Voice preview ffmpeg encode failed; "
                               "falling back to wav")
            wav_path = path.with_suffix(".wav")
            await asyncio.to_thread(self._write_wav, wav_path, bytes(pcm))
            return "" if wav_path.stat().st_size > 0 else \
                "the sample could not be saved on this host."
        except GeminiLiveError as exc:
            logger.warning("Voice preview generation failed: %s", exc)
            if getattr(exc, "quota", False):
                return ("quota exceeded on the Luvi/Gemini transport "
                        "(a live call may be using it). Try again "
                        "after the call, or switch transport.")
            return "the Live transport refused the sample session."
        except (TimeoutError, asyncio.TimeoutError):
            logger.warning("Voice preview generation timed out")
            return "the sample session timed out. Try again."
        except Exception:  # health: allow BLE001 -- plain reason; never log key
            logger.warning("Voice preview generation failed", exc_info=True)
            return "generation failed on this host (see gateway log)."

    @staticmethod
    def _write_wav(path: Path, pcm: bytes) -> None:
        import wave
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(24000)
            wav.writeframes(pcm)

    async def _toggle_action(self, state, source, argument):
        if argument not in _BEHAVIOUR_KEYS:
            await self._render_behaviour(state, note="This action is unavailable.")
            return
        cfg = self._cfg(state["home"])
        enabled = not self._behaviour(cfg)[argument]
        await asyncio.to_thread(
            self._write, state["home"], None, {argument: enabled})
        label = next(label for key, label, _d, _desc in _BEHAVIOUR
                     if key == argument)
        await self._render_behaviour(
            state, note=f"{label} {'on' if enabled else 'off'}.")

    async def _personal_action(self, state, source, argument):
        if not state.get("lv_from_personal"):
            await self._render_home(state, note="This action is unavailable.")
            return
        settings_ui = getattr(self.adapter, "_settings_ui", None)
        if not callable(settings_ui):
            await self._render_home(state, note="Personal settings are unavailable.")
            return
        await settings_ui().open(
            source, message_id=state["message_id"],
            invocation_message_id=state.get("invocation_message_id"))
        self._drop_state(state["id"])

    # --- views -------------------------------------------------------------------
    def _session_value(self, state, cfg, status) -> str:
        probe = state.get("lv_probe") or {}
        if probe.get("session_authorized") and probe.get("assistant"):
            return f"Authorized as {_plain(probe['assistant'], 80)}"
        if probe.get("session_authorized"):
            return "Authorized"
        if probe.get("session_authorized") is False:
            return "Saved — not authorized"
        return "Saved — not tested" if self._session_saved(state, cfg, status) \
            else "Not saved"

    def _home_view(self, state, note=""):
        state["lv_view"] = "home"
        cfg = self._cfg(state["home"])
        status = self._status()
        transport = self._transport(cfg, status)
        present = self._credential_present(cfg, transport, status)
        behaviour = self._behaviour(cfg)
        on = [label for key, label, _d, _desc in _BEHAVIOUR if behaviour[key]]
        features = self._features(cfg)
        features_on = [label for key, label, _d, _desc, _b in _FEATURES
                       if features[key]]
        live_state = _plain((status or {}).get("state"), 40) or "unknown"
        running = live_state in {"live", "running", "joining"}
        if status is None:
            status_value = "Manager unavailable — config only"
        elif running:
            title = _plain(status.get("chat_title"), 80)
            status_value = f"Running{(' in ' + title) if title else ''}"
        elif status.get("ready"):
            status_value = f"{live_state} · ready"
        else:
            status_value = f"{live_state} · not ready"
        last_test = self._last_self_test(cfg)
        if last_test:
            status_value += f" · Last test: {last_test}"
        rows: list[tuple[str, str, str, str]] = [
            ("Status", status_value, "",
             self._badge("running" if running else "idle")),
            ("Assistant session", self._session_value(state, cfg, status), "", ""),
            ("Transport",
             f"{self._transport_label(transport)} · "
             f"{'credential present' if present else 'credential absent'}",
             "", self._badge("new")),
            ("Model", self._model(cfg), "", self._badge("new")),
            ("Voice", self._voice(cfg), "", ""),
            ("Persona", self._persona_label(self._persona(cfg)), "",
             self._badge("new")),
            ("Behaviour", ", ".join(on) if on else "All off", "", ""),
            ("Features", ", ".join(features_on) if features_on else "All off",
             "", self._badge("new")),
            ("Guide", "A-to-Z, plain text", "", ""),
        ]
        shown = self._filtered(state, "home", rows)
        if note:
            shown = [*shown, ("Status note", note, "", "")]
        if not shown:
            shown = [("Search", "No settings rows match this search.", "", "")]
        text = settings_page_html(
            "Live Voice",
            "Hermes talks in a group voice chat; Gemini Live is only "
            "the ears and mouth. Owner-only, in groups and DM.",
            shown, actions=False)
        b = lambda label, action, style=None: self._button(state, label, action, style)
        model_short = self._model(cfg).removeprefix("gemini-")
        keyboard = [
            [b(f"Session · {'Saved' if self._session_saved(state, cfg, status) else 'Not saved'}",
               "session"),
             b(f"Transport · {self._transport_label(transport)}", "transport")],
            [b(f"Model · {model_short}", "model:0"),
             b(f"Voice · {self._voice(cfg)}", "voice:0")],
            [b(f"Persona · {self._persona_label(self._persona(cfg))}", "persona"),
             b(f"Behaviour · {len(on)} on", "behaviour")],
            [b(f"Features · {', '.join(features_on) if features_on else 'All off'}",
               "features"),
             b("Guide", "guide")],
            *self._search_rows(state, "home"),
        ]
        if state.get("lv_from_personal"):
            keyboard.append([b("← Back to settings", "personal", "primary")])
        keyboard.append([b("Close", "close", "danger")])
        return text, inline_markup(keyboard)

    async def _render_home(self, state, note=""):
        text, markup = self._home_view(state, note=note)
        await self._edit(state, text, markup)

    async def _render_session(self, state, note=""):
        state["lv_view"] = "session"
        cfg = self._cfg(state["home"])
        status = self._status()
        probe = state.get("lv_probe") or {}
        authorized = probe.get("session_authorized")
        rows = [
            ("Saved", "Yes" if self._session_saved(state, cfg, status) else "No", "", ""),
            ("Authorized",
             "Yes" if authorized else "No" if authorized is False else "Not tested",
             "", ""),
            ("Assistant", _plain(probe.get("assistant"), 80) or "—", "", ""),
        ]
        if note:
            rows.append(("Status note", note, "", ""))
        text = settings_page_html(
            "Assistant session",
            "A bot cannot join a group call, so Live Voice joins as "
            "this user account. The string session is write-only here.",
            rows, actions=False)
        keyboard = [
            [self._button(state, "Replace string session", "input:session")],
            [self._button(state, "Test session", "test-session", "primary")],
            *self._nav(state),
        ]
        await self._edit(state, text, inline_markup(keyboard))

    async def _render_transport(self, state, note=""):
        state["lv_view"] = "transport"
        cfg = self._cfg(state["home"])
        status = self._status()
        selected = self._transport(cfg, status)
        ordered = sorted(_TRANSPORTS, key=lambda item: item[0] != selected)
        rows: list[tuple[str, str, str, str]] = []
        for value, label, description in ordered:
            present = self._credential_present(cfg, value, status)
            rows.append((
                label,
                f"{'Selected · ' if value == selected else ''}"
                f"{'credential present' if present else 'credential absent'} — "
                f"{description}",
                "",
                self._badge("current") if value == selected else ""))
        rows.append((
            "Gemini API key",
            "Saved" if cfg.get("gemini_api_key") else
            "Host key present" if (status or {}).get("gemini_key_present")
            else "Absent", "", ""))
        rows.append((
            "Luvi token URL", "Saved" if cfg.get("token_url") else "Absent", "", ""))
        last = str((status or {}).get("last_transport") or "")
        if last and last != selected:
            rows.append((
                "Last session used",
                f"{self._transport_label(last)} — the selected transport "
                "applies on the next join.", "", ""))
        rows.append(("Model", self._model(cfg), "", ""))
        if note:
            rows.append(("Status note", note, "", ""))
        text = settings_page_html(
            "Transport",
            "How Live Voice authenticates to Gemini Live. The "
            "selected transport is first. Credentials are write-only.",
            rows, actions=False)
        keyboard = [
            [self._button(state, f"{label} · Current" if value == selected
                          else f"Use {label}", f"transport-select:{value}",
                          "success" if value == selected else None)
             for value, label, _desc in ordered],
            [self._button(state, "Add or change Gemini API key", "input:api-key")],
            [self._button(state, "Add or change Luvi token URL", "input:token-url")],
            *self._nav(state),
        ]
        await self._edit(state, text, inline_markup(keyboard))

    async def _render_model(self, state, note="", page=0):
        state["lv_view"] = "model"
        cfg = self._cfg(state["home"])
        selected = self._model(cfg)
        models = self._models()
        ordered = sorted(enumerate(models), key=lambda item: item[1] != selected)
        entries = []
        for index, model in ordered:
            kind, fact = _MODEL_INFO.get(
                model, ("standard",
                        "Exact free limits are not documented in this repo."))
            row = (model,
                   f"{'Current · ' if model == selected else ''}{kind} — {fact}",
                   "",
                   self._badge("current") if model == selected else "")
            button = [self._button(
                state, model, f"model-select:{index}",
                "success" if model == selected else None)]
            entries.append((row, button))
        shown = [entry for entry in entries
                 if entry[0] in self._filtered(state, "model",
                                               [e[0] for e in entries])]
        page_entries, page, pages = self._page_slice(shown, page)
        page_rows = [row for row, _button in page_entries]
        if note:
            page_rows = [*page_rows, ("Status note", note, "", "")]
        if not page_rows:
            page_rows = [("Search", "No models match this search.", "", "")]
        text = settings_page_html(
            "Model",
            "Gemini Live and Luvi token models with type and plain "
            "facts. The selected model is first, in green; tap "
            "another model name to change.",
            page_rows, page=page + 1, pages=pages, actions=False)
        keyboard = [
            *[button for _row, button in page_entries],
            *self._pager(state, "model", page, pages),
            *self._search_rows(state, "model"),
            *self._nav(state),
        ]
        await self._edit(state, text, inline_markup(keyboard))

    async def _render_voice(self, state, note="", page=0):
        state["lv_view"] = "voice"
        cfg = self._cfg(state["home"])
        selected = self._voice(cfg)
        voices = self._voices()
        ordered = sorted(enumerate(voices), key=lambda item: item[1][1] != selected)
        entries = []
        for index, (label, name, gender) in ordered:
            row = (f"{name} — {label} · {gender}",
                   "Current voice" if name == selected else f"Preset {index + 1}",
                   "",
                   self._badge("current") if name == selected else "")
            button = [
                self._button(state, name, f"voice-detail:{index}",
                             "success" if name == selected else None),
                self._button(state, "▶ Preview", f"voice-preview:{index}",
                             "primary"),
            ]
            entries.append((row, button))
        shown = [entry for entry in entries
                 if entry[0] in self._filtered(state, "voice",
                                               [e[0] for e in entries])]
        page_entries, page, pages = self._page_slice(shown, page)
        page_rows = [row for row, _button in page_entries]
        if note:
            page_rows = [*page_rows, ("Status note", note, "", "")]
        if not page_rows:
            page_rows = [("Search", "No voices match this search.", "", "")]
        text = settings_page_html(
            "Voice",
            "Prebuilt Gemini voices. The selected voice is first; "
            "tap ▶ Preview to hear a voice, then Set it from its detail.",
            page_rows, page=page + 1, pages=pages, actions=False)
        # One row per voice: name (detail/Set) beside ▶ Preview, so a
        # sample is one tap from the list and Set stays on the detail.
        keyboard = [button for _row, button in page_entries]
        keyboard += [
            *self._pager(state, "voice", page, pages),
            *self._search_rows(state, "voice"),
            *self._nav(state),
        ]
        await self._edit(state, text, inline_markup(keyboard))

    async def _render_voice_detail(self, state, index, note=""):
        state["lv_view"] = "voice"
        voices = self._voices()
        if not 0 <= index < len(voices):
            await self._render_voice(state, note="That voice is no longer available.")
            return
        label, name, gender = voices[index]
        selected = self._voice(self._cfg(state["home"]))
        rows = [
            (name, f"{label} · {gender} · Preset {index + 1}", "",
             self._badge("current") if name == selected else ""),
            ("Status", "Current voice" if name == selected else "Not selected",
             "", ""),
        ]
        if note:
            rows.append(("Status note", note, "", ""))
        text = settings_page_html(
            "Voice",
            "▶ Preview sends a sample voice note below. Set uses "
            "this voice from the next call.",
            rows, actions=False)
        keyboard = [
            [self._button(state, "Preview", f"voice-preview:{index}", "primary"),
             self._button(state, "Set voice", f"voice-select:{index}",
                          "success" if name != selected else None)],
            [self._button(state, "← Back to voices", "voice:0", "primary")],
            [self._button(state, "Close", "close", "danger")],
        ]
        await self._edit(state, text, inline_markup(keyboard))

    async def _render_persona(self, state, note=""):
        state["lv_view"] = "persona"
        cfg = self._cfg(state["home"])
        selected = self._persona(cfg)
        texts = cfg.get("persona_texts") if isinstance(
            cfg.get("persona_texts"), dict) else {}
        ordered = sorted(_PERSONAS, key=lambda item: item[0] != selected)
        entries = []
        for key, label, description in ordered:
            edited = " · edited" if str(texts.get(key) or "").strip() else ""
            row = (label,
                   f"{'Current · ' if key == selected else ''}{description}{edited}",
                   "",
                   self._badge("current") if key == selected else "")
            buttons = [
                self._button(state, f"{label} · Current" if key == selected
                             else label, f"persona-select:{key}",
                             "success" if key == selected else None),
                self._button(state, f"Edit {label}", f"persona-edit:{key}"),
            ]
            entries.append((row, buttons))
        shown = [entry for entry in entries
                 if entry[0] in self._filtered(state, "persona",
                                               [e[0] for e in entries])]
        rows = [row for row, _buttons in shown]
        if note:
            rows = [*rows, ("Status note", note, "", "")]
        if not rows:
            rows = [("Search", "No personas match this search.", "", "")]
        text = settings_page_html(
            "Persona",
            "How the voice talks. The selected persona is first; "
            "tap another to change, Edit to replace its text.",
            rows, actions=False)
        keyboard = [
            *[buttons for _row, buttons in shown],
            *self._search_rows(state, "persona"),
            *self._nav(state),
        ]
        await self._edit(state, text, inline_markup(keyboard))

    async def _render_behaviour(self, state, note=""):
        state["lv_view"] = "behaviour"
        cfg = self._cfg(state["home"])
        behaviour = self._behaviour(cfg)
        entries = []
        for key, label, _default, description in _BEHAVIOUR:
            enabled = behaviour[key]
            row = (label, f"{'On' if enabled else 'Off'} — {description}", "", "")
            button = [self._button(
                state, f"{label} · {'On' if enabled else 'Off'}",
                f"toggle:{key}", "danger" if enabled else "success")]
            entries.append((row, button))
        minutes = self._max_minutes(cfg)
        shown_minutes = int(minutes) if float(minutes).is_integer() else minutes
        entries.append((("Maximum call length", f"{shown_minutes} minutes", "", ""),
                        [self._button(state, "Change maximum call length",
                                      "input:max-minutes")]))
        shown = [entry for entry in entries
                 if entry[0] in self._filtered(state, "behaviour",
                                               [e[0] for e in entries])]
        rows = [row for row, _button in shown]
        if note:
            rows = [*rows, ("Status note", note, "", "")]
        if not rows:
            rows = [("Search", "No behaviour rows match this search.", "", "")]
        text = settings_page_html(
            "Behaviour",
            "How Live Voice behaves in the call. Changes save "
            "immediately and apply to the next call.",
            rows, actions=False)
        keyboard = [
            *[button for _row, button in shown],
            *self._search_rows(state, "behaviour"),
            *self._nav(state),
        ]
        await self._edit(state, text, inline_markup(keyboard))

    async def _render_features(self, state, note=""):
        state["lv_view"] = "features"
        cfg = self._cfg(state["home"])
        features = self._features(cfg)
        entries = []
        for key, label, _default, description, badge in _FEATURES:
            enabled = features[key]
            row = (label, f"{'On' if enabled else 'Off'} — {description}", "",
                   self._badge(badge) if badge else "")
            button = [self._button(
                state, f"{label} · {'On' if enabled else 'Off'}",
                f"feature-toggle:{key}", "danger" if enabled else "success")]
            entries.append((row, button))
        language = _plain(cfg.get("translate_language"), 40) or "Not set"
        entries.append((("Translate language", language, "", ""),
                        [self._button(state, "Change translate language",
                                      "input:translate-language")]))
        shown = [entry for entry in entries
                 if entry[0] in self._filtered(state, "features",
                                               [e[0] for e in entries])]
        rows = [row for row, _button in shown]
        if note:
            rows = [*rows, ("Status note", note, "", "")]
        if not rows:
            rows = [("Search", "No feature rows match this search.", "", "")]
        text = settings_page_html(
            "Features",
            "Grounding, translation and beta toggles. Changes save "
            "immediately and apply to the next call.",
            rows, actions=False)
        keyboard = [
            *[button for _row, button in shown],
            *self._search_rows(state, "features"),
            *self._nav(state),
        ]
        await self._edit(state, text, inline_markup(keyboard))

    async def _render_guide(self, state, note=""):
        state["lv_view"] = "guide"
        parts = ["<h1>Live Voice guide</h1>"]
        if note:
            parts.append(f"<p>{escape(note)}</p>")
        for title, body in _GUIDE:
            parts.append(f"<h2>{escape(title)}</h2><p>{escape(body)}</p>")
        parts.append(f"<hr />{rich_page_footer(1, 1, len(_GUIDE))}")
        await self._edit(state, "".join(parts), inline_markup(self._nav(state)))
