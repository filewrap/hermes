"""No-Gemini local voice pipeline: VAD -> ASR service -> Hermes -> TTS service.

Self-contained alternative transport brain for live voice, intended to sit
beside the Gemini Live path in ``plugins/platforms/telegram/live_voice/``.
It reuses the existing VC frame format (48 kHz stereo, 10 ms frames from
``vc_bridge``) and the existing converters in ``.audio``; it adds no
dependency beyond the standard library.

Service interfaces (single route each, deliberately no fallback stack --
the deployment route for these services is not settled yet):

* ASR (standalone sherpa-onnx service): ``POST asr_url`` with the raw
  utterance as PCM16 little-endian mono at 16 kHz
  (``Content-Type: audio/L16; rate=16000``). Response is JSON
  ``{"text": "...", "language": "hi"}`` (``language`` optional).
* TTS (Piper service): ``POST tts_url`` with JSON
  ``{"text": "...", "language": "hi"}`` (``language`` optional).
  Response body is raw PCM16 little-endian mono; its sample rate comes
  from the ``X-Sample-Rate`` header (default 22050, Piper's usual rate).
  The module resamples to 48 kHz stereo call frames itself.

Turn flow: ``feed_frame`` runs a silence VAD over inbound frames; a
completed utterance is transcribed and handed to ``on_utterance(text,
speaker_id)``. ``classify_turn`` splits short conversational turns
(``"auxiliary"``, fast model) from action/longer turns (``"task"``, full
Hermes turn) -- dynamic/hybrid routing, decided per utterance.
``speak`` synthesizes a reply and enqueues call frames; the bridge pump
drains them with ``pull(CALL_FRAME_BYTES)``.

Limits, plainly: the VAD is an RMS threshold, not a speech model, so
loud non-speech (music, TV) counts as speech and quiet speech below the
threshold is missed. Echo handling is a guard (ignore inbound while
playing back, unless barge-in is on), not echo cancellation. Nothing
here joins a call, picks a model, or runs a Hermes turn -- the manager
wires those.
"""
from __future__ import annotations

import array
import asyncio
import inspect
import json
import logging
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from .audio import CALL_FRAME_BYTES, FRAME_MS, call_to_gemini, pcm_level

log = logging.getLogger(__name__)

ASR_RATE = 16_000          # what call_to_gemini produces; sherpa input
CALL_RATE = 48_000
DEFAULT_TTS_RATE = 22_050  # Piper's usual output rate
DEFAULT_HOLDING_LINE = "One moment."
_ENV_ASR_URL = "HERMES_VOICE_ASR_URL"
_ENV_TTS_URL = "HERMES_VOICE_TTS_URL"


