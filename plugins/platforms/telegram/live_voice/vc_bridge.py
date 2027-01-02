"""Group-call bridge over py-tgcalls/ntgcalls: raw PCM in both directions.

Ported from filewrap/Parlay (src/parlay/audio/rawcall.py). The assistant
user-account client joins the call; inbound participant audio frames go
to ``on_recorded``, inbound camera/screen video frames (when vision is
on) go to ``on_video_frame`` as raw I420, outbound audio is pulled from
``on_played`` by a paced 10 ms pump. py-tgcalls is imported lazily so a
normal Hermes install without the voice-live extra never touches it.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from .audio import CALL_FRAME_BYTES, FRAME_MS
from .video import VcVideoFrame, frame_from_bridge

log = logging.getLogger(__name__)

RecordedHandler = Callable[[bytes], None]
PlayedHandler = Callable[[int], bytes]
ParticipantHandler = Callable[[str, int], None]
SpeakerHandler = Callable[[int], None]
VideoFrameHandler = Callable[[VcVideoFrame], None]


class VcBridgeUnavailable(RuntimeError):
    """py-tgcalls/ntgcalls is not installed on this host."""


def _load_api() -> SimpleNamespace:
    try:
        from pytgcalls import PyTgCalls
        from pytgcalls.types import (
            AudioQuality, ChatUpdate, Device, Direction,
            ExternalMedia, MediaStream, RecordStream, StreamFrames,
        )
    except ImportError as exc:
        raise VcBridgeUnavailable(
            "py-tgcalls/ntgcalls is not installed. Install the voice-live "
            "extra (and libpulse on the host), then restart Hermes."
        ) from exc
    return SimpleNamespace(
        PyTgCalls=PyTgCalls, AudioQuality=AudioQuality, ChatUpdate=ChatUpdate,
        Device=Device, Direction=Direction, ExternalMedia=ExternalMedia,
        MediaStream=MediaStream, RecordStream=RecordStream,
        StreamFrames=StreamFrames,
    )


def _same_chat(a: Any, b: Any) -> bool:
    """Chat ids arrive as -100<id>, -<id> or <id> depending on the layer."""
    def norm(value: Any) -> str:
        text = str(abs(int(value))) if isinstance(value, int) else ""
        return text[3:] if text.startswith("100") and len(text) > 3 else text
    return bool(norm(a)) and norm(a) == norm(b)


# Participant video intake, verified against the pinned packages
# (py-tgcalls 2.3.3 / ntgcalls 2.2.5 wheel + sdist source, 2026-12-19):
# RecordStream(camera=True, screen=True) subscribes the playback side
# to participant camera/screen; frames arrive as StreamFrames INCOMING
# with device CAMERA/SCREEN, bytes raw I420, size/rotation in
# frame.info (ntgcalls video_receiver.cpp). Live proof is the owner's
# phone test; the API surface itself is not guessed.
VIDEO_AVAILABLE = True


def video_blocked_reason() -> str:
    return ("Voice-chat video intake is wired; it runs when the "
            "Vision setting is on for the call.")


def bridge_blocked_reason() -> str | None:
    """None when py-tgcalls/ntgcalls import cleanly; else the plain reason."""
    try:
        _load_api()
    except VcBridgeUnavailable as exc:
        return str(exc)
    return None


_apps: dict[int, Any] = {}
_started: set[int] = set()
_start_locks: dict[int, asyncio.Lock] = {}


async def _start_app_once(api: SimpleNamespace, client: Any) -> Any:
    key = id(client)
    lock = _start_locks.setdefault(key, asyncio.Lock())
    async with lock:
        app = _apps.get(key)
        if app is None:
            app = api.PyTgCalls(client)
            _apps[key] = app
        if key not in _started:
            await app.start()
            _started.add(key)
        return app


class VcBridge:
    """Join one group call and move 10 ms PCM frames in both directions."""

    def __init__(
        self,
        client: Any,
        on_recorded: RecordedHandler,
        on_played: PlayedHandler,
        on_disconnect: Callable[[], None] | None = None,
        on_participant: ParticipantHandler | None = None,
        on_speaker: SpeakerHandler | None = None,
        on_video_frame: VideoFrameHandler | None = None,
        video_enabled: bool = False,
    ) -> None:
        self._client = client
        self._on_recorded = on_recorded
        self._on_played = on_played
        self._on_disconnect = on_disconnect
        self._on_participant = on_participant
        self._on_speaker = on_speaker
        self._on_video_frame = on_video_frame
        # Vision snapshot for this call: subscribe camera/screen only
        # when the manager says the Vision setting is on.
        self._video_enabled = bool(video_enabled and on_video_frame)
        self._video_active = False
        self._video_frames = 0
        self._api: SimpleNamespace | None = None
        self._app: Any = None
        self._chat_id: int | None = None
        self._pump_task: asyncio.Task[None] | None = None
        self._ssrc_user: dict[int, int] = {}
        self._active_speaker: int | None = None
        self._muted = False
        self._saw_stream_frames = False
        self._recorded_frames = 0
        self._outgoing_dropped = 0
        self._frames_sent = 0
        self._send_failures = 0
        self._logged_chat_mismatch = False

    @property
    def video_available(self) -> bool:
        return VIDEO_AVAILABLE

    @property
    def video_active(self) -> bool:
        """True while camera/screen subscription is live on this call."""
        return self._video_active

    async def start_video(self, on_frame: VideoFrameHandler) -> None:
        """Subscribe participant camera/screen frames to ``on_frame``.

        Before start() this just arms the next join; on a live call it
        re-records with camera/screen added. Failure raises plainly so
        the caller can stay audio-only; the audio path is untouched.
        """
        self._on_video_frame = on_frame
        self._video_enabled = True
        if self._app is None or self._chat_id is None:
            return
        api = self._api
        assert api is not None
        try:
            await self._app.record(self._chat_id, api.RecordStream(
                audio=True, audio_parameters=api.AudioQuality.HIGH,
                camera=True, screen=True))
        except Exception as exc:  # health: allow BLE001 -- plain reason
            self._video_active = False
            raise VcBridgeUnavailable(
                f"Voice-chat video could not start ({exc}); "
                "audio continues without it.") from exc
        self._video_active = True
        log.info("live voice VC video subscription on (camera+screen)")

    @property
    def chat_id(self) -> int | None:
        return self._chat_id

    async def start(self, chat: Any) -> None:
        api = self._api = _load_api()
        app = await _start_app_once(api, self._client)
        self._chat_id = await app.resolve_chat_id(chat)
        self._app = app
        app.add_handler(self._handle_update)
        try:
            await app.play(self._chat_id, api.MediaStream(
                api.ExternalMedia.AUDIO, audio_parameters=api.AudioQuality.HIGH))
            await self._record(app)
        except BaseException:
            app.remove_handler(self._handle_update)
            self._app = None
            self._chat_id = None
            raise
        self._pump_task = asyncio.create_task(self._pump())
        versions = {}
        for name in ("pytgcalls", "ntgcalls"):
            try:
                module = __import__(name)
                versions[name] = getattr(module, "__version__", "?")
            except Exception:  # health: allow BLE001 -- version log only
                versions[name] = "?"
        log.info("live voice joined group call %s (pytgcalls=%s, "
                 "ntgcalls=%s)", self._chat_id, versions["pytgcalls"],
                 versions["ntgcalls"])

    async def _record(self, app: Any) -> None:
        """Subscribe inbound audio (+ camera/screen when vision is on).

        Fail-open: if the video subscription is refused, retry
        audio-only and keep the call; video never blocks joining.
        """
        api = self._api
        assert api is not None
        if self._video_enabled:
            try:
                await app.record(self._chat_id, api.RecordStream(
                    audio=True, audio_parameters=api.AudioQuality.HIGH,
                    camera=True, screen=True))
                self._video_active = True
                log.info("live voice VC video subscription on "
                         "(camera+screen)")
                return
            except Exception as exc:  # health: allow BLE001 -- fail-open
                self._video_active = False
                log.warning("live voice VC video subscription failed "
                            "(%s); continuing audio-only", exc)
        await app.record(self._chat_id, api.RecordStream(
            audio=True, audio_parameters=api.AudioQuality.HIGH))

    # --- self-mute (ported from Parlay rawcall) ---------------------------
    async def mute(self) -> None:
        await self._set_muted(True)

    async def unmute(self) -> None:
        """Unmute our outgoing stream. Degrades to a no-op on API mismatch."""
        await self._set_muted(False)

    async def _set_muted(self, muted: bool) -> None:
        if self._app is None or self._chat_id is None or muted == self._muted:
            return
        method = getattr(self._app, "mute" if muted else "unmute", None)
        if method is None:
            return
        try:
            await method(self._chat_id)
            self._muted = muted
            log.info("live voice self-%s", "mute" if muted else "unmute")
        except Exception as exc:  # health: allow BLE001 -- mute is best-effort
            log.warning("live voice self-%s failed: %s",
                        "mute" if muted else "unmute", exc)

    async def stop(self) -> None:
        if self._app is None:
            return
        app, self._app = self._app, None
        if self._pump_task is not None:
            self._pump_task.cancel()
            try:
                await self._pump_task
            except asyncio.CancelledError:
                pass
            self._pump_task = None
        app.remove_handler(self._handle_update)
        chat_id, self._chat_id = self._chat_id, None
        if chat_id is not None:
            try:
                await app.leave_call(chat_id)
            except Exception:  # health: allow BLE001 -- already out is fine
                log.warning("leave_call failed; probably already out", exc_info=True)
        self._video_active = False
        log.info("live voice left group call %s (inbound forwarded=%d, "
                 "outgoing dropped=%d, frames sent=%d, send failures=%d, "
                 "video frames=%d)",
                 chat_id, self._recorded_frames, self._outgoing_dropped,
                 self._frames_sent, self._send_failures, self._video_frames)

    async def _pump(self) -> None:
        api = self._api
        assert api is not None
        loop = asyncio.get_running_loop()
        next_at = loop.time()
        while True:
            data = self._on_played(CALL_FRAME_BYTES)
            if data and self._app is not None and self._chat_id is not None:
                try:
                    await self._app.send_frame(
                        self._chat_id, api.Device.MICROPHONE, data)
                    self._frames_sent += 1
                    if self._frames_sent == 1:
                        log.info("live voice first frame sent to call "
                                 "(%d bytes)", len(data))
                except Exception as exc:  # health: allow BLE001 -- keep pumping
                    self._send_failures += 1
                    if self._send_failures == 1:
                        log.warning("live voice send_frame failed: %s", exc)
            next_at += FRAME_MS / 1000
            delay = next_at - loop.time()
            if delay < 0:
                next_at, delay = loop.time(), 0.0
            await asyncio.sleep(delay)

    async def _handle_update(self, _client: Any, update: Any) -> None:
        api = self._api
        if api is None:
            return
        update_chat = getattr(update, "chat_id", None)
        if not _same_chat(update_chat, self._chat_id):
            if not self._logged_chat_mismatch:
                self._logged_chat_mismatch = True
                log.warning(
                    "live voice update for other chat dropped "
                    "(update chat_id=%s, call chat_id=%s, type=%s)",
                    update_chat, self._chat_id, type(update).__name__)
            return
        if isinstance(update, api.StreamFrames):
            self._handle_frames(update)
        elif isinstance(update, api.ChatUpdate):
            if update.status & api.ChatUpdate.Status.LEFT_CALL:
                log.warning("group call ended or dropped (status=%s)", update.status)
                if self._on_disconnect is not None:
                    self._on_disconnect()
        else:
            self._handle_participant(update)

    def _handle_frames(self, update: Any) -> None:
        api = self._api
        assert api is not None
        if not self._saw_stream_frames:
            self._saw_stream_frames = True
            log.info(
                "live voice first StreamFrames (direction=%s, device=%s, "
                "frames=%d)", getattr(update, "direction", "?"),
                getattr(update, "device", "?"),
                len(getattr(update, "frames", []) or []))
        # NTgCalls tags incoming participant audio as MICROPHONE; filter on
        # direction only. OUTGOING is our own playout looped back: drop it.
        if not (update.direction & api.Direction.INCOMING):
            self._outgoing_dropped += 1
            if self._outgoing_dropped == 1:
                log.info("live voice dropping outgoing StreamFrames "
                         "(own playout loopback)")
            return
        frames = update.frames or []
        device = getattr(update, "device", None)
        # Device is a flag type (like Direction above): test bits, not
        # equality, so a combined value can never route I420 into audio.
        if device is not None and device & (api.Device.CAMERA | api.Device.SCREEN):
            self._handle_video_frames(frames, device)
            return
        self._detect_speaker(frames)
        for frame in frames:
            self._on_recorded(frame.frame)
            self._recorded_frames += 1
            if self._recorded_frames == 1:
                log.info("live voice first inbound frame forwarded "
                         "(%d bytes)", len(frame.frame))
            elif self._recorded_frames % 500 == 0:
                log.info("live voice inbound frames forwarded: %d",
                         self._recorded_frames)

    def _handle_video_frames(self, frames: list, device: Any) -> None:
        # Camera/screen bytes are raw I420, never audio: route them to
        # the vision handler only, or drop them when vision is off.
        if self._on_video_frame is None or not self._video_enabled:
            return
        for frame in frames:
            self._video_frames += 1
            if self._video_frames == 1:
                info = getattr(frame, "info", None)
                log.info("live voice first VC video frame (device=%s, "
                         "%sx%s, %d bytes)",
                         getattr(device, "name", device),
                         getattr(info, "width", "?"),
                         getattr(info, "height", "?"),
                         len(getattr(frame, "frame", b"") or b""))
            try:
                self._on_video_frame(frame_from_bridge(frame, device))
            except Exception:  # health: allow BLE001 -- video never kills audio
                log.warning("live voice VC video handler failed; "
                            "audio continues", exc_info=True)
                return

    def _detect_speaker(self, frames: list) -> None:
        if self._on_speaker is None or not frames or not self._ssrc_user:
            return
        ssrc = getattr(frames[0], "ssrc", None)
        if not isinstance(ssrc, int):
            return
        user_id = self._ssrc_user.get(ssrc)
        if user_id is None or user_id == self._active_speaker:
            return
        self._active_speaker = user_id
        self._on_speaker(user_id)

    def _handle_participant(self, update: Any) -> None:
        participant = getattr(update, "participant", None)
        user_id = getattr(participant, "user_id", None)
        if not isinstance(user_id, int):
            return
        source = getattr(participant, "source", None)
        if isinstance(source, int):
            self._ssrc_user[source] = user_id
        action = getattr(update, "action", None)
        name = getattr(action, "name", str(action)) if action is not None else ""
        if "LEFT" in name.upper():
            if isinstance(source, int):
                self._ssrc_user.pop(source, None)
            if self._on_participant is not None:
                self._on_participant("left", user_id)
        elif "JOIN" in name.upper():
            if self._on_participant is not None:
                self._on_participant("joined", user_id)
