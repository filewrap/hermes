"""Live voice manager: Hermes decides join/leave; Gemini only talks.

State machine: idle -> joining -> live -> leaving -> idle. One voice
chat at a time. The assistant user session is only the door key into
the call (a bot account cannot join a group call); identity, memory,
tools and approvals all stay in Hermes. ``ask_hermes`` runs a normal
Hermes turn in the same session as the text chat.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .audio import CALL_FRAME_BYTES, call_to_gemini, gemini_to_call, pcm_level
from .gemini_live import (
    TRANSLATE_MODEL, GeminiLiveClient, GeminiLiveConfig, GeminiLiveError,
    LiveEvent, is_quota_error, resolve_model,
)
from .prompt import (
    ALL_TOOL_DECLARATIONS, DEFAULT_PERSONA_NAME, build_brief,
    build_system_instruction, resolve_persona_key, resolve_voice,
)
from .vc_bridge import (
    VIDEO_AVAILABLE, VcBridge, VcBridgeUnavailable, bridge_blocked_reason,
    video_blocked_reason,
)
from .local_pipeline import (
    LocalVoiceConfig, LocalVoiceError, LocalVoicePipeline, classify_turn,
)
from .video import VcVideoFrame, VcVideoPipeline

log = logging.getLogger(__name__)

AskHermes = Callable[[str, str], Awaitable[str]]
Notice = Callable[[str], Awaitable[None]]

# Text-side vc_* actor (execute_vc_tool): the Telegram user whose text
# turn asked. Owner guards read it instead of the voice speaker, so a
# text request can never borrow a speaker's identity (or vice versa).
_TEXT_ACTOR: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "live_voice_text_actor", default=None)

# Turn shaping ported from Parlay's session manager: a 200 ms silence
# gap before each reply so it does not start on top of the speaker,
# and a 200 ms jitter cushion held before playout so bursty native
# audio does not shatter. Speaking announcements throttle to 30 s.
_GAP_BYTES = CALL_FRAME_BYTES * 20
_CUSHION_BYTES = CALL_FRAME_BYTES * 20
_ANNOUNCE_THROTTLE_S = 30.0
_TRANSCRIPT_POST_THROTTLE_S = 5.0

# voice_live.behaviour toggles (settings UI persists them; read once at
# join so a mid-call settings change applies to the next call, never
# half-applies to the running one). Defaults are the pre-settings
# behaviour: everything on except posting the transcript to chat.
BEHAVIOUR_DEFAULTS: dict[str, bool] = {
    "greet_on_join": True,
    "in_call_messages": True,
    "self_mute": True,
    "barge_in": True,
    "transcript_save": True,
    "transcript_post": False,
    "announce_participants": True,
}

_SPEAKER_CONTEXT_THROTTLE_S = 5.0
_NAME_TRIGGER_WINDOW_S = 30.0
_PARTICIPANT_POLL_S = 30.0


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off", ""):
            return False
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def behaviour_of(cfg: dict[str, Any]) -> dict[str, bool]:
    """Resolve ``voice_live.behaviour`` against the defaults."""
    raw = cfg.get("behaviour") if isinstance(cfg, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    return {key: _as_bool(raw.get(key), default)
            for key, default in BEHAVIOUR_DEFAULTS.items()}


def owner_ids(cfg: dict[str, Any]) -> set[int]:
    """Owner user ids: voice_live.owner_id(s) config, else the host's
    existing OWNER_TELEGRAM_ID resolution (mongo_multiuser / root .env).
    Empty when the host never configured an owner."""
    ids: set[int] = set()
    raw = cfg.get("owner_ids") or cfg.get("owner_id")
    for value in raw if isinstance(raw, (list, tuple)) else [raw]:
        if str(value or "").strip().isdigit():
            ids.add(int(str(value).strip()))
    if ids:
        return ids
    try:
        from gateway.mongo_multiuser import owner_user_id
        value = owner_user_id(global_home())
        if str(value).isdigit():
            ids.add(int(value))
    except Exception:  # health: allow BLE001 -- owner may be unconfigured
        log.debug("live voice owner lookup failed", exc_info=True)
    if not ids:
        value = _global_secret("OWNER_TELEGRAM_ID")
        if value.isdigit():
            ids.add(int(value))
    return ids


def _owner_chats(cfg: dict[str, Any]) -> set[int]:
    raw = cfg.get("owner_chats") or cfg.get("owner_chat_id")
    out: set[int] = set()
    for value in raw if isinstance(raw, (list, tuple)) else [raw]:
        try:
            out.add(int(str(value).strip()))
        except (TypeError, ValueError):
            pass
    return out


class LiveVoiceError(RuntimeError):
    """Plain, user-facing live-voice failure."""


def global_home(home: Path | None = None) -> Path:
    """Hermes root home, never a tenant/profile home.

    Live voice is global: one assistant session, one config, reachable
    from every chat the assistant joined. Profile homes
    (``profiles/gc-<chat>``) must not shadow it (proven live
    2026-12-08: /live in a group looked for the session under the
    group profile and found nothing).
    """
    from hermes_constants import get_default_hermes_root, get_hermes_home
    return get_default_hermes_root(home=home or get_hermes_home())


def _config() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config_readonly
        cfg = load_config_readonly() or {}
    except Exception:  # health: allow BLE001 -- config absence means defaults
        cfg = {}
    section = cfg.get("voice_live") if isinstance(cfg, dict) else None
    merged = dict(section) if isinstance(section, dict) else {}
    try:
        from hermes_cli.config import read_user_config_raw
        root_cfg = read_user_config_raw(global_home() / "config.yaml")
        root_section = root_cfg.get("voice_live") if isinstance(root_cfg, dict) else None
        if isinstance(root_section, dict):
            merged.update(root_section)  # global config wins over profile
    except Exception:  # health: allow BLE001 -- profile section already read
        log.debug("live voice global config read failed", exc_info=True)
    return merged


def session_path(home: Path, cfg: dict[str, Any]) -> Path:
    raw = str(cfg.get("assistant_session") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return home / "voice" / "assistant.session"


def _global_secret(name: str) -> str:
    """Secret from scope, falling back to the global root ``.env``.

    Live voice is global, but ``get_secret`` reads the active profile's
    ``.env``; the assistant session string lives in the root ``.env``
    only, so a group-profile /live found nothing (proven live
    2026-12-08). Root fallback makes every chat see the same session.
    """
    from agent.secret_scope import get_secret
    value = (get_secret(name, "") or "").strip()
    if value:
        return value
    try:
        for line in (global_home() / ".env").read_text(
                encoding="utf-8", errors="ignore").splitlines():
            key, sep, raw = line.partition("=")
            if sep and key.strip() == name:
                return raw.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def session_string(cfg: dict[str, Any]) -> str:
    """Portable alternative to the session file: a Telethon string session.

    Config ``voice_live.assistant_session_string`` or the
    ``TELEGRAM_ASSISTANT_SESSION_STRING`` secret. When set it wins over
    the file, so moving hosts is paste-and-start. Never logged.
    """
    from agent.secret_scope import get_secret
    return str(cfg.get("assistant_session_string")
               or _global_secret("TELEGRAM_ASSISTANT_SESSION_STRING")
               or "").strip()


def gemini_api_key(cfg: dict[str, Any]) -> str:
    """Reuse the host's existing Google/Gemini key; config only overrides.

    Canonical secret is GOOGLE_API_KEY (GEMINI_API_KEY alias) — the same
    pair the google model provider reads, so a host already set up for
    Gemini needs no second key for live voice.
    """
    from agent.secret_scope import get_secret
    return str(cfg.get("gemini_api_key")
               or _global_secret("GOOGLE_API_KEY")
               or _global_secret("GEMINI_API_KEY")
               or "").strip()


def token_url(cfg: dict[str, Any], *, for_fallback: bool = False) -> str:
    """Ephemeral-token mint endpoint, when configured.

    Config ``voice_live.token_url`` or the ``GEMINI_LIVE_TOKEN_URL``
    secret. When set, live voice mints tokens from that deployment
    endpoint (token.py, ported from Parlay) instead of using an API
    key. Never logged.
    """
    if not for_fallback and str(cfg.get("transport") or "").strip() == "api_key":
        return ""
    from agent.secret_scope import get_secret
    return str(cfg.get("token_url")
               or _global_secret("GEMINI_LIVE_TOKEN_URL")
               or "").strip()


def speakable(text: str, *, limit: int = 1200) -> str:
    """Strip markdown so the spoken answer sounds like speech."""
    text = re.sub(r"```.*?```", " (code posted in chat) ", text, flags=re.DOTALL)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"[*_`#>]+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


class LiveVoiceManager:
    """Owns the one live voice session, if any."""

    def __init__(
        self,
        *,
        home: Path | None = None,
        bridge_factory: Callable[..., Any] | None = None,
        gemini_factory: Callable[..., Any] | None = None,
        client_factory: Callable[[Any], Awaitable[Any]] | None = None,
    ) -> None:
        self._home = home
        self._bridge_factory = bridge_factory or VcBridge
        self._gemini_factory = gemini_factory or GeminiLiveClient
        self._client_factory = client_factory
        self.state = "idle"
        self.chat_id: int | None = None
        self.chat_title = ""
        self.started_at: float | None = None
        self.participants: dict[int, str] = {}
        self.transcript: list[dict[str, str]] = []
        self._bridge: Any = None
        self._gemini: Any = None
        self._local: LocalVoicePipeline | None = None
        self._pipeline = "gemini"
        self._memory_brief = ""
        self._assistant: Any = None
        self._ask_hermes: AskHermes | None = None
        self._playback = bytearray()
        self._tasks: list[asyncio.Task[Any]] = []
        self._lock = asyncio.Lock()
        self._ask_lock = asyncio.Lock()
        self._speaker_name = ""
        self._background: set[asyncio.Task[Any]] = set()
        self._on_loss: Notice | None = None
        self._on_speaking: Notice | None = None
        self._on_joined: Notice | None = None
        self._on_heard: Notice | None = None
        self._on_left: Notice | None = None
        self._on_transcript: Notice | None = None
        self._behaviour: dict[str, bool] = dict(BEHAVIOUR_DEFAULTS)
        self._transcript_post_buffer = ""
        self._last_transcript_post = 0.0
        self._transcript_flush_pending = False
        self._last_heard_notice = 0.0
        self._turn_active = False
        self._primed = False
        self._ready = False
        self._last_announce = 0.0
        self._recorded_count = 0
        self._gemini_audio_count = 0
        # Ordered inbound path (Parlay capture queue): one sender task, so
        # frames reach Gemini in arrival order; bounded at 400 ms, oldest
        # dropped on overflow, never blocking the call callback.
        self._inbound: asyncio.Queue[bytes] = asyncio.Queue(maxsize=40)
        self._inbound_dropped = 0
        self._level_peak = 0
        self._level_rms_max = 0
        self._call_ref: Any = None
        self._last_heard_note = 0.0
        self._private_call = False
        self._cfg: dict[str, Any] = {}
        self._assistant_id: int | None = None
        self._speaker_id: int | None = None
        self._last_speaker_context = 0.0
        self._persona_key = "default"
        self._persona_name = DEFAULT_PERSONA_NAME
        self._name_trigger = False
        self._reply_window_until = 0.0
        self._input_buffer = ""
        self._translate_mode = False
        self._participants_baselined = False
        self._muted_participants: set[int] = set()
        # Vision snapshot for the running call (voice_live.vision,
        # default off; read at join like the behaviour toggles).
        self._vision = False
        self._video_pipeline: VcVideoPipeline | None = None
        # Last connect outcome, for the status/test card: which
        # transport actually carried the session and quota state.
        self._last_transport = ""
        self._last_model = ""
        self._quota_state = ""
        self._last_join_error = ""

    def _spawn(self, coro: Any) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            coro.close()  # no loop (tests): side-effect notices skipped
            return
        task = asyncio.create_task(coro)
        self._background.add(task)

        def _done(done_task: asyncio.Task[Any]) -> None:
            self._background.discard(done_task)
            if not done_task.cancelled() and done_task.exception() is not None:
                log.warning("live voice background task failed",
                            exc_info=done_task.exception())

        task.add_done_callback(_done)

    # --- readiness ---------------------------------------------------------
    def _resolve_home(self) -> Path:
        if self._home is not None:
            return self._home
        return global_home()

    def readiness(self) -> str | None:
        """None when ready; otherwise the plain reason it cannot start."""
        cfg = _config()
        path = session_path(self._resolve_home(), cfg)
        if not session_string(cfg) and not path.exists():
            return ("No assistant session is saved yet. Set "
                    "TELEGRAM_ASSISTANT_SESSION_STRING (or "
                    "voice_live.assistant_session_string), or save the user "
                    f"session file at {path}; then restart Hermes and live "
                    "voice adapts automatically.")
        if str(cfg.get("pipeline") or "gemini").strip().lower() == "local":
            local_cfg = LocalVoiceConfig.from_cfg(cfg)
            if not local_cfg.enabled:
                return ("Local voice pipeline is beta and off. Set "
                        "voice_live.local.enabled: true to use it.")
            missing = local_cfg.missing_services()
            if missing:
                return ("Local voice pipeline needs " + " and ".join(missing) +
                        " (voice_live.local.asr_url / tts_url, or "
                        "HERMES_VOICE_ASR_URL / HERMES_VOICE_TTS_URL). "
                        "No silent fallback to Gemini.")
            return None
        if not gemini_api_key(cfg) and not token_url(cfg):
            return ("No Google/Gemini API key found on this host. Live voice "
                    "reuses GOOGLE_API_KEY (or GEMINI_API_KEY); set one, or "
                    "voice_live.gemini_api_key / voice_live.token_url in "
                    "config.yaml, then try again.")
        return None

    def status(self) -> dict[str, Any]:
        cfg = _config()
        blocked = self.readiness()
        return {
            "state": self.state,
            "chat_id": self.chat_id,
            "chat_title": self.chat_title,
            "started_at": self.started_at,
            "participants": sorted(self.participants.values()),
            "speaking": self._turn_active,
            "ready": blocked is None,
            "blocked_reason": blocked,
            "session_saved": bool(session_string(cfg)) or
                session_path(self._resolve_home(), cfg).exists(),
            "gemini_key_present": bool(gemini_api_key(cfg)),
            "token_url_present": bool(token_url(cfg)),
            "last_transport": self._last_transport,
            # Actual model of the last session (mint-returned model
            # on token transport); empty until a session connects,
            # status enrichment then fills the selected model.
            "model": self._last_model,
            "quota_state": self._quota_state,
            "last_join_error": self._last_join_error,
            # Effective toggles: the join-time snapshot while a call is
            # up, the configured values while idle.
            "behaviour": (dict(self._behaviour) if self.state != "idle"
                          else behaviour_of(cfg)),
            "persona": (self._persona_key if self.state != "idle"
                        else resolve_persona_key(str(cfg.get("persona") or ""))),
            "persona_name": self._persona_name,
            "grounding": _as_bool(cfg.get("grounding"), False),
            "pipeline": (self._pipeline if self.state != "idle" else str(cfg.get("pipeline") or "gemini").strip().lower()),
            "translate_mode": _as_bool(cfg.get("translate_mode"), False),
            "translate_language": str(cfg.get("translate_language") or ""),
            "name_trigger": _as_bool(cfg.get("name_trigger"), False),
            "auto_join": _as_bool(cfg.get("auto_join"), False),
            "vision": (self._vision if self.state != "idle"
                       else _as_bool(cfg.get("vision"), False)),
            "video_available": VIDEO_AVAILABLE,
            "video_blocked_reason": None if VIDEO_AVAILABLE else video_blocked_reason(),
            "video_frames_sent": (self._video_pipeline.sent
                                  if self._video_pipeline else 0),
            "schedules": self.list_schedules(),
        }

    async def probe_status(self) -> dict[str, Any]:
        """Status plus a real session test: connect and ask Telegram.

        ``/live status`` is the owner's session test, so it must prove the
        saved assistant session is actually authorized, not merely that a
        file/string exists. Also reports the voice-extra state. Never
        joins a call and never prints the session or key.
        """
        result = self.status()
        result["bridge_blocked_reason"] = (
            bridge_blocked_reason() if self._bridge_factory is VcBridge
            else None)
        result["session_authorized"] = None
        result["assistant"] = ""
        result["session_error"] = ""
        if self.state == "live":
            result["session_authorized"] = True
            return result
        if result["blocked_reason"]:
            result["ready"] = False
            return result
        client = None
        try:
            client = await asyncio.wait_for(
                self._make_assistant_client(_config(), require_auth=False),
                timeout=30)
            authorized = bool(await asyncio.wait_for(
                client.is_user_authorized(), timeout=30))
            result["session_authorized"] = authorized
            if authorized:
                me = await asyncio.wait_for(client.get_me(), timeout=30)
                username = str(getattr(me, "username", "") or "")
                name = str(getattr(me, "first_name", "") or "")
                result["assistant"] = (
                    f"@{username}" if username else name)
                result["assistant_id"] = getattr(me, "id", None)
        except LiveVoiceError as exc:
            result["session_authorized"] = False
            result["session_error"] = str(exc)
        except Exception as exc:  # health: allow BLE001 -- plain probe result
            result["session_authorized"] = False
            result["session_error"] = (
                f"Session check failed: {type(exc).__name__}.")
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:  # health: allow BLE001 -- probe cleanup
                    log.debug("live voice probe disconnect failed",
                              exc_info=True)
        result["ready"] = bool(
            result["session_authorized"]
            and not result["bridge_blocked_reason"])
        return result

    def _fire(self, notice: Notice | None, text: str) -> None:
        """Stage callback, fire-and-forget: a notice must never break the call."""
        if notice is not None:
            self._spawn(notice(text))

    # --- join / leave --------------------------------------------------------
    async def join(
        self,
        *,
        chat_id: int,
        chat_title: str = "",
        owner_name: str = "",
        recent_summary: str = "",
        ask_hermes: AskHermes,
        on_loss: Notice | None = None,
        on_speaking: Notice | None = None,
        on_joined: Notice | None = None,
        on_heard: Notice | None = None,
        on_left: Notice | None = None,
        on_transcript: Notice | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            if self.state == "live" and self.chat_id == chat_id:
                # Re-join of the running call: adopt any fresh stage
                # callbacks (a second /live card tracks the same call)
                # and report the joined stage to the new caller.
                for attr, notice in (("_on_loss", on_loss),
                                     ("_on_speaking", on_speaking),
                                     ("_on_joined", on_joined),
                                     ("_on_heard", on_heard),
                                     ("_on_left", on_left),
                                     ("_on_transcript", on_transcript)):
                    if notice is not None:
                        setattr(self, attr, notice)
                self._fire(on_joined, self._joined_text())
                return {"ok": True, "already_live": True, **self.status()}
            if self.state != "idle":
                raise LiveVoiceError(
                    f"Live voice is already active in {self.chat_title or self.chat_id}. "
                    "Stop it there first (/live stop).")
            blocked = self.readiness()
            if blocked:
                raise LiveVoiceError(blocked)
            self.state = "joining"
            self._on_loss = on_loss
            self._on_speaking = on_speaking
            self._on_joined = on_joined
            self._on_heard = on_heard
            self._on_left = on_left
            self._on_transcript = on_transcript
            try:
                await self._join_locked(chat_id, chat_title, owner_name,
                                        recent_summary, ask_hermes)
            except BaseException as exc:
                if isinstance(exc, LiveVoiceError):
                    self._last_join_error = str(exc)
                await self._teardown()
                self.state = "idle"
                raise
            self.state = "live"
            self.chat_id = chat_id
            self.chat_title = chat_title
            self.started_at = time.time()
            self.transcript = []
            log.info("live voice live in chat %s", chat_id)
            self._spawn(self._send_call_message(
                "Live voice joined. Speak and I will answer here."))
            self._fire(self._on_joined, self._joined_text())
            return {"ok": True, **self.status()}

    def _joined_text(self) -> str:
        where = f" in {self.chat_title}" if self.chat_title else ""
        return (f"Joined the voice chat{where}. Talk to me there; "
                "/live stop ends it.")

    async def call_private(self, user_id: int, *, owner_name: str = "",
                           recent_summary: str = "",
                           ask_hermes: AskHermes,
                           on_loss: Notice | None = None,
                           on_speaking: Notice | None = None,
                           on_joined: Notice | None = None,
                           on_heard: Notice | None = None,
                           on_left: Notice | None = None,
                           on_transcript: Notice | None = None,
                           ) -> dict[str, Any]:
        """Ring the owner in a private DM call (owner-only at caller).

        Same Gemini path as the group bridge; PrivateCallBridge moves
        the PCM. Unproven live until the owner tests it.
        """
        from .private_call import PrivateCallBridge
        async with self._lock:
            if self.state != "idle":
                raise LiveVoiceError(
                    f"Live voice is already active in {self.chat_title or self.chat_id}. "
                    "Stop it there first (/live stop).")
            blocked = self.readiness()
            if blocked:
                raise LiveVoiceError(blocked)
            self.state = "joining"
            self._private_call = True
            self._on_loss, self._on_speaking = on_loss, on_speaking
            self._on_joined, self._on_heard = on_joined, on_heard
            self._on_left, self._on_transcript = on_left, on_transcript
            try:
                await self._join_locked(
                    int(user_id), "private call", owner_name,
                    recent_summary, ask_hermes,
                    bridge_factory=PrivateCallBridge)
            except BaseException as exc:
                if isinstance(exc, LiveVoiceError):
                    self._last_join_error = str(exc)
                await self._teardown()
                self.state = "idle"
                raise
            self.state = "live"
            self.chat_id = int(user_id)
            self.chat_title = "private call"
            self.started_at = time.time()
            self.transcript = []
            log.info("live voice private call live")
            self._fire(self._on_joined,
                       "Private call connected. Talk to me here; "
                       "/live stop ends it.")
            return {"ok": True, **self.status()}

    async def _join_locked(self, chat_id: int, chat_title: str, owner_name: str,
                           recent_summary: str, ask_hermes: AskHermes,
                           bridge_factory: Any = None) -> None:
        cfg = _config()
        self._cfg = cfg
        self._behaviour = behaviour_of(cfg)
        self._ask_hermes = ask_hermes
        self._translate_mode = _as_bool(cfg.get("translate_mode"), False)
        self._vision = (_as_bool(cfg.get("vision"), False)
                        and not self._translate_mode)
        self._video_pipeline = VcVideoPipeline(
            self._send_video_jpeg, enabled=self._vision)
        self._persona_key = resolve_persona_key(str(cfg.get("persona") or ""))
        self._persona_name = str(cfg.get("persona_name") or DEFAULT_PERSONA_NAME)
        self._name_trigger = _as_bool(cfg.get("name_trigger"), False) \
            and not self._translate_mode
        # Greeting/name-address opens the first reply window.
        self._reply_window_until = time.monotonic() + _NAME_TRIGGER_WINDOW_S
        self._input_buffer = ""
        self._participants_baselined = False
        self._assistant = await self._make_assistant_client(cfg)
        try:
            me = await self._assistant.get_me()
            self._assistant_id = getattr(me, "id", None)
        except Exception:  # health: allow BLE001 -- id is best-effort
            self._assistant_id = None
        self._pipeline = str(cfg.get("pipeline") or "gemini").strip().lower()
        self._memory_brief = recent_summary or ""
        if self._pipeline == "local":
            await self._join_local_locked(chat_id, chat_title, cfg)
            return
        brief = build_brief(
            owner_name=owner_name, chat_title=chat_title,
            participants=sorted(self.participants.values()),
            recent_summary=recent_summary)
        persona_texts = cfg.get("persona_texts")
        self._gemini = self._gemini_factory(
            GeminiLiveConfig(
                api_key=gemini_api_key(cfg),
                model=(TRANSLATE_MODEL if self._translate_mode
                       else resolve_model(str(cfg.get("model") or ""))),
                voice=resolve_voice(str(cfg.get("voice") or "")),
                modality=str(cfg.get("modality") or "AUDIO").upper(),
                system_instruction=build_system_instruction(
                    brief,
                    persona=self._persona_key,
                    persona_texts=persona_texts if isinstance(persona_texts, dict) else None,
                    custom_text=str(cfg.get("persona_text") or ""),
                    persona_name=self._persona_name,
                    name_trigger=self._name_trigger,
                    translate_mode=self._translate_mode,
                    translate_language=str(cfg.get("translate_language") or "")),
                # Translate mode: no persona/tools/grounding at all.
                tool_declarations=([] if self._translate_mode
                                   else list(ALL_TOOL_DECLARATIONS)),
                grounding=(_as_bool(cfg.get("grounding"), False)
                           and not self._translate_mode),
                # Both credentials ride along: preferred transport first,
                # quota failure falls back to the other (2026-12-11:
                # Gemini quota dead, Luvi fallback never tried because
                # token_url was blanked on the Gemini transport).
                token_url=token_url(cfg, for_fallback=True),
                transport=str(cfg.get("transport") or "").strip(),
                token_ttl_s=float(cfg.get("token_ttl_s") or 1500.0),
            ),
            self._on_tool_call,
        )
        try:
            await self._gemini.open()
        except Exception as exc:  # health: allow BLE001 -- plain card reason
            raise LiveVoiceError(self._connect_failure_text(exc)) from exc
        self._record_transport()
        self._last_join_error = ""
        factory = bridge_factory or self._bridge_factory
        bridge_kwargs: dict[str, Any] = {}
        if bridge_factory is None:
            bridge_kwargs = {"on_participant": self._on_participant,
                             "on_speaker": self._on_speaker,
                             "on_video_frame": self._on_video_frame,
                             "video_enabled": self._vision}
        self._bridge = factory(
            self._assistant,
            on_recorded=self._on_recorded,
            on_played=self._on_played,
            on_disconnect=self._on_disconnect,
            **bridge_kwargs,
        )
        try:
            await self._bridge.start(chat_id)
        except VcBridgeUnavailable as exc:
            raise LiveVoiceError(str(exc)) from exc
        except Exception as exc:
            raise LiveVoiceError(f"Could not join the voice chat: {exc}") from exc
        self._tasks = [asyncio.create_task(self._gemini_loop()),
                       asyncio.create_task(self._inbound_sender()),
                       asyncio.create_task(self._watchdog(cfg))]
        if bridge_factory is None and not self._private_call:
            # Bridge participant events cover joins/leaves it sees; the
            # poll diff covers the rest and seeds participant names.
            self._tasks.append(asyncio.create_task(
                self._participant_poll_loop(chat_id, cfg)))
        if self._behaviour["greet_on_join"] and not self._translate_mode:
            self._spawn(self._gemini.send_turn(
                f"You just joined the voice chat"
                f"{f' in {chat_title}' if chat_title else ''}. Greet everyone "
                "briefly in one short sentence and ask what they want to "
                "talk about."))

    async def _join_local_locked(self, chat_id: int, chat_title: str,
                                 cfg: dict[str, Any]) -> None:
        """Beta local route: same bridge/pump, no Gemini middle.

        Assistant joins once; frames feed SilenceVad -> ASR service ->
        auxiliary/task turn -> TTS service -> existing playback pump.
        """
        local_cfg = LocalVoiceConfig.from_cfg(cfg)
        if not local_cfg.enabled:
            raise LiveVoiceError(
                "Local voice pipeline is beta and off. Set "
                "voice_live.local.enabled: true to use it.")
        missing = local_cfg.missing_services()
        if missing:
            raise LiveVoiceError(
                "Local voice pipeline needs " + " and ".join(missing) +
                ". No silent fallback to Gemini.")
        if not local_cfg.owner_ids:
            local_cfg.owner_ids = frozenset(owner_ids(cfg))
        self._local = LocalVoicePipeline(
            local_cfg, on_utterance=self._on_local_utterance,
            on_error=self._on_local_error)
        factory = self._bridge_factory
        bridge_kwargs: dict[str, Any] = {}
        if factory is VcBridge:
            bridge_kwargs = {"on_participant": self._on_participant,
                             "on_speaker": self._on_speaker}
        self._bridge = factory(
            self._assistant, on_recorded=self._on_recorded,
            on_played=self._on_played, on_disconnect=self._on_disconnect,
            **bridge_kwargs)
        try:
            await self._bridge.start(chat_id)
        except VcBridgeUnavailable as exc:
            raise LiveVoiceError(str(exc)) from exc
        except Exception as exc:
            raise LiveVoiceError(f"Could not join the voice chat: {exc}") from exc
        self._tasks = [asyncio.create_task(self._watchdog(cfg))]
        if factory is VcBridge and not self._private_call:
            self._tasks.append(asyncio.create_task(
                self._participant_poll_loop(chat_id, cfg)))
        self._ready = True
        self._last_join_error = ""
        log.info("live voice local pipeline joined (beta, silence=%dms)",
                 local_cfg.silence_ms)

    def _on_local_error(self, exc: Exception) -> None:
        log.warning("live voice local pipeline error: %s", exc)
        self._spawn(self._send_call_message(
            f"Local voice pipeline error: {exc}"))

    async def _on_local_utterance(self, text: str,
                                  speaker_id: int | None) -> None:
        text = (text or "").strip()
        if not text or self._local is None:
            return
        self.transcript.append({"role": "user", "text": text})
        await self._send_call_message(text)
        route = classify_turn(text)
        try:
            if route == "task":
                await self._local.speak_holding_line()
                answer = await self._ask_hermes(text, self._speaker_name) \
                    if self._ask_hermes else ""
            else:
                answer = await self._auxiliary_voice_turn(text)
        except Exception as exc:  # health: allow BLE001 -- plain spoken failure
            log.warning("live voice local turn failed: %s", exc)
            answer = "That failed on my side. Say it again."
        answer = speakable(answer or "")
        if not answer:
            return
        self.transcript.append({"role": "assistant", "text": answer})
        await self._send_call_message(answer)
        try:
            await self._local.speak(answer)
        except LocalVoiceError as exc:
            self._on_local_error(exc)

    async def _auxiliary_voice_turn(self, text: str) -> str:
        """Fast auxiliary call + small memory brief; no reasoning wait."""
        from agent.auxiliary_client import async_call_llm
        brief = (self._memory_brief or "")[:2000]
        messages = [
            {"role": "system", "content":
             "You are Hermes speaking live in a voice chat. Answer in "
             "one or two short spoken sentences, match the speaker's "
             "language (Hindi/Hinglish/English), no markdown. "
             + (f"Memory brief: {brief}" if brief else "")},
            {"role": "user", "content": text},
        ]
        resp = await async_call_llm(
            task="voice", messages=messages, timeout=30.0, max_tokens=300)
        return str(resp.choices[0].message.content or "").strip()

    def _record_transport(self) -> None:
        """Snapshot the Gemini client's transport/quota outcome."""
        transport = str(getattr(self._gemini, "transport_used", "") or "")
        if transport:
            self._last_transport = transport
        model = str(getattr(self._gemini, "model_used", "") or "")
        if model and transport:
            self._last_model = model
        quota = str(getattr(self._gemini, "quota_state", "") or "")
        if quota:
            self._quota_state = quota

    def _connect_failure_text(self, exc: BaseException) -> str:
        """Plain card reason for a Gemini connect failure.

        Join failures render on the live card, never as a generic
        gateway error (live 2026-12-08: token quota 1011 bubbled up).
        """
        self._record_transport()
        quota = bool(getattr(exc, "quota", False)) or is_quota_error(exc)
        if quota:
            self._quota_state = "exceeded"
            if getattr(self._gemini, "fallback_attempted", False):
                return ("Gemini quota exceeded on both transports "
                        "(Luvi and Gemini). Live voice "
                        "could not connect; try again later.")
            if token_url(self._cfg) and not gemini_api_key(self._cfg):
                return ("Gemini quota exceeded on Luvi, and no "
                        "Gemini API key is set to fall back to. Live "
                        "voice could not connect.")
            return ("Gemini quota exceeded. Live voice could not "
                    "connect; try again later.")
        detail = str(exc).strip()
        if len(detail) > 200:
            detail = detail[:200].rstrip() + "…"
        return f"Live voice transport failed: {detail}" if detail else \
            "Live voice transport failed."

    async def _make_assistant_client(self, cfg: dict[str, Any], *,
                                     require_auth: bool = True) -> Any:
        string = session_string(cfg)
        path = session_path(self._resolve_home(), cfg)
        if self._client_factory is not None:
            return await self._client_factory(string or path)
        from agent.secret_scope import get_secret
        api_id = (_global_secret("TELEGRAM_API_ID") or "").strip()
        api_hash = (_global_secret("TELEGRAM_API_HASH") or "").strip()
        if not api_id.isdigit() or not api_hash:
            raise LiveVoiceError(
                "TELEGRAM_API_ID / TELEGRAM_API_HASH are not set on the host.")
        from plugins.platforms.telegram.port80 import install_if_enabled
        install_if_enabled()
        from telethon import TelegramClient
        if string:
            from telethon.sessions import StringSession
            client = TelegramClient(StringSession(string), int(api_id), api_hash)
        else:
            client = TelegramClient(str(path.with_suffix("")), int(api_id), api_hash)
        await client.connect()
        if require_auth and not await client.is_user_authorized():
            await client.disconnect()
            raise LiveVoiceError(
                "The saved assistant session is not authorized. Re-save a "
                "logged-in user session and restart Hermes.")
        return client

    async def leave(self, *, reason: str = "stopped", notify: bool = True) -> dict[str, Any]:
        async with self._lock:
            if self.state == "idle":
                return {"ok": True, "already_idle": True, **self.status()}
            on_left = self._on_left
            self.state = "leaving"
            await self._teardown()
            self.state = "idle"
            log.info("live voice left (%s)", reason)
            if notify:
                self._fire(on_left, f"Left the voice chat ({reason}).")
            return {"ok": True, "reason": reason, **self.status()}

    async def _teardown(self) -> None:
        for task in self._tasks:
            task.cancel()
        self._tasks = []
        self._save_transcript()
        if self._bridge is not None:
            try:
                await self._bridge.stop()
            except Exception:  # health: allow BLE001 -- teardown must finish
                log.warning("live voice bridge stop failed", exc_info=True)
            self._bridge = None
        if self._gemini is not None:
            try:
                await self._gemini.close()
            except Exception:  # health: allow BLE001 -- teardown must finish
                log.warning("live voice Gemini close failed", exc_info=True)
            self._gemini = None
        if self._assistant is not None:
            try:
                await self._assistant.disconnect()
            except Exception:  # health: allow BLE001 -- teardown must finish
                log.warning("live voice assistant disconnect failed", exc_info=True)
            self._assistant = None
        self.chat_id = None
        self._vision = False
        self._private_call = False
        self._call_ref = None
        self.chat_title = ""
        self.started_at = None
        self.participants = {}
        if self._local is not None:
            self._local.close()
            self._local = None
        self._pipeline = "gemini"
        self._playback.clear()
        self._flush_transcript_post(force=True)
        self._ask_hermes = None
        self._on_loss = None
        self._on_speaking = None
        self._on_joined = None
        self._on_heard = None
        self._on_left = None
        self._on_transcript = None
        self._turn_active = False
        self._primed = False
        self._ready = False
        self._speaker_id = None
        self._speaker_name = ""
        self._input_buffer = ""
        self._muted_participants = set()

    def _save_transcript(self) -> None:
        if not self._behaviour["transcript_save"]:
            return
        if not self.transcript or self.chat_id is None:
            return
        try:
            folder = self._resolve_home() / "voice" / "transcripts"
            folder.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            (folder / f"{stamp}-{self.chat_id}.json").write_text(
                json.dumps({"chat_id": self.chat_id, "chat_title": self.chat_title,
                            "turns": self.transcript}, ensure_ascii=False, indent=1),
                encoding="utf-8")
        except Exception:  # health: allow BLE001 -- transcript loss must not block leave
            log.warning("live voice transcript save failed", exc_info=True)

    async def _resolve_call_ref(self, chat_id: int | None = None,
                                *, refresh: bool = False) -> Any:
        """Current InputGroupCall for the chat, cached; None if no call.

        From the assistant client's full-chat view: channels
        getFullChannel for supergroups/channels, messages getFullChat
        for basic groups. full_chat.call is the InputGroupCall every
        phone.* group-call method takes (api.tl layer 233).
        """
        client = self._assistant
        target = chat_id if chat_id is not None else self.chat_id
        if client is None or target is None or self._private_call:
            return None
        if self._call_ref is not None and not refresh and target == self.chat_id:
            return self._call_ref
        from telethon import functions
        entity = await client.get_entity(target)
        try:
            full = await client(functions.channels.GetFullChannelRequest(entity))
        except Exception:  # health: allow BLE001 -- basic group fallback
            bare = abs(int(getattr(entity, "id", target)))
            full = await client(functions.messages.GetFullChatRequest(bare))
        call = getattr(full.full_chat, "call", None)
        if target == self.chat_id:
            self._call_ref = call
        return call

    async def _send_call_message(self, text: str, *, force: bool = False) -> bool:
        """Post into the voice chat's in-call message pane (Parlay port).

        phone.sendGroupCallMessage against the chat's active
        InputGroupCall; delivered to call participants as an in-call
        overlay, not group history. Never raises: a failed in-call
        note must not disrupt the call. Result logged either way.
        ``force`` is for an explicit vc_message request, which the
        in_call_messages behaviour toggle does not veto.
        """
        if not force and not self._behaviour["in_call_messages"]:
            return False
        client = self._assistant
        if client is None or self.chat_id is None or self._private_call:
            return False
        try:
            from telethon import functions, types
            call = await self._resolve_call_ref()
            if call is None:
                log.info("live voice in-call message skipped: no active call ref")
                return False
            await client(functions.phone.SendGroupCallMessageRequest(
                call=call,
                random_id=secrets.randbelow(2**63),
                message=types.TextWithEntities(text=text, entities=[]),
            ))
        except Exception as exc:  # health: allow BLE001 -- note only
            log.warning("live voice in-call message failed: %s", exc)
            self._call_ref = None
            return False
        log.info("live voice in-call message sent (%d chars)", len(text))
        return True

    # --- audio paths ---------------------------------------------------------
    def _on_recorded(self, pcm48k: bytes) -> None:
        if self._local is not None and self.state == "live":
            self._recorded_count += 1
            muted = bool(self._speaker_id is not None
                         and self._speaker_id in self._muted_participants)
            self._local.feed_frame(pcm48k, self._speaker_id, muted=muted)
            return
        gemini = self._gemini
        if gemini is None or self.state != "live":
            if self._recorded_count == 0:
                log.info("live voice inbound frame dropped "
                         "(state=%s, gemini=%s)", self.state,
                         gemini is not None)
            return
        self._recorded_count += 1
        peak, rms = pcm_level(pcm48k)
        self._level_peak = max(self._level_peak, peak)
        self._level_rms_max = max(self._level_rms_max, rms)
        if self._recorded_count == 1:
            log.info("live voice first inbound frame to Gemini "
                     "(%d bytes call audio, peak=%d rms=%d)",
                     len(pcm48k), peak, rms)
        elif self._recorded_count % 100 == 0:
            # One line per second of call audio: proves whether real
            # speech (peak in the thousands) or silence/garbage is
            # reaching Gemini. Levels only, never content.
            log.info("live voice inbound level last 1s: peak=%d rms_max=%d "
                     "(frames=%d)", self._level_peak, self._level_rms_max,
                     self._recorded_count)
            self._level_peak = 0
            self._level_rms_max = 0
        if self._inbound.full():
            try:
                self._inbound.get_nowait()
                self._inbound_dropped += 1
                if self._inbound_dropped == 1:
                    log.warning("live voice inbound queue full; dropping "
                                "oldest frames")
            except asyncio.QueueEmpty:
                pass
        try:
            self._inbound.put_nowait(pcm48k)
        except asyncio.QueueFull:
            self._inbound_dropped += 1

    async def _inbound_sender(self) -> None:
        while True:
            pcm48k = await self._inbound.get()
            gemini = self._gemini
            if gemini is not None:
                await gemini.send_audio(call_to_gemini(pcm48k))

    def _on_played(self, frame_bytes: int) -> bytes:
        if self._local is not None:
            return self._local.pull(frame_bytes)
        # Always return a full frame, silence-padded (Parlay playback
        # contract): the external capture stream stays continuously fed
        # instead of starving between reply chunks.
        if not self._primed:
            if len(self._playback) >= _CUSHION_BYTES or self._ready:
                self._primed = True
            else:
                return b"\x00" * frame_bytes
        frame = bytes(self._playback[:frame_bytes])
        del self._playback[:frame_bytes]
        if len(frame) < frame_bytes:
            frame += b"\x00" * (frame_bytes - len(frame))
        return frame

    async def _gemini_loop(self) -> None:
        try:
            async for event in self._gemini.events():
                self._handle_event(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # health: allow BLE001 -- leave cleanly on loss
            log.warning("live voice Gemini loop ended: %s", exc)
            notice = self._on_loss
            self._spawn(self.leave(reason="gemini session lost"))
            if notice is not None:
                self._spawn(notice(
                    "Live voice lost its Gemini session and left the call. "
                    "Say the word and I will rejoin."))

    def _handle_event(self, event: LiveEvent) -> None:
        handler = self._EVENT_HANDLERS.get(event.kind)
        if handler is not None:
            handler(self, event)

    def _ev_audio(self, event: LiveEvent) -> None:
        if not self._turn_active:
            self._begin_turn()
        self._gemini_audio_count += 1
        if self._gemini_audio_count == 1:
            log.info("live voice first Gemini audio chunk (%d bytes)",
                     len(event.pcm))
        self._playback.extend(gemini_to_call(event.pcm))

    def _ev_interrupted(self, event: LiveEvent) -> None:
        # Barge-in off: let the current reply finish playing out; the
        # turn still ends, so mute-when-drained reclaims the mic after.
        if self._behaviour["barge_in"]:
            self._playback.clear()
        self._flush_transcript_post()
        self._end_turn()

    def _note_input_transcript(self, text: str) -> None:
        """Name-trigger gate state (beta).

        Limit, plainly: audio streams to Gemini before its transcript
        arrives, so this cannot unsend speech or fully silence pure
        conversation replies. What it does enforce is the tool side:
        ask_hermes and every vc_* tool are refused unless the persona
        name was heard or a reply window is open. The prompt carries
        the stay-silent instruction for the spoken side.
        """
        if not self._name_trigger:
            return
        self._input_buffer = (self._input_buffer + " " + text)[-500:]
        name = self._persona_name.strip().lower()
        if name and re.search(rf"\b{re.escape(name)}\b",
                              self._input_buffer.lower()):
            self._reply_window_until = \
                time.monotonic() + _NAME_TRIGGER_WINDOW_S

    def _name_trigger_allows(self) -> bool:
        return (not self._name_trigger
                or time.monotonic() <= self._reply_window_until)

    def _ev_turn_complete(self, event: LiveEvent) -> None:
        self._input_buffer = ""
        log.info("live voice Gemini turn complete (playback buffered=%d "
                 "bytes, inbound frames=%d)", len(self._playback),
                 self._recorded_count)
        self._ready = True  # short reply still drains promptly
        self._flush_transcript_post()
        self._end_turn()

    def _ev_text(self, event: LiveEvent) -> None:
        self.transcript.append({"role": "assistant", "text": event.text})
        self._buffer_transcript_post(event.text)

    def _buffer_transcript_post(self, text: str) -> None:
        if self._behaviour["transcript_post"] and text:
            self._transcript_post_buffer += text

    def _flush_transcript_post(self, *, force: bool = False) -> None:
        """Post the buffered assistant line to chat, plain and throttled.

        One post per finished turn; turns finishing inside the throttle
        window coalesce into one delayed post instead of spamming chat.
        """
        if not self._behaviour["transcript_post"]:
            self._transcript_post_buffer = ""
            return
        text = self._transcript_post_buffer.strip()
        if not text or self._on_transcript is None:
            self._transcript_post_buffer = ""
            return
        now = time.monotonic()
        wait = _TRANSCRIPT_POST_THROTTLE_S - (now - self._last_transcript_post)
        if wait > 0 and not force:
            if not self._transcript_flush_pending:
                self._transcript_flush_pending = True
                self._spawn(self._delayed_transcript_flush(wait))
            return
        self._transcript_post_buffer = ""
        self._last_transcript_post = now
        self._fire(self._on_transcript, text[:1000])

    async def _delayed_transcript_flush(self, wait: float) -> None:
        try:
            await asyncio.sleep(wait)
        finally:
            self._transcript_flush_pending = False
        self._flush_transcript_post()

    def _ev_transcript(self, event: LiveEvent) -> None:
        # Length only: user content never goes to INFO logs.
        log.info("live voice %s transcript chunk (chars=%d)",
                 event.kind, len(event.text))
        if event.kind == "input_transcript":
            self._note_input_transcript(event.text)
            now = time.monotonic()
            if now - self._last_heard_note >= _ANNOUNCE_THROTTLE_S:
                self._last_heard_note = now
                self._spawn(self._send_call_message("Heard you."))
            if now - self._last_heard_notice >= _ANNOUNCE_THROTTLE_S:
                self._last_heard_notice = now
                self._fire(self._on_heard, "Heard you in the voice chat.")
        elif event.kind == "output_transcript":
            self._buffer_transcript_post(event.text)
        who = self._speaker_name or "speaker"
        role = who if event.kind == "input_transcript" else "assistant"
        if self.transcript and self.transcript[-1]["role"] == role:
            self.transcript[-1]["text"] += event.text
        else:
            self.transcript.append({"role": role, "text": event.text})

    _EVENT_HANDLERS = {
        "audio": _ev_audio,
        "interrupted": _ev_interrupted,
        "turn_complete": _ev_turn_complete,
        "text": _ev_text,
        "input_transcript": _ev_transcript,
        "output_transcript": _ev_transcript,
    }

    # --- turn shaping (Parlay session-manager behaviour) -------------------
    def _begin_turn(self) -> None:
        self._turn_active = True
        self._primed = False
        self._ready = False
        self._playback.extend(b"\x00" * _GAP_BYTES)
        if self._bridge is not None:
            self._spawn(self._bridge.unmute())
        now = time.monotonic()
        if now - self._last_announce >= _ANNOUNCE_THROTTLE_S:
            self._last_announce = now
            # In-call pane only; the speaking stage callback is for the
            # /live status card, never a group-chat announcement.
            self._spawn(self._send_call_message("Speaking now."))
            self._fire(self._on_speaking, "Speaking in the voice chat.")

    def _end_turn(self) -> None:
        if not self._turn_active:
            return
        self._turn_active = False
        if self._behaviour["self_mute"]:
            self._spawn(self._mute_when_drained())

    async def _mute_when_drained(self) -> None:
        # Mute between turns so the call hears no dead air, but never
        # cut the tail of the reply still playing out.
        while self._playback and self.state == "live" and not self._turn_active:
            await asyncio.sleep(0.1)
        if self._bridge is not None and not self._turn_active:
            await self._bridge.mute()

    async def _watchdog(self, cfg: dict[str, Any]) -> None:
        max_minutes = float(cfg.get("max_minutes") or 120)
        await asyncio.sleep(max_minutes * 60)
        await self.leave(reason="max duration reached")

    # --- participants / disconnect -------------------------------------------
    def _on_participant(self, action: str, user_id: int) -> None:
        self._note_participant(action, user_id)

    def _note_participant(self, action: str, user_id: int,
                          name: str = "") -> None:
        """One join/leave transition: state, announcement, Gemini context.

        Bridge events and the getGroupCall poll both land here; only a
        real transition announces, so the two sources never double-post.
        """
        if user_id == self._assistant_id:
            return
        if action == "left":
            known = self.participants.pop(user_id, None)
            self._muted_participants.discard(user_id)
            if known is None:
                return
            label = name or known
        else:
            if user_id in self.participants:
                if name:
                    self.participants[user_id] = name
                return
            label = name or str(user_id)
            self.participants[user_id] = label
            if not name:
                self._spawn(self._resolve_participant_name(user_id, announce=True))
                return
        log.info("live voice participant %s: %s", action, user_id)
        self._announce_participant(action, label)

    def _announce_participant(self, action: str, label: str) -> None:
        if self.state != "live":
            return
        verb = "left" if action == "left" else "joined"
        if self._behaviour.get("announce_participants", True):
            self._spawn(self._send_call_message(
                f"{label} {verb} the voice chat."))
        if self._gemini is not None and not self._translate_mode:
            names = ", ".join(sorted(self.participants.values())) or "nobody else"
            self._spawn(self._gemini.send_context(
                f"{label} {verb} the voice chat. People in the call now: {names}."))

    async def _resolve_participant_name(self, user_id: int,
                                        *, announce: bool = False) -> None:
        client = self._assistant
        if client is None:
            return
        try:
            entity = await client.get_entity(user_id)
        except Exception:  # health: allow BLE001 -- name is best-effort
            log.debug("live voice participant name lookup failed",
                      exc_info=True)
            return
        name = (getattr(entity, "first_name", "") or
                getattr(entity, "username", "") or "")
        if name and user_id in self.participants:
            self.participants[user_id] = str(name)
            if announce:
                self._announce_participant("joined", str(name))

    async def _group_call_snapshot(self, chat_id: int) -> dict[int, tuple[str, bool]] | None:
        """phone.getGroupCall participants as {user_id: (name, muted)}."""
        client = self._assistant
        if client is None:
            return None
        try:
            from telethon import functions
            call = await self._resolve_call_ref(chat_id)
            if call is None:
                return None
            result = await client(
                functions.phone.GetGroupCallRequest(call=call, limit=100))
        except Exception:  # health: allow BLE001 -- poll is best-effort
            log.debug("live voice participant poll failed", exc_info=True)
            self._call_ref = None
            return None
        names: dict[int, str] = {}
        for user in getattr(result, "users", None) or []:
            uid = getattr(user, "id", None)
            if isinstance(uid, int):
                names[uid] = str(getattr(user, "first_name", "")
                                 or getattr(user, "username", "") or uid)
        snapshot: dict[int, tuple[str, bool]] = {}
        for part in getattr(result, "participants", None) or []:
            if getattr(part, "left", False):
                continue
            peer = getattr(part, "peer", None)
            uid = (getattr(peer, "user_id", None)
                   or getattr(peer, "channel_id", None)
                   or getattr(peer, "chat_id", None))
            if isinstance(uid, int):
                snapshot[uid] = (names.get(uid, str(uid)),
                                 bool(getattr(part, "muted", False)))
        return snapshot

    async def _participant_poll_loop(self, chat_id: int,
                                     cfg: dict[str, Any]) -> None:
        """Diff getGroupCall participants while live.

        First snapshot is the baseline (names to Gemini, no join
        announcements for people already there); later diffs announce
        joins/leaves the bridge events missed.
        """
        try:
            interval = float(cfg.get("participant_poll_s") or _PARTICIPANT_POLL_S)
        except (TypeError, ValueError):
            interval = _PARTICIPANT_POLL_S
        while True:
            snapshot = await self._group_call_snapshot(chat_id)
            if snapshot is not None:
                self._muted_participants = {
                    uid for uid, (_n, muted) in snapshot.items() if muted}
                if not self._participants_baselined:
                    self._participants_baselined = True
                    for uid, (name, _m) in snapshot.items():
                        if uid != self._assistant_id:
                            self.participants[uid] = name
                    if self._gemini is not None and not self._translate_mode \
                            and self.participants:
                        names = ", ".join(sorted(self.participants.values()))
                        self._spawn(self._gemini.send_context(
                            f"People in the call: {names}."))
                else:
                    for uid, (name, _m) in snapshot.items():
                        self._note_participant("joined", uid, name)
                    for uid in list(self.participants):
                        if uid not in snapshot:
                            self._note_participant("left", uid)
            await asyncio.sleep(max(5.0, interval))

    def _on_speaker(self, user_id: int) -> None:
        self._speaker_id = user_id
        name = self.participants.get(user_id, "")
        if not name or name == str(user_id):
            self._spawn(self._resolve_participant_name(user_id))
            return
        now = time.monotonic()
        if name == self._speaker_name:
            return
        self._speaker_name = name
        if now - self._last_speaker_context < _SPEAKER_CONTEXT_THROTTLE_S:
            return
        self._last_speaker_context = now
        if self._gemini is not None and not self._translate_mode:
            self._spawn(self._gemini.send_context(f"Now speaking: {name}."))

    def _on_disconnect(self) -> None:
        self._spawn(self.leave(reason="call ended"))

    # --- tools: ask_hermes + vc_* -------------------------------------------
    async def _on_tool_call(self, name: str, args: dict[str, Any]) -> str:
        if self._translate_mode:
            return "Translate mode is on; there are no tools. Just translate."
        if not self._name_trigger_allows():
            return (f"Name trigger is on and nobody addressed "
                    f"{self._persona_name} by name. Stay silent; do not "
                    "answer or call tools.")
        handler = self._TOOL_HANDLERS.get(name)
        if handler is None:
            return (f"Unknown tool {name}. You only have ask_hermes and "
                    "the vc_* voice-chat tools.")
        result = await handler(self, args)
        if self._name_trigger:
            self._reply_window_until = \
                time.monotonic() + _NAME_TRIGGER_WINDOW_S
        return result

    async def _tool_ask_hermes(self, args: dict[str, Any]) -> str:
        request = str(args.get("request") or "").strip()
        if not request:
            return "No request was given. Ask the speaker what they want."
        if self._ask_hermes is None:
            return "Hermes is not connected right now. Tell the speaker plainly."
        speaker = str(args.get("speaker") or self._speaker_name or "").strip()
        async with self._ask_lock:
            answer = await self._ask_hermes(request, speaker)
        return speakable(answer) or "Hermes had no answer. Tell the speaker plainly."

    def _destructive_allowed(self) -> bool:
        """Owner guard for vc_end / muting others / vc_record.

        Mechanism: the current speaker (bridge SSRC -> user id) must be
        a configured owner (voice_live.owner_id(s) or the host's
        OWNER_TELEGRAM_ID). When no speaker or no owner is known, the
        fallback is an owner-configured chat (voice_live.owner_chats /
        owner_chat_id containing this chat). Anything else refuses.
        Voice identity is only as strong as the Telegram account
        speaking; that is the stated limit of this guard.

        Text-side calls (execute_vc_tool) carry the asking user's id:
        that actor must be a configured owner, fail closed — the
        speaker/chat fallbacks never apply to a text request.
        """
        owners = owner_ids(self._cfg or _config())
        actor = _TEXT_ACTOR.get()
        if actor is not None:
            return actor in owners
        if self._speaker_id is not None and owners:
            return self._speaker_id in owners
        return self.chat_id in _owner_chats(self._cfg or _config())

    async def execute_vc_tool(self, name: str, args: dict[str, Any], *,
                              actor_id: int, chat_id: int) -> str:
        """Text-side entry to the same vc_* tools Gemini calls in-call.

        Same manager, same assistant user session, same handlers — the
        only additions are binding checks: a live group call must be
        active in the asking chat (never act on another chat's call),
        and destructive tools guard on the text actor (see
        _destructive_allowed). Plain strings back, like the voice path.
        """
        handler = self._TOOL_HANDLERS.get(name)
        if handler is None or not name.startswith("vc_"):
            return f"Unknown VC tool {name}."
        if self.state != "live" or self.chat_id is None or self._private_call:
            return ("No live voice chat is active in this chat. Join "
                    "first with live_voice action=join, then use the "
                    "vc_* tools.")
        if int(chat_id) != self.chat_id:
            return ("The live voice chat is active in a different chat; "
                    "VC tools only act on this chat's call.")
        token = _TEXT_ACTOR.set(int(actor_id))
        try:
            return await handler(self, args or {})
        finally:
            _TEXT_ACTOR.reset(token)

    _DESTRUCTIVE_REFUSAL = (
        "That is owner-only and the current speaker is not the owner. "
        "Tell the speaker plainly; do not retry.")

    async def _vc_call(self, make_request: Any) -> str | None:
        """Run one phone.* request; None on success, plain error string
        (spoken via the tool result) on missing call/admin rights."""
        client = self._assistant
        if client is None or self.chat_id is None or self._private_call:
            return "There is no group voice chat to control right now."
        try:
            call = await self._resolve_call_ref()
            if call is None:
                return "No active voice chat was found in this group."
            result = await client(make_request(call))
            return result if isinstance(result, str) else None
        except Exception as exc:  # health: allow BLE001 -- spoken plainly
            self._call_ref = None
            detail = f"{type(exc).__name__}: {exc}"[:200]
            log.warning("live voice vc tool failed: %s", detail)
            return (f"That did not work ({detail}). The assistant account "
                    "may not have admin rights in this call. Tell the "
                    "speaker plainly.")

    async def _resolve_target(self, raw: Any) -> tuple[int | None, Any, str]:
        """(user_id, input_peer, label) for a name/@username/id arg."""
        text = str(raw or "").strip()
        if not text:
            return None, None, ""
        lowered = text.lstrip("@").lower()
        for uid, name in self.participants.items():
            if text == str(uid) or lowered == name.lower():
                return uid, await self._input_peer(uid), name
        client = self._assistant
        if client is None:
            return None, None, text
        try:
            entity = await client.get_entity(
                int(text) if text.lstrip("-").isdigit() else text)
        except Exception:  # health: allow BLE001 -- plain not-found below
            return None, None, text
        uid = getattr(entity, "id", None)
        label = str(getattr(entity, "first_name", "")
                    or getattr(entity, "username", "") or text)
        return (uid if isinstance(uid, int) else None,
                await self._input_peer(entity), label)

    async def _input_peer(self, entity: Any) -> Any:
        client = self._assistant
        if client is not None and hasattr(client, "get_input_entity"):
            try:
                return await client.get_input_entity(entity)
            except Exception:  # health: allow BLE001 -- raw entity fallback
                log.debug("live voice input peer fallback", exc_info=True)
        try:
            from telethon import utils
            return utils.get_input_peer(entity)
        except Exception:  # health: allow BLE001 -- fakes/raw fallback
            return entity

    async def _input_user(self, entity: Any) -> Any:
        try:
            from telethon import utils
            return utils.get_input_user(entity)
        except Exception:  # health: allow BLE001 -- peer fallback below
            return await self._input_peer(entity)

    async def _tool_vc_participants(self, args: dict[str, Any]) -> str:
        snapshot = None
        if self.chat_id is not None and not self._private_call:
            snapshot = await self._group_call_snapshot(self.chat_id)
        if snapshot:
            self._muted_participants = {
                uid for uid, (_n, m) in snapshot.items() if m}
            people = [f"{name}{' (muted)' if muted else ''}"
                      for uid, (name, muted) in sorted(
                          snapshot.items(), key=lambda kv: kv[1][0])
                      if uid != self._assistant_id]
        else:
            people = [f"{name}{' (muted)' if uid in self._muted_participants else ''}"
                      for uid, name in sorted(self.participants.items(),
                                              key=lambda kv: kv[1])]
        if not people:
            return "Nobody else is in the voice chat right now."
        return f"In the voice chat: {', '.join(people)}."

    async def _tool_vc_invite(self, args: dict[str, Any]) -> str:
        uid, peer, label = await self._resolve_target(args.get("user"))
        if uid is None and not label:
            return "Who should I invite? Ask for a name or username."
        from telethon import functions
        user = await self._input_user(peer if peer is not None else label)
        error = await self._vc_call(
            lambda call: functions.phone.InviteToGroupCallRequest(
                call=call, users=[user]))
        return error or f"Invited {label} to the voice chat."

    async def _vc_mute_common(self, args: dict[str, Any], muted: bool) -> str:
        raw = args.get("user")
        if not str(raw or "").strip():
            # Self mute goes through the bridge stream, not phone.*.
            if self._bridge is not None:
                await (self._bridge.mute() if muted else self._bridge.unmute())
            return "You are muted." if muted else "You are unmuted."
        uid, peer, label = await self._resolve_target(raw)
        if peer is None:
            return f"I could not find {label or raw} to {'mute' if muted else 'unmute'}."
        if muted and uid != self._assistant_id and not self._destructive_allowed():
            return self._DESTRUCTIVE_REFUSAL
        from telethon import functions
        error = await self._vc_call(
            lambda call: functions.phone.EditGroupCallParticipantRequest(
                call=call, participant=peer, muted=muted))
        if error:
            return error
        if uid is not None:
            (self._muted_participants.add if muted
             else self._muted_participants.discard)(uid)
        return f"{label} is {'muted' if muted else 'unmuted'}."

    async def _tool_vc_mute(self, args: dict[str, Any]) -> str:
        return await self._vc_mute_common(args, True)

    async def _tool_vc_unmute(self, args: dict[str, Any]) -> str:
        return await self._vc_mute_common(args, False)

    async def _tool_vc_volume(self, args: dict[str, Any]) -> str:
        _uid, peer, label = await self._resolve_target(args.get("user"))
        if peer is None:
            return f"I could not find {label or args.get('user')}."
        try:
            percent = float(args.get("volume"))
        except (TypeError, ValueError):
            return "What volume? Give a percent between 0 and 200."
        # Telegram volume is 1..20000 (10000 = 100%).
        volume = max(1, min(20000, int(percent * 100)))
        from telethon import functions
        error = await self._vc_call(
            lambda call: functions.phone.EditGroupCallParticipantRequest(
                call=call, participant=peer, volume=volume))
        return error or f"{label}'s volume is set to {int(percent)} percent."

    async def _tool_vc_leave(self, args: dict[str, Any]) -> str:
        async def _go() -> None:
            await asyncio.sleep(1.0)  # let the goodbye be spoken first
            await self.leave(reason="asked to leave in the voice chat")
        self._spawn(_go())
        if _TEXT_ACTOR.get() is not None:
            return "Leaving the voice chat now; the call continues without you."
        return "Say a short goodbye; you are leaving the voice chat now."

    async def _tool_vc_end(self, args: dict[str, Any]) -> str:
        if not self._destructive_allowed():
            return self._DESTRUCTIVE_REFUSAL
        from telethon import functions
        error = await self._vc_call(
            lambda call: functions.phone.DiscardGroupCallRequest(call=call))
        if error:
            return error
        self._spawn(self.leave(reason="voice chat ended"))
        return "The voice chat has been ended for everyone."

    async def _tool_vc_title(self, args: dict[str, Any]) -> str:
        title = str(args.get("title") or "").strip()
        if not title:
            return "What title? Ask the speaker."
        from telethon import functions
        error = await self._vc_call(
            lambda call: functions.phone.EditGroupCallTitleRequest(
                call=call, title=title))
        return error or f"The voice chat title is now {title}."

    async def _vc_settings(self, args: dict[str, Any], key: str,
                           label: str) -> str:
        enabled = _as_bool(args.get("enabled"), True)
        from telethon import functions
        error = await self._vc_call(
            lambda call: functions.phone.ToggleGroupCallSettingsRequest(
                call=call, **{key: enabled}))
        return error or f"{label} {'on' if enabled else 'off'}."

    async def _tool_vc_join_muted(self, args: dict[str, Any]) -> str:
        return await self._vc_settings(args, "join_muted", "Join muted is")

    async def _tool_vc_messages(self, args: dict[str, Any]) -> str:
        return await self._vc_settings(args, "messages_enabled",
                                       "In-call messages are")

    async def _tool_vc_record(self, args: dict[str, Any]) -> str:
        if not self._destructive_allowed():
            return self._DESTRUCTIVE_REFUSAL
        start = _as_bool(args.get("start"), True)
        title = str(args.get("title") or "").strip() or None
        from telethon import functions
        error = await self._vc_call(
            lambda call: functions.phone.ToggleGroupCallRecordRequest(
                call=call, start=start, title=title if start else None))
        if error:
            return error
        return ("Recording started." if start else "Recording stopped.")

    async def _tool_vc_invite_link(self, args: dict[str, Any]) -> str:
        can_unmute = _as_bool(args.get("can_self_unmute"), False)
        client = self._assistant
        if client is None or self.chat_id is None or self._private_call:
            return "There is no group voice chat to share right now."
        try:
            from telethon import functions
            call = await self._resolve_call_ref()
            if call is None:
                return "No active voice chat was found in this group."
            result = await client(
                functions.phone.ExportGroupCallInviteRequest(
                    call=call, can_self_unmute=can_unmute))
        except Exception as exc:  # health: allow BLE001 -- spoken plainly
            self._call_ref = None
            return (f"That did not work ({type(exc).__name__}). The "
                    "assistant account may not have admin rights here.")
        link = str(getattr(result, "link", "") or "")
        if not link:
            return "Telegram returned no invite link."
        await self._send_call_message(f"Voice chat invite link: {link}",
                                      force=True)
        if _TEXT_ACTOR.get() is not None:
            return f"Voice chat invite link: {link}"
        return ("The invite link is posted in the in-call messages. "
                "Tell the speaker it is there; do not read the link aloud.")

    async def _tool_vc_message(self, args: dict[str, Any]) -> str:
        text = str(args.get("text") or "").strip()
        if not text:
            return "What message? Ask the speaker."
        if await self._send_call_message(text[:500], force=True):
            return "Posted to the in-call messages."
        return ("The in-call message could not be posted. Tell the "
                "speaker plainly.")

    _TOOL_HANDLERS = {
        "ask_hermes": _tool_ask_hermes,
        "vc_participants": _tool_vc_participants,
        "vc_invite": _tool_vc_invite,
        "vc_mute": _tool_vc_mute,
        "vc_unmute": _tool_vc_unmute,
        "vc_volume": _tool_vc_volume,
        "vc_leave": _tool_vc_leave,
        "vc_end": _tool_vc_end,
        "vc_title": _tool_vc_title,
        "vc_join_muted": _tool_vc_join_muted,
        "vc_messages": _tool_vc_messages,
        "vc_record": _tool_vc_record,
        "vc_invite_link": _tool_vc_invite_link,
        "vc_message": _tool_vc_message,
    }

    # --- vision intake --------------------------------------------------------
    def _on_video_frame(self, frame: VcVideoFrame) -> None:
        """Bridge callback: one raw I420 camera/screen frame.

        The pipeline gate (Vision setting + Gemini's 1 fps cap) runs
        synchronously so excess frames cost nothing; conversion and
        the Gemini send run as a background task. Fail-open: a video
        failure is logged in the pipeline, audio never waits on it.
        """
        pipeline = self._video_pipeline
        if pipeline is None or self.state != "live":
            return
        if pipeline.accept(frame):
            self._spawn(pipeline.deliver(frame))

    async def _send_video_jpeg(self, jpeg: bytes) -> bool:
        gemini = self._gemini
        if gemini is None or self.state != "live" or not jpeg:
            return False
        send = getattr(gemini, "send_image", None)
        if send is None:
            return False
        return bool(await send(jpeg))

    async def send_image(self, jpeg: bytes) -> bool:
        """Show one JPEG frame to Gemini (photo sent in chat, etc.).

        Gated by voice_live.vision. The caller supplies the frame
        (photo sent in chat); VC camera/screen frames arrive through
        _on_video_frame instead. False when vision is off, no live
        session, or the frame is empty.
        """
        if not _config().get("vision"):
            return False
        gemini = self._gemini
        if gemini is None or self.state != "live" or not jpeg:
            return False
        send = getattr(gemini, "send_image", None)
        if send is None:
            return False
        return bool(await send(jpeg))

    # --- auto-join (beta) -------------------------------------------------------
    async def handle_group_call_participant_update(
        self, *, chat_id: int, user_id: int, action: str,
        chat_title: str = "", owner_name: str = "",
        ask_hermes: AskHermes | None = None,
        on_loss: Notice | None = None, on_speaking: Notice | None = None,
        on_joined: Notice | None = None, on_heard: Notice | None = None,
        on_left: Notice | None = None, on_transcript: Notice | None = None,
    ) -> dict[str, Any]:
        """Adapter entry point for group-call participant updates.

        Gated by voice_live.auto_join (beta, default off). When the
        owner joins/starts a call, join it; when the owner leaves the
        call we are in, leave. ``ask_hermes`` must be supplied by the
        adapter (it owns the Hermes turn); without it a due join is
        reported, not attempted.
        """
        cfg = _config()
        if not _as_bool(cfg.get("auto_join"), False):
            return {"ok": True, "ignored": "auto_join is off"}
        if int(user_id) not in owner_ids(cfg):
            return {"ok": True, "ignored": "not the owner"}
        verb = str(action or "").strip().lower()
        if verb in ("joined", "join", "started", "start"):
            if self.state == "live" and self.chat_id == int(chat_id):
                return {"ok": True, "already_live": True}
            if self.state != "idle":
                return {"ok": False,
                        "error": "Live voice is already active elsewhere."}
            if ask_hermes is None:
                return {"ok": False, "due": True,
                        "error": "Owner joined; adapter must supply "
                                 "ask_hermes for auto-join to proceed."}
            return await self.join(
                chat_id=int(chat_id), chat_title=chat_title,
                owner_name=owner_name, ask_hermes=ask_hermes,
                on_loss=on_loss, on_speaking=on_speaking,
                on_joined=on_joined, on_heard=on_heard, on_left=on_left,
                on_transcript=on_transcript)
        if verb in ("left", "leave", "ended", "end"):
            if self.state == "live" and self.chat_id == int(chat_id):
                return await self.leave(reason="owner left the voice chat")
            return {"ok": True, "ignored": "not in that call"}
        return {"ok": True, "ignored": f"unknown action {action!r}"}

    # --- scheduled live ---------------------------------------------------------
    def _schedules_config_path(self) -> Path:
        return global_home(self._resolve_home()) / "config.yaml"

    def list_schedules(self) -> list[dict[str, Any]]:
        """voice_live.schedules from the global root config."""
        try:
            from hermes_cli.config import read_user_config_raw
            cfg = read_user_config_raw(self._schedules_config_path())
        except Exception:  # health: allow BLE001 -- unreadable = none
            return []
        section = cfg.get("voice_live") if isinstance(cfg, dict) else None
        raw = section.get("schedules") if isinstance(section, dict) else None
        return [dict(item) for item in raw or [] if isinstance(item, dict)]

    def _save_schedules(self, schedules: list[dict[str, Any]]) -> None:
        from hermes_cli.config import (
            atomic_config_write, require_readable_config_before_write,
        )
        path = self._schedules_config_path()
        cfg = require_readable_config_before_write(path)
        section = cfg.get("voice_live")
        if not isinstance(section, dict):
            section = {}
            cfg["voice_live"] = section
        section["schedules"] = schedules
        atomic_config_write(path, cfg)

    def add_schedule(self, chat_id: int, at: float, *,
                     chat_title: str = "", repeat: str = "") -> dict[str, Any]:
        """Add a scheduled join. ``at`` is epoch seconds; ``repeat`` is
        "", "daily" or "weekly". Returns the stored entry (with id)."""
        if repeat not in ("", "daily", "weekly"):
            raise LiveVoiceError("Repeat must be daily, weekly, or empty.")
        entry = {
            "id": secrets.token_hex(4),
            "chat_id": int(chat_id),
            "chat_title": str(chat_title or ""),
            "at": float(at),
            "repeat": repeat,
            "enabled": True,
        }
        schedules = self.list_schedules()
        schedules.append(entry)
        self._save_schedules(schedules)
        return dict(entry)

    def cancel_schedule(self, schedule_id: str) -> bool:
        schedules = self.list_schedules()
        kept = [item for item in schedules
                if str(item.get("id")) != str(schedule_id)]
        if len(kept) == len(schedules):
            return False
        self._save_schedules(kept)
        return True

    async def check_schedules(
        self, *, now: float | None = None,
        ask_hermes: AskHermes | None = None, owner_name: str = "",
        on_loss: Notice | None = None, on_speaking: Notice | None = None,
        on_joined: Notice | None = None, on_heard: Notice | None = None,
        on_left: Notice | None = None, on_transcript: Notice | None = None,
    ) -> list[dict[str, Any]]:
        """Join every due schedule; advance repeats, disable one-shots.

        A due entry that cannot join yet (busy elsewhere, or no
        ask_hermes supplied by the timer owner) stays enabled and due,
        reported plainly, so the next check retries it.
        """
        moment = time.time() if now is None else float(now)
        schedules = self.list_schedules()
        results: list[dict[str, Any]] = []
        changed = False
        for entry in schedules:
            if not entry.get("enabled", True):
                continue
            try:
                due_at = float(entry.get("at") or 0)
                chat_id = int(entry.get("chat_id"))
            except (TypeError, ValueError):
                continue
            if due_at > moment:
                continue
            result: dict[str, Any] = {"id": entry.get("id"),
                                      "chat_id": chat_id}
            if self.state == "live" and self.chat_id == chat_id:
                result["already_live"] = True
            elif self.state != "idle":
                result["error"] = "Live voice is already active elsewhere."
                results.append(result)
                continue
            elif ask_hermes is None:
                result["error"] = ("Due, but no ask_hermes was supplied; "
                                   "the timer owner must pass one.")
                results.append(result)
                continue
            else:
                try:
                    joined = await self.join(
                        chat_id=chat_id,
                        chat_title=str(entry.get("chat_title") or ""),
                        owner_name=owner_name, ask_hermes=ask_hermes,
                        on_loss=on_loss, on_speaking=on_speaking,
                        on_joined=on_joined, on_heard=on_heard,
                        on_left=on_left, on_transcript=on_transcript)
                    result["joined"] = bool(joined.get("ok"))
                except LiveVoiceError as exc:
                    result["error"] = str(exc)
                    results.append(result)
                    continue
            repeat = str(entry.get("repeat") or "")
            if repeat in ("daily", "weekly"):
                step = 86400.0 if repeat == "daily" else 604800.0
                while float(entry["at"]) <= moment:
                    entry["at"] = float(entry["at"]) + step
            else:
                entry["enabled"] = False
            changed = True
            results.append(result)
        if changed:
            self._save_schedules(schedules)
        return results

    async def schedule_timer_loop(self, ask_hermes: AskHermes, *,
                                  interval_s: float = 30.0,
                                  owner_name: str = "") -> None:
        """Timer the adapter/slash slice may spawn; checks on interval."""
        while True:
            try:
                await self.check_schedules(ask_hermes=ask_hermes,
                                           owner_name=owner_name)
            except Exception:  # health: allow BLE001 -- timer must survive
                log.warning("live voice schedule check failed", exc_info=True)
            await asyncio.sleep(max(5.0, interval_s))


_MANAGER: LiveVoiceManager | None = None


def get_manager() -> LiveVoiceManager:
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = LiveVoiceManager()
    return _MANAGER