class LocalVoiceError(RuntimeError):
    """Plain, user-facing local-voice failure (config or service)."""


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


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass
class LocalVoiceConfig:
    """Config for the local pipeline, built from the voice_live cfg dict.

    ``enabled`` is a beta flag: off by default, and while off the
    pipeline ignores inbound frames and refuses to speak, so wiring it
    in cannot change a call until someone turns it on.
    """

    enabled: bool = False
    asr_url: str = ""
    tts_url: str = ""
    silence_ms: int = 600        # clamped to 500..700 in __post_init__
    rms_threshold: int = 500     # RMS (0..32767) at/above which a frame is speech
    min_speech_ms: int = 200     # shorter bursts are discarded as noise
    owner_only: bool = False
    owner_ids: frozenset[int] = frozenset()
    barge_in: bool = False
    holding_line: str = DEFAULT_HOLDING_LINE
    service_timeout_s: float = 15.0

    def __post_init__(self) -> None:
        self.enabled = _as_bool(self.enabled, False)
        self.asr_url = str(self.asr_url or "").strip()
        self.tts_url = str(self.tts_url or "").strip()
        # Silence decides the turn; outside 500..700 ms it either cuts
        # speakers off mid-thought or makes every reply feel late.
        self.silence_ms = max(500, min(700, _as_int(self.silence_ms, 600)))
        self.rms_threshold = max(1, _as_int(self.rms_threshold, 500))
        self.min_speech_ms = max(FRAME_MS, _as_int(self.min_speech_ms, 200))
        self.owner_only = _as_bool(self.owner_only, False)
        self.barge_in = _as_bool(self.barge_in, False)
        ids: set[int] = set()
        raw_ids: Iterable[Any] = (
            self.owner_ids if isinstance(self.owner_ids, (list, tuple, set, frozenset))
            else [self.owner_ids])
        for value in raw_ids:
            try:
                ids.add(int(str(value).strip()))
            except (TypeError, ValueError):
                continue
        self.owner_ids = frozenset(ids)
        self.holding_line = str(self.holding_line or "").strip() or DEFAULT_HOLDING_LINE
        self.service_timeout_s = max(0.1, _as_float(self.service_timeout_s, 15.0))

    @classmethod
    def from_cfg(cls, cfg: dict[str, Any] | None) -> "LocalVoiceConfig":
        """Build from a voice_live cfg dict.

        Accepts either the section itself or a nested ``local`` /
        ``local_pipeline`` sub-dict (nested wins). Env
        ``HERMES_VOICE_ASR_URL`` / ``HERMES_VOICE_TTS_URL`` override the
        configured service URLs, so a host can point at its services
        without editing config.
        """
        section: dict[str, Any] = dict(cfg) if isinstance(cfg, dict) else {}
        for key in ("local_pipeline", "local"):
            nested = section.get(key)
            if isinstance(nested, dict):
                section.update(nested)
        owner_ids = section.get("owner_ids", section.get("owner_id", ()))
        config = cls(
            enabled=section.get("enabled", section.get("beta", False)),
            asr_url=section.get("asr_url", ""),
            tts_url=section.get("tts_url", ""),
            silence_ms=section.get("silence_ms", 600),
            rms_threshold=section.get("rms_threshold", 500),
            min_speech_ms=section.get("min_speech_ms", 200),
            owner_only=section.get("owner_only", False),
            owner_ids=owner_ids if owner_ids is not None else (),
            barge_in=section.get("barge_in", False),
            holding_line=section.get("holding_line", DEFAULT_HOLDING_LINE),
            service_timeout_s=section.get(
                "service_timeout_s", section.get("service_timeout", 15.0)),
        )
        env_asr = os.environ.get(_ENV_ASR_URL, "").strip()
        env_tts = os.environ.get(_ENV_TTS_URL, "").strip()
        if env_asr:
            config.asr_url = env_asr
        if env_tts:
            config.tts_url = env_tts
        return config

    def missing_services(self) -> list[str]:
        """Names of services with no URL; empty when both are set."""
        missing = []
        if not self.asr_url:
            missing.append("ASR")
        if not self.tts_url:
            missing.append("TTS")
        return missing


# --------------------------------------------------------------------------
# Silence VAD
# --------------------------------------------------------------------------

