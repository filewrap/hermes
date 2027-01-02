"""VC video frames -> Gemini Live vision intake.

Receive side (verified against the pinned packages, py-tgcalls 2.3.3 /
ntgcalls 2.2.5): ``RecordStream(camera=True, screen=True)`` makes
ntgcalls deliver participant camera/screen frames as ``StreamFrames``
(INCOMING, device CAMERA/SCREEN). Each frame's bytes are raw I420
(planar Y, then U, then V; ntgcalls ``video_receiver.cpp`` scales the
WebRTC I420 buffer and packs the three planes), with width/height/
rotation in ``frame.info``.

Send side (Gemini Live docs): video is a sequence of discrete JPEG
frames in ``realtimeInput.video`` (mimeType ``image/jpeg``) at most
1 fps; 768x768 is the recommended resolution. So this module samples
to 1 fps, converts I420 to JPEG capped at 768 px on the long side,
and hands it to the existing ``send_image`` intake.

Fail-open by construction: any conversion or send failure is logged
and swallowed here, so video can never take the audio session down.
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

# Gemini Live accepts video frames at 1 FPS (official Live API specs);
# sampling faster only wastes tokens, so the cap lives here.
MAX_VIDEO_FPS = 1.0
# Recommended Live API frame resolution is 768x768; cap the long side
# there and keep the participant's aspect ratio (never stretch).
MAX_FRAME_DIM = 768
_JPEG_QUALITY = 80

SendImage = Callable[[bytes], Awaitable[bool]]


@dataclass(frozen=True)
class VcVideoFrame:
    """One raw I420 participant frame from the VC bridge."""

    data: bytes
    width: int
    height: int
    rotation: int = 0
    device: str = ""
    ssrc: int = 0


def _expand_luma(value: int) -> int:
    # WebRTC I420 is limited-range BT.601 (Y 16..235); JPEG is
    # full-range, so expand or every frame looks washed out.
    return max(0, min(255, round((value - 16) * 255 / 219)))


def _expand_chroma(value: int) -> int:
    # Limited-range chroma is 16..240 centred on 128.
    return max(0, min(255, round((value - 128) * 255 / 224) + 128))


_LUMA_LUT = [_expand_luma(i) for i in range(256)]
_CHROMA_LUT = [_expand_chroma(i) for i in range(256)]

# WebRTC rotation is the clockwise turn needed to display upright;
# Pillow transposes are counter-clockwise.
_ROTATIONS = {90: "ROTATE_270", 180: "ROTATE_180", 270: "ROTATE_90"}


def i420_to_jpeg(frame: VcVideoFrame,
                 max_dim: int = MAX_FRAME_DIM) -> bytes:
    """Convert one raw I420 frame to JPEG bytes (<= max_dim per side).

    Raises ValueError on a malformed frame (bad dimensions or a byte
    count that is not width*height*3/2); callers fail open.
    """
    width, height = int(frame.width), int(frame.height)
    if width <= 0 or height <= 0 or width % 2 or height % 2:
        raise ValueError(f"bad I420 dimensions {width}x{height}")
    y_size = width * height
    uv_size = y_size // 4
    if len(frame.data) != y_size + 2 * uv_size:
        raise ValueError(
            f"I420 frame is {len(frame.data)} bytes, "
            f"expected {y_size + 2 * uv_size} for {width}x{height}")
    from PIL import Image
    y_plane = Image.frombytes("L", (width, height), frame.data[:y_size])
    u_plane = Image.frombytes(
        "L", (width // 2, height // 2),
        frame.data[y_size:y_size + uv_size]).resize(
            (width, height), Image.BILINEAR)
    v_plane = Image.frombytes(
        "L", (width // 2, height // 2),
        frame.data[y_size + uv_size:]).resize(
            (width, height), Image.BILINEAR)
    image = Image.merge("YCbCr", (
        y_plane.point(_LUMA_LUT),
        u_plane.point(_CHROMA_LUT),
        v_plane.point(_CHROMA_LUT),
    ))
    rotation = _ROTATIONS.get(int(frame.rotation or 0) % 360)
    if rotation:
        image = image.transpose(getattr(Image, rotation))
    if max(image.size) > max_dim:
        image.thumbnail((max_dim, max_dim), Image.BILINEAR)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=_JPEG_QUALITY)
    return buffer.getvalue()


class VcVideoPipeline:
    """Sample VC frames to Gemini's 1 fps cap and send them as JPEG.

    ``accept`` is the synchronous gate the bridge callback runs (cheap:
    enabled + sampling only, excess frames dropped before any work);
    ``deliver`` does conversion off the event loop and the send.
    Every failure is logged and swallowed: audio continues regardless.
    """

    def __init__(self, send_image: SendImage, *, enabled: bool = True,
                 max_fps: float = MAX_VIDEO_FPS,
                 clock: Callable[[], float] = time.monotonic,
                 convert: Callable[[VcVideoFrame], bytes] = i420_to_jpeg
                 ) -> None:
        self._send_image = send_image
        self.enabled = enabled
        self._min_interval = 1.0 / max_fps if max_fps > 0 else 1.0
        self._clock = clock
        self._convert = convert
        self._last_accepted: float | None = None
        self.sent = 0
        self.dropped = 0
        self.failed = 0

    def accept(self, frame: VcVideoFrame) -> bool:
        """True when this frame may go to Gemini (gate + 1 fps sample)."""
        if not self.enabled or not frame.data:
            self.dropped += 1
            return False
        now = self._clock()
        if (self._last_accepted is not None
                and now - self._last_accepted < self._min_interval):
            self.dropped += 1
            return False
        self._last_accepted = now
        return True

    async def deliver(self, frame: VcVideoFrame) -> bool:
        """Convert + send one accepted frame; never raises."""
        try:
            jpeg = await asyncio.to_thread(self._convert, frame)
            sent = await self._send_image(jpeg)
        except Exception as exc:  # health: allow BLE001 -- fail-open to audio
            self.failed += 1
            if self.failed == 1:
                log.warning("live voice VC video frame failed (%s); "
                            "continuing audio-only for this frame", exc)
            return False
        if sent:
            self.sent += 1
            if self.sent == 1:
                log.info("live voice first VC video frame sent to Gemini "
                         "(%dx%d %s, %d jpeg bytes)", frame.width,
                         frame.height, frame.device or "video", len(jpeg))
        return bool(sent)

    async def submit(self, frame: VcVideoFrame) -> bool:
        """accept + deliver in one call (tests and simple callers)."""
        if not self.accept(frame):
            return False
        return await self.deliver(frame)


def frame_from_bridge(frame: Any, device: Any) -> VcVideoFrame:
    """Adapt one py-tgcalls Frame (``.frame`` bytes + ``.info``)."""
    info = getattr(frame, "info", None)
    return VcVideoFrame(
        data=bytes(getattr(frame, "frame", b"") or b""),
        width=int(getattr(info, "width", 0) or 0),
        height=int(getattr(info, "height", 0) or 0),
        rotation=int(getattr(info, "rotation", 0) or 0),
        device=str(getattr(device, "name", device) or "").lower(),
        ssrc=int(getattr(frame, "ssrc", 0) or 0),
    )
