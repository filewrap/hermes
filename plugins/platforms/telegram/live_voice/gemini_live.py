"""Gemini Live WebSocket client: ears and mouth only, never the brain.

Hermes owns joining, leaving, memory and decisions. This client streams
mic PCM to Gemini Live, streams spoken PCM back, surfaces transcripts,
and forwards the one declared tool call (``ask_hermes``) to Hermes.
Wire shape ported from filewrap/Parlay (voice/gemini_ws.py), extended
with function calling and input/output transcription per Google's
Live API docs: tools declared in setup, model emits ``toolCall``,
client answers with ``toolResponse``.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from websockets.asyncio.client import connect

log = logging.getLogger(__name__)

_ENDPOINT = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
# Ephemeral-token transport (Google docs, v1beta): same socket, token
# auth instead of API key. Tokens are minted by a deployment endpoint
# (voice_live.token_url); see token.py, ported from Parlay.
_CONSTRAINED_ENDPOINT = _ENDPOINT + "Constrained"

# Free-tier Live models (Google pricing/docs, checked 2026-12-08).
# voice_live.model accepts a name or its 1-based number here; unknown
# future names pass through untouched.
LIVE_MODELS = (
    "gemini-3.8-live",
    "gemini-4-live",
    "gemini-3.8-live-extended-thinking",
    "gemini-3.1-flash-live-preview",
    "gemini-4-live-translate",
    "gemini-3.5-transcribe-live",
    "gemini-3.5-live-translate-preview",
    # Luvi token models: the Luvi mint endpoint constrains its tokens
    # to these (capture 2026-12-08: model + fallbackModel), so they
    # must be selectable like every other Live model.
    "gemini-2.5-flash-native-audio-preview-12-2025",
    "gemini-2.5-flash-preview-native-audio-dialog",
)

LUVI_TOKEN_MODEL = "gemini-2.5-flash-native-audio-preview-12-2025"
LUVI_FALLBACK_MODEL = "gemini-2.5-flash-preview-native-audio-dialog"
LUVI_MODELS = (LUVI_TOKEN_MODEL, LUVI_FALLBACK_MODEL)


TRANSLATE_MODEL = "gemini-4-live-translate"


def resolve_model(raw: str) -> str:
    """Model name or 1-based number from LIVE_MODELS; default first."""
    value = str(raw or "").strip()
    if not value:
        return LIVE_MODELS[0]
    if value.isdigit() and 1 <= int(value) <= len(LIVE_MODELS):
        return LIVE_MODELS[int(value) - 1]
    return value
_INPUT_MIME = "audio/pcm;rate=16000"
_MAX_RECONNECTS = 5
_BACKOFF_BASE_S = 0.5
_BACKOFF_MAX_S = 8.0
_PING_INTERVAL_S = 20.0
_PING_TIMEOUT_S = 20.0

ToolHandler = Callable[[str, dict[str, Any]], Awaitable[str]]


def is_quota_error(text: object) -> bool:
    """True for Gemini quota refusals (WS close 1011 / quota wording).

    Seen live 2026-12-08: token transport socket closed 1011 "You
    exceeded your current quota" — that transport's project quota is
    spent, but the API-key transport (a different project) may work.
    """
    lowered = str(text or "").lower()
    return "1011" in lowered or "quota" in lowered


class GeminiLiveError(RuntimeError):
    """The Gemini Live session could not be opened or was lost."""

    def __init__(self, message: str, *, quota: bool | None = None) -> None:
        super().__init__(message)
        self.quota = is_quota_error(message) if quota is None else quota


@dataclass
class LiveEvent:
    kind: str  # audio | text | interrupted | turn_complete | input/output_transcript
    pcm: bytes = b""
    text: str = ""


@dataclass
class GeminiLiveConfig:
    api_key: str = ""
    model: str = "gemini-3.8-live"  # 2.5 native-audio preview shut down 2026-11-17
    voice: str = ""
    modality: str = "AUDIO"  # or "TEXT" for transcript-only replies
    system_instruction: str = ""
    tool_declaration: dict[str, Any] = field(default_factory=dict)
    tool_declarations: list[dict[str, Any]] = field(default_factory=list)
    # Google Search grounding (voice_live.grounding, default off):
    # setup tools gain {"google_search": {}} beside the declarations.
    grounding: bool = False
    # When set, mint ephemeral tokens from this deployment endpoint and
    # connect token-authenticated instead of with the API key.
    token_url: str = ""
    token_ttl_s: float = 1500.0
    # Preferred transport: "api_key" (Gemini) or "ephemeral_token"
    # (Luvi); "" infers from token_url presence. The other credential
    # stays available for quota fallback either direction.
    transport: str = ""


def parse_frame(message: dict[str, Any]) -> list[LiveEvent]:
    """Pure frame -> events mapping, unit-tested without a socket."""
    events: list[LiveEvent] = []
    content = message.get("serverContent")
    if not isinstance(content, dict):
        return events
    if content.get("interrupted"):
        events.append(LiveEvent("interrupted"))
    for key, kind in (("inputTranscription", "input_transcript"),
                      ("outputTranscription", "output_transcript")):
        part = content.get(key)
        text = part.get("text") if isinstance(part, dict) else None
        if isinstance(text, str) and text:
            events.append(LiveEvent(kind, text=text))
    turn = content.get("modelTurn")
    if isinstance(turn, dict):
        for part in turn.get("parts") or []:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                events.append(LiveEvent("text", text=text))
            inline = part.get("inlineData")
            data = inline.get("data") if isinstance(inline, dict) else None
            if data:
                events.append(LiveEvent("audio", pcm=base64.b64decode(data)))
    if content.get("turnComplete"):
        events.append(LiveEvent("turn_complete"))
    return events


def tool_calls_of(message: dict[str, Any]) -> list[dict[str, Any]]:
    call = message.get("toolCall")
    if not isinstance(call, dict):
        return []
    return [c for c in call.get("functionCalls") or [] if isinstance(c, dict)]


class GeminiLiveClient:
    """One Gemini Live session with reconnect + resumption."""

    def __init__(self, config: GeminiLiveConfig, on_tool_call: ToolHandler) -> None:
        self._config = config
        self._on_tool_call = on_tool_call
        self._ws: Any = None
        self._resume_handle: str | None = None
        self._closed = False
        self._send_lock = asyncio.Lock()
        self._background: set[asyncio.Task[Any]] = set()
        self._tool_tasks: dict[str, asyncio.Task[Any]] = {}
        self._last_activity = time.monotonic()
        self._keepalive_task: asyncio.Task[Any] | None = None
        self._audio_chunks_sent = 0
        self._token_source: Any = None
        if config.token_url:
            from .token import EphemeralTokenSource
            self._token_source = EphemeralTokenSource(
                config.token_url, ttl_s=config.token_ttl_s)
        # Transport actually in use; flips to api_key for the rest of
        # the session after a token-quota fallback (see open()).
        self._use_token = (config.transport == "ephemeral_token"
                           or (not config.transport and bool(config.token_url)))
        self.transport_used = ""
        # Model the socket actually opened with; on token transport
        # this may be the mint-returned model, not the selected one.
        self.model_used = config.model
        self.quota_state = ""
        self.fallback_attempted = False

    def _setup_message(self, model: str | None = None) -> dict[str, Any]:
        generation: dict[str, Any] = {"responseModalities": [self._config.modality]}
        if self._config.voice:
            generation["speechConfig"] = {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self._config.voice}}
            }
        model = model or self._config.model
        setup: dict[str, Any] = {
            "model": model if model.startswith("models/") else f"models/{model}",
            "generationConfig": generation,
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            # Sliding-window compression lifts the ~15-minute audio
            # session cap so long calls continue automatically.
            "contextWindowCompression": {"slidingWindow": {}},
            "sessionResumption": (
                {"handle": self._resume_handle} if self._resume_handle else {}
            ),
        }
        if self._config.system_instruction:
            setup["systemInstruction"] = {
                "parts": [{"text": self._config.system_instruction}]
            }
        declarations = list(self._config.tool_declarations)
        if self._config.tool_declaration and \
                self._config.tool_declaration not in declarations:
            declarations.insert(0, self._config.tool_declaration)
        tools: list[dict[str, Any]] = []
        if declarations:
            tools.append({"functionDeclarations": declarations})
        if self._config.grounding:
            tools.append({"google_search": {}})
        if tools:
            setup["tools"] = tools
        return {"setup": setup}

    async def open(self) -> None:
        self._closed = False
        try:
            await self._connect()
        except GeminiLiveError as exc:
            # Token-project quota spent (1011): one retry on the
            # API-key transport, a different project/quota. The
            # session then stays on API key, reconnects included.
            other = (bool(self._config.api_key) if self._use_token
                     else bool(self._config.token_url))
            if not (exc.quota and other):
                raise
            self.fallback_attempted = True
            was_token = self._use_token
            self._use_token = not was_token
            if not self._use_token and self._config.model in LUVI_MODELS:
                # Luvi model name cannot ride the Gemini transport.
                self._config.model = LIVE_MODELS[0]
            log.warning("Gemini Live %s transport quota exceeded; "
                        "retrying once with %s transport",
                        "Luvi" if was_token else "Gemini",
                        "Gemini" if was_token else "Luvi")
            await self._connect()
            self.quota_state = ("Luvi quota exceeded; Gemini ok" if was_token
                                else "Gemini quota exceeded; Luvi ok")
            log.info("Gemini Live connected via %s transport "
                     "after quota fallback",
                     "Gemini" if was_token else "Luvi")
        self._last_activity = time.monotonic()
        if self._keepalive_task is None or self._keepalive_task.done():
            self._keepalive_task = asyncio.create_task(self._keepalive())

    async def _connect(self) -> None:
        transport = "ephemeral_token" if self._use_token else "api_key"
        try:
            model = self._config.model
            if self._use_token:
                token = await self._token_source.token()
                url = f"{_CONSTRAINED_ENDPOINT}?access_token={token}"
                # A constrained token only works with the model the
                # mint endpoint bound it to (Luvi returns model +
                # fallbackModel). Selected non-Luvi model + mint
                # model present: use the mint model for this session.
                mint_model = str(getattr(self._token_source, "model", "")
                                 or "").strip()
                if mint_model and model not in LUVI_MODELS:
                    log.info("Gemini Live Luvi transport: using "
                             "mint-returned model %s instead of "
                             "selected %s", mint_model, model)
                    model = mint_model
            else:
                url = f"{_ENDPOINT}?key={self._config.api_key}"
            self.model_used = model
            self._ws = await connect(
                url,
                max_size=None,
                ping_interval=_PING_INTERVAL_S,
                ping_timeout=_PING_TIMEOUT_S,
            )
            log.info("Gemini Live sending setup (model=%s, modality=%s, "
                     "voice=%s, resume=%s)", model,
                     self._config.modality,
                     self._config.voice or "<default>",
                     bool(self._resume_handle))
            await self._ws.send(json.dumps(self._setup_message(model)))
            first = _decode(await self._ws.recv())
            if "error" in first:
                raise GeminiLiveError(f"Gemini Live setup failed: {first['error']}")
            if "setupComplete" not in first:
                log.warning("Gemini Live first frame was not setupComplete: %s",
                            sorted(first.keys()))
        except GeminiLiveError as exc:
            if exc.quota:
                self.quota_state = "exceeded"
            await self._teardown()
            raise
        except Exception as exc:
            if is_quota_error(exc):
                self.quota_state = "exceeded"
            await self._teardown()
            raise GeminiLiveError(f"could not open Gemini Live socket: {exc}") from exc
        self.transport_used = transport
        if not self.quota_state:
            self.quota_state = "ok"
        log.info("Gemini Live socket open (model=%s, transport=%s, resume=%s)",
                 model, transport, bool(self._resume_handle))

    async def close(self) -> None:
        self._closed = True
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            self._keepalive_task = None
        await self._teardown()
        log.info("Gemini Live closed (audio chunks sent=%d)",
                 self._audio_chunks_sent)

    async def _keepalive(self) -> None:
        """Gemini closes idle sessions (1008 client inactivity, seen live
        2026-12-08 after ~3.5 quiet minutes); WS pings do not count as
        activity. A short silence chunk every idle half-minute keeps the
        session alive without triggering a reply."""
        silence = b"\x00" * 5120  # 160 ms of 16 kHz mono silence
        while not self._closed:
            await asyncio.sleep(15)
            if self._closed or self._ws is None:
                continue
            if time.monotonic() - self._last_activity >= 30:
                log.info("Gemini Live idle keepalive (silence chunk)")
                await self.send_audio(silence)

    async def _teardown(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # health: allow BLE001 -- close is best-effort
                log.debug("error closing Gemini Live socket", exc_info=True)

    async def _send(self, frame: dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None or self._closed:
            return False
        async with self._send_lock:
            try:
                await ws.send(json.dumps(frame))
                return True
            except Exception as exc:  # health: allow BLE001 -- loop reconnects
                log.warning("Gemini Live send failed: %s", exc)
                return False

    async def send_audio(self, pcm16k: bytes) -> None:
        if not pcm16k:
            return
        self._last_activity = time.monotonic()
        self._audio_chunks_sent += 1
        if self._audio_chunks_sent == 1:
            log.info("Gemini Live first audio chunk sent (%d bytes)",
                     len(pcm16k))
        elif self._audio_chunks_sent % 500 == 0:
            log.info("Gemini Live audio chunks sent: %d",
                     self._audio_chunks_sent)
        # Current wire shape per Google docs: realtimeInput.audio.
        # mediaChunks is deprecated and silently ignored on newer
        # models (proven live 2026-12-08: strong speech, no transcript).
        await self._send({"realtimeInput": {"audio": {
            "mimeType": _INPUT_MIME,
            "data": base64.b64encode(pcm16k).decode("ascii"),
        }}})

    async def send_image(self, jpeg: bytes) -> bool:
        """Send one JPEG frame (vision intake).

        Wire shape per Gemini Live docs: realtimeInput.video carries
        image frames (mimeType image/jpeg), the same field a camera
        stream uses at ~1 fps. Parlay has no vision path to port.
        """
        if not jpeg:
            return False
        self._last_activity = time.monotonic()
        sent = await self._send({"realtimeInput": {"video": {
            "mimeType": "image/jpeg",
            "data": base64.b64encode(jpeg).decode("ascii"),
        }}})
        return sent is not False

    async def send_context(self, text: str) -> None:
        """Inject context (e.g. who is speaking) without forcing a reply."""
        if text:
            self._last_activity = time.monotonic()
            await self._send({"clientContent": {
                "turns": [{"role": "user", "parts": [{"text": text}]}],
                "turnComplete": False,
            }})

    async def send_turn(self, text: str) -> None:
        """Send a complete user turn, forcing a spoken reply.

        Used for the join greeting: without it the voice sits silent
        until someone speaks, which reads as dead in the call.
        """
        if text:
            self._last_activity = time.monotonic()
            log.info("Gemini Live turn sent (chars=%d)", len(text))
            await self._send({"clientContent": {
                "turns": [{"role": "user", "parts": [{"text": text}]}],
                "turnComplete": True,
            }})

    async def _answer_tool_calls(self, calls: list[dict[str, Any]]) -> None:
        responses = []
        for call in calls:
            name = str(call.get("name") or "")
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            try:
                result = await self._on_tool_call(name, args)
            except Exception as exc:  # health: allow BLE001 -- tool failure is spoken, not fatal
                log.exception("live voice tool call failed")
                result = f"That failed inside Hermes: {type(exc).__name__}. Tell the user plainly."
            responses.append({
                "id": call.get("id"), "name": name,
                "response": {"result": result},
            })
        await self._send({"toolResponse": {"functionResponses": responses}})

    async def events(self) -> AsyncIterator[LiveEvent]:
        """Yield events, reconnecting across drops and session time-limits."""
        reconnects = 0
        while not self._closed:
            try:
                async for event in self._read_once():
                    reconnects = 0
                    yield event
            except GeminiLiveError:
                raise
            except Exception as exc:  # health: allow BLE001 -- reconnect path below
                log.warning("Gemini Live socket receive error: %s", exc)
            if self._closed:
                break
            reconnects += 1
            if reconnects > _MAX_RECONNECTS:
                raise GeminiLiveError("Gemini Live socket lost and could not be resumed")
            await self._teardown()
            await asyncio.sleep(min(_BACKOFF_MAX_S, _BACKOFF_BASE_S * 2 ** (reconnects - 1)))
            try:
                await self._connect()
            except GeminiLiveError as exc:
                log.warning("Gemini Live reconnect attempt %d failed: %s", reconnects, exc)

    async def _read_once(self) -> AsyncIterator[LiveEvent]:
        ws = self._ws
        if ws is None:
            return
        async for raw in ws:
            message = _decode(raw)
            update = message.get("sessionResumptionUpdate")
            if isinstance(update, dict) and update.get("newHandle"):
                self._resume_handle = update["newHandle"]
            if message.get("goAway"):
                log.warning("Gemini Live goAway received; resumption will reconnect")
            calls = tool_calls_of(message)
            if calls:
                task = asyncio.create_task(self._answer_tool_calls(calls))
                self._background.add(task)
                task.add_done_callback(self._background.discard)
                for call in calls:
                    if call.get("id"):
                        self._tool_tasks[str(call["id"])] = task
            cancel = message.get("toolCallCancellation")
            if isinstance(cancel, dict):
                for call_id in cancel.get("ids") or []:
                    task = self._tool_tasks.pop(str(call_id), None)
                    if task is not None:
                        task.cancel()
            for event in parse_frame(message):
                yield event


def _decode(raw: Any) -> dict[str, Any]:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        message = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise GeminiLiveError(f"invalid Gemini Live frame: {exc}") from exc
    return message if isinstance(message, dict) else {}