class SilenceVad:
    """RMS-threshold VAD over 10 ms 48 kHz stereo call frames.

    ``feed`` returns the finished utterance as PCM16 16 kHz mono (via
    ``audio.call_to_gemini`` -- the converter is rename-agnostic, it is
    just 48 kHz stereo -> 16 kHz mono) once ``silence_ms`` of
    consecutive silent frames follow speech, else ``None``. Bursts with
    less than ``min_speech_ms`` of voiced frames are discarded.
    ``on_event`` (optional) receives ``"speech_start"`` /
    ``"speech_end"``. A short pre-roll is kept so the first syllable is
    not clipped by the threshold crossing.

    Mic-mute is a hard close: ``close()`` discards any partial utterance
    and emits nothing -- muted audio must never become a turn.
    """

    def __init__(
        self,
        *,
        silence_ms: int = 600,
        rms_threshold: int = 500,
        min_speech_ms: int = 200,
        preroll_ms: int = 100,
        on_event: Callable[[str], None] | None = None,
    ) -> None:
        self.silence_frames = max(1, round(silence_ms / FRAME_MS))
        self.rms_threshold = max(1, int(rms_threshold))
        self.min_speech_frames = max(1, round(min_speech_ms / FRAME_MS))
        self._preroll: deque[bytes] = deque(maxlen=max(0, preroll_ms // FRAME_MS))
        self._on_event = on_event
        self._frames: list[bytes] = []
        self._voiced_frames = 0
        self._silent_run = 0
        self.in_speech = False

    def _emit(self, event: str) -> None:
        if self._on_event is not None:
            try:
                self._on_event(event)
            except Exception:  # health: allow BLE001 -- observer only
                log.debug("local voice VAD event handler failed", exc_info=True)

    def feed(self, frame: bytes) -> bytes | None:
        """Feed one call frame; return a finished utterance or None."""
        if not frame:
            return None
        _, rms = pcm_level(frame)
        voiced = rms >= self.rms_threshold
        if not self.in_speech:
            if not voiced:
                self._preroll.append(frame)
                return None
            self.in_speech = True
            self._frames = list(self._preroll) + [frame]
            self._preroll.clear()
            self._voiced_frames = 1
            self._silent_run = 0
            self._emit("speech_start")
            return None
        self._frames.append(frame)
        if voiced:
            self._voiced_frames += 1
            self._silent_run = 0
            return None
        self._silent_run += 1
        if self._silent_run < self.silence_frames:
            return None
        return self._finish()

    def _finish(self) -> bytes | None:
        frames, voiced = self._frames, self._voiced_frames
        self._reset()
        self._emit("speech_end")
        if voiced < self.min_speech_frames:
            return None
        # Drop the trailing silence that ended the turn; keep the speech.
        keep = frames[: len(frames) - self.silence_frames] or frames
        return b"".join(call_to_gemini(frame) for frame in keep)

    def _reset(self) -> None:
        self._frames = []
        self._voiced_frames = 0
        self._silent_run = 0
        self.in_speech = False
        self._preroll.clear()

    def close(self) -> None:
        """Hard close (mic mute / call end): discard the partial, emit nothing."""
        was_speaking = self.in_speech
        self._reset()
        if was_speaking:
            self._emit("speech_end")


# --------------------------------------------------------------------------
# ASR / TTS service clients (stdlib urllib; sync core + async wrapper)
# --------------------------------------------------------------------------

@dataclass
class AsrResult:
    text: str
    language: str = ""


def _post(url: str, body: bytes, headers: dict[str, str],
          timeout_s: float, service: str) -> tuple[bytes, Any]:
    if not url:
        raise LocalVoiceError(f"Local voice {service} service URL is not configured.")
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            return response.read(), response.headers
    except urllib.error.HTTPError as exc:
        raise LocalVoiceError(
            f"Local voice {service} service returned HTTP {exc.code}.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LocalVoiceError(
            f"Local voice {service} service is unreachable ({exc}).") from exc


class AsrClient:
    """Client for the standalone sherpa-onnx ASR service (see module doc)."""

    def __init__(self, url: str, *, timeout_s: float = 15.0) -> None:
        self.url = str(url or "").strip()
        self.timeout_s = max(0.1, float(timeout_s))

    def transcribe(self, pcm16k_mono: bytes) -> AsrResult:
        """Blocking transcription; run it in an executor from async code."""
        if not pcm16k_mono:
            return AsrResult(text="")
        body, _headers = _post(
            self.url, pcm16k_mono,
            {"Content-Type": f"audio/L16; rate={ASR_RATE}",
             "X-Sample-Rate": str(ASR_RATE)},
            self.timeout_s, "ASR")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LocalVoiceError(
                "Local voice ASR service returned a non-JSON response.") from exc
        if not isinstance(payload, dict) or "text" not in payload:
            raise LocalVoiceError(
                "Local voice ASR service response has no 'text' field.")
        return AsrResult(
            text=str(payload.get("text") or "").strip(),
            language=str(payload.get("language") or "").strip())

    async def atranscribe(self, pcm16k_mono: bytes) -> AsrResult:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.transcribe, pcm16k_mono)


def _decode_pcm16(pcm: bytes) -> list[float]:
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if sys.byteorder == "big":
        samples.byteswap()
    return [float(s) for s in samples]


def mono_to_call(pcm_mono: bytes, src_rate: int) -> bytes:
    """PCM16 mono at ``src_rate`` -> 48 kHz stereo call PCM.

    Small local duplicate of ``audio``'s resample logic (that module
    only knows the fixed Gemini rates and is not modified here). Output
    is padded with silence to a whole number of call frames.
    """
    if src_rate <= 0:
        raise LocalVoiceError(f"TTS service reported a bad sample rate ({src_rate}).")
    mono = _decode_pcm16(pcm_mono)
    if not mono:
        return b""
    dst_n = round(len(mono) / src_rate * CALL_RATE)
    if dst_n <= 0:
        return b""
    step = (len(mono) - 1) / max(dst_n - 1, 1)
    stereo = array.array("h")
    for i in range(dst_n):
        pos = i * step
        lo = int(pos)
        hi = min(lo + 1, len(mono) - 1)
        frac = pos - lo
        sample = max(-32768, min(32767, round(mono[lo] * (1 - frac) + mono[hi] * frac)))
        stereo.append(sample)
        stereo.append(sample)
    if sys.byteorder == "big":
        stereo.byteswap()
    out = stereo.tobytes()
    remainder = len(out) % CALL_FRAME_BYTES
    if remainder:
        out += b"\x00" * (CALL_FRAME_BYTES - remainder)
    return out


def chunk_frames(call_pcm: bytes) -> list[bytes]:
    """Split 48 kHz stereo PCM into CALL_FRAME_BYTES frames (zero-padded)."""
    frames = [call_pcm[i:i + CALL_FRAME_BYTES]
              for i in range(0, len(call_pcm), CALL_FRAME_BYTES)]
    if frames and len(frames[-1]) < CALL_FRAME_BYTES:
        frames[-1] = frames[-1] + b"\x00" * (CALL_FRAME_BYTES - len(frames[-1]))
    return frames


class TtsClient:
    """Client for the Piper TTS service (see module doc)."""

    def __init__(self, url: str, *, timeout_s: float = 15.0) -> None:
        self.url = str(url or "").strip()
        self.timeout_s = max(0.1, float(timeout_s))

    def synthesize(self, text: str, language: str = "") -> bytes:
        """Blocking synthesis -> 48 kHz stereo call PCM (whole frames)."""
        text = str(text or "").strip()
        if not text:
            return b""
        payload: dict[str, str] = {"text": text}
        if language:
            payload["language"] = language
        body, headers = _post(
            self.url, json.dumps(payload).encode("utf-8"),
            {"Content-Type": "application/json"}, self.timeout_s, "TTS")
        if not body:
            raise LocalVoiceError("Local voice TTS service returned no audio.")
        raw_rate = headers.get("X-Sample-Rate") if headers is not None else None
        rate = _as_int(raw_rate, DEFAULT_TTS_RATE)
        if not 8_000 <= rate <= 48_000:
            raise LocalVoiceError(
                f"Local voice TTS service reported a bad sample rate ({rate}).")
        return mono_to_call(body, rate)

    def synthesize_frames(self, text: str, language: str = "") -> list[bytes]:
        return chunk_frames(self.synthesize(text, language))

    async def asynthesize(self, text: str, language: str = "") -> bytes:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.synthesize, text, language)


# --------------------------------------------------------------------------
# Route decision: fast auxiliary turn vs full task turn
# --------------------------------------------------------------------------

# Action verbs / task nouns, English + roman Hindi + Devanagari. A turn
# containing one is work for the full agent (tools, memory, approvals),
# however short. Everything else short is conversation for the fast
# auxiliary model; long turns go to the task route on length alone.
_TASK_KEYWORDS = frozenset({
    # English actions
    "send", "search", "find", "check", "open", "create", "make", "write",
    "delete", "remove", "update", "fix", "run", "install", "download",
    "upload", "play", "pause", "stop", "skip", "remind", "schedule",
    "book", "buy", "order", "call", "message", "email", "translate",
    "summarize", "summarise", "explain", "calculate",
    "file", "code", "repo", "github", "telegram", "website", "link",
    # roman Hindi
    "karo", "kar", "bhejo", "bhej", "dhundo", "dhoondho", "dekho", "dekh",
    "batao", "bata", "chalao", "chala", "band", "kholo", "likho",
    "padho", "samjhao", "banao", "hatao", "badlo", "jodo", "gana",
    "gaana", "lagao", "sunao", "yaad", "rakho",
    # Devanagari
    "करो", "भेजो", "ढूंढो", "देखो", "बताओ", "चलाओ", "बंद", "खोलो",
    "लिखो", "पढ़ो", "समझाओ", "बनाओ", "हटाओ", "बदलो", "गाना",
    "लगाओ", "सुनाओ", "याद", "रखो", "खोजो", "जाँचो", "जांचो",
})
_TASK_MAX_AUX_WORDS = 18
_TASK_MAX_AUX_CHARS = 120
_WORD_RE = re.compile(r"[\u0900-\u097f]+|[^\W_]+", re.UNICODE)


def classify_turn(text: str) -> str:
    """``"auxiliary"`` (fast conversational reply) or ``"task"`` (full turn).

    Dynamic/hybrid: decided per utterance. Empty and short small-talk
    turns stay auxiliary; any action keyword, or a turn long enough to
    carry real content, routes to the task path. This is a heuristic,
    not understanding -- a short action phrased without a known keyword
    will be answered conversationally, and the auxiliary reply can
    still escalate by asking / handing off at the manager layer.
    """
    cleaned = str(text or "").strip()
    if not cleaned:
        return "auxiliary"
    words = _WORD_RE.findall(cleaned.lower())
    if len(words) > _TASK_MAX_AUX_WORDS or len(cleaned) > _TASK_MAX_AUX_CHARS:
        return "task"
    if any(word in _TASK_KEYWORDS for word in words):
        return "task"
    return "auxiliary"


# --------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------

OnUtterance = Callable[[str, int | None], Any]


class LocalVoicePipeline:
    """VAD in, ASR text out via callback; TTS frames out via ``pull``.

    ``feed_frame`` is synchronous (the bridge callback is): it returns a
    finished utterance's 16 kHz mono PCM, or ``None``. When an event
    loop is running and ``on_utterance`` is set, transcription +
    callback are scheduled automatically; with no running loop the
    caller drives ``handle_utterance`` itself. ``on_utterance`` may be
    sync or async.

    Echo guard: while playback is queued (plus a short tail after it
    drains) inbound frames are ignored, so the assistant does not
    transcribe itself -- unless ``barge_in`` is on, in which case
    detected speech clears the playback queue and is heard.
    """

    _ECHO_TAIL_FRAMES = 20  # 200 ms after playback drains

    def __init__(
        self,
        config: LocalVoiceConfig,
        *,
        on_utterance: OnUtterance | None = None,
        owner_ids: Iterable[int] | None = None,
        asr_client: AsrClient | None = None,
        tts_client: TtsClient | None = None,
        on_error: Callable[[LocalVoiceError], None] | None = None,
    ) -> None:
        self.config = config
        self._on_utterance = on_utterance
        self._on_error = on_error
        self._owner_ids = frozenset(owner_ids) if owner_ids is not None else config.owner_ids
        self._asr = asr_client or AsrClient(
            config.asr_url, timeout_s=config.service_timeout_s)
        self._tts = tts_client or TtsClient(
            config.tts_url, timeout_s=config.service_timeout_s)
        self.vad = SilenceVad(
            silence_ms=config.silence_ms,
            rms_threshold=config.rms_threshold,
            min_speech_ms=config.min_speech_ms)
        self._playback = bytearray()
        self._playback_lock = threading.Lock()
        self._echo_tail = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        self.last_language = ""

    # -- inbound ------------------------------------------------------
    @property
    def playback_active(self) -> bool:
        with self._playback_lock:
            return bool(self._playback)

    def _owner_allowed(self, speaker_id: int | None) -> bool:
        # Gate only when owner_only is on AND owners are known; with no
        # known owner ids there is nobody to gate against, and silently
        # deafening the call would be worse than hearing everyone.
        if not self.config.owner_only or not self._owner_ids:
            return True
        return speaker_id in self._owner_ids

    def feed_frame(self, frame: bytes, speaker_id: int | None = None,
                   *, muted: bool = False) -> bytes | None:
        """Feed one inbound call frame; return finished utterance PCM or None."""
        if muted:
            self.vad.close()  # mic-mute hard close: partial discarded
            return None
        if not self.config.enabled or not frame:
            return None
        if not self._owner_allowed(speaker_id):
            return None
        if self.playback_active or self._echo_tail > 0:
            if not self.config.barge_in:
                if self._echo_tail > 0 and not self.playback_active:
                    self._echo_tail -= 1
                return None
            # Barge-in: speech over playback stops the reply.
            _, rms = pcm_level(frame)
            if rms >= self.config.rms_threshold and self.playback_active:
                self.clear_playback()
                self._echo_tail = 0
        utterance = self.vad.feed(frame)
        if utterance is not None and self._on_utterance is not None:
            self._schedule_utterance(utterance, speaker_id)
        return utterance

    def _schedule_utterance(self, pcm: bytes, speaker_id: int | None) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop: caller drives handle_utterance itself
        task = loop.create_task(self.handle_utterance(pcm, speaker_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def handle_utterance(self, pcm16k_mono: bytes,
                               speaker_id: int | None = None) -> str:
        """Transcribe one utterance and fire ``on_utterance``; return text."""
        try:
            result = await self._asr.atranscribe(pcm16k_mono)
        except LocalVoiceError as exc:
            log.warning("local voice ASR failed: %s", exc)
            if self._on_error is not None:
                self._on_error(exc)
            raise
        self.last_language = result.language or self.last_language
        if result.text and self._on_utterance is not None:
            outcome = self._on_utterance(result.text, speaker_id)
            if inspect.isawaitable(outcome):
                await outcome
        return result.text

    # -- outbound -----------------------------------------------------
    def enqueue_frames(self, frames: Iterable[bytes]) -> int:
        """Queue ready-made call frames; returns bytes queued."""
        queued = 0
        with self._playback_lock:
            for frame in frames:
                if frame:
                    self._playback.extend(frame)
                    queued += len(frame)
        return queued

    def enqueue_pcm(self, call_pcm: bytes) -> int:
        return self.enqueue_frames(chunk_frames(call_pcm))

    async def speak(self, text: str, language: str = "") -> int:
        """Synthesize ``text`` via TTS and enqueue it; returns bytes queued."""
        if not self.config.enabled:
            raise LocalVoiceError(
                "Local voice pipeline is disabled (beta flag is off).")
        pcm = await self._tts.asynthesize(
            text, language or self.last_language)
        return self.enqueue_pcm(pcm)

    async def speak_holding_line(self, language: str = "") -> int:
        """Speak the configured holding line (task-route acknowledgement)."""
        return await self.speak(self.config.holding_line, language)

    def pull(self, nbytes: int = CALL_FRAME_BYTES) -> bytes:
        """Pump side: exactly ``nbytes``, silence-padded when queue is short."""
        if nbytes <= 0:
            return b""
        with self._playback_lock:
            chunk = bytes(self._playback[:nbytes])
            del self._playback[:nbytes]
            drained = not self._playback
        if chunk and drained:
            self._echo_tail = self._ECHO_TAIL_FRAMES
        if len(chunk) < nbytes:
            chunk += b"\x00" * (nbytes - len(chunk))
        return chunk

    def clear_playback(self) -> None:
        with self._playback_lock:
            self._playback.clear()

    # -- lifecycle ----------------------------------------------------
    def mute(self) -> None:
        """Mic mute: hard-close the VAD, discarding any partial utterance."""
        self.vad.close()

    def close(self) -> None:
        """Call end: discard partial utterance and queued playback."""
        self.vad.close()
        self.clear_playback()
        self._echo_tail = 0
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()


__all__ = [
    "ASR_RATE", "AsrClient", "AsrResult", "LocalVoiceConfig",
    "LocalVoiceError", "LocalVoicePipeline", "SilenceVad", "TtsClient",
    "chunk_frames", "classify_turn", "mono_to_call",
]
