"""Live Voice VC video: I420 frames -> sampled JPEG -> Gemini vision.

No live VC, no network: synthetic I420 frames stand in for participant
camera/screen frames (py-tgcalls 2.3.3 / ntgcalls 2.2.5 deliver raw
I420 in StreamFrames). The real group-call proof is the owner's phone
test on the host.
"""
from __future__ import annotations

import asyncio
import base64
import io
from enum import Flag, auto
from types import SimpleNamespace

import pytest
from PIL import Image

from plugins.platforms.telegram.live_voice.gemini_live import (
    GeminiLiveClient, GeminiLiveConfig,
)
from plugins.platforms.telegram.live_voice.manager import LiveVoiceManager
from plugins.platforms.telegram.live_voice.vc_bridge import VcBridge
from plugins.platforms.telegram.live_voice.video import (
    VcVideoFrame, VcVideoPipeline, frame_from_bridge, i420_to_jpeg,
)


def _i420(width=64, height=48, y=76, u=85, v=255):
    """Solid-colour I420 (defaults are limited-range BT.601 red)."""
    return (bytes([y]) * (width * height)
            + bytes([u]) * (width * height // 4)
            + bytes([v]) * (width * height // 4))


def _frame(width=64, height=48, **kw):
    return VcVideoFrame(data=_i420(width, height), width=width,
                        height=height, **kw)


def test_i420_to_jpeg_format_and_colour():
    jpeg = i420_to_jpeg(_frame())
    assert jpeg[:2] == b"\xff\xd8"  # JPEG SOI
    image = Image.open(io.BytesIO(jpeg))
    assert image.format == "JPEG"
    assert image.size == (64, 48)
    red, green, blue = image.convert("RGB").getpixel((32, 24))
    assert red > 180 and green < 90 and blue < 90


def test_i420_to_jpeg_caps_long_side_and_rotates():
    wide = i420_to_jpeg(_frame(1600, 900))
    assert Image.open(io.BytesIO(wide)).size == (768, 432)
    rotated = i420_to_jpeg(_frame(64, 48, rotation=90))
    assert Image.open(io.BytesIO(rotated)).size == (48, 64)


def test_i420_to_jpeg_rejects_malformed_frames():
    with pytest.raises(ValueError):
        i420_to_jpeg(VcVideoFrame(data=b"\x00" * 10, width=64, height=48))
    with pytest.raises(ValueError):
        i420_to_jpeg(VcVideoFrame(data=b"", width=63, height=48))
    with pytest.raises(ValueError):
        i420_to_jpeg(VcVideoFrame(data=b"", width=0, height=0))


def test_pipeline_samples_to_one_fps():
    async def run():
        sent = []
        now = [100.0]

        async def send_image(jpeg):
            sent.append(jpeg)
            return True

        pipeline = VcVideoPipeline(send_image, clock=lambda: now[0])
        # A 30 fps burst inside one second sends exactly one frame.
        for _ in range(30):
            await pipeline.submit(_frame())
        assert len(sent) == 1 and pipeline.dropped == 29
        now[0] += 0.5
        assert await pipeline.submit(_frame()) is False
        now[0] += 0.5  # one full second after the accepted frame
        assert await pipeline.submit(_frame()) is True
        assert len(sent) == 2 and pipeline.sent == 2

    asyncio.run(run())


def test_pipeline_vision_off_sends_nothing():
    async def run():
        sent = []

        async def send_image(jpeg):
            sent.append(jpeg)
            return True

        pipeline = VcVideoPipeline(send_image, enabled=False)
        assert await pipeline.submit(_frame()) is False
        assert sent == [] and pipeline.sent == 0

    asyncio.run(run())


def test_pipeline_failure_is_fail_open():
    async def run():
        calls = []

        async def broken_send(jpeg):
            calls.append(jpeg)
            raise RuntimeError("socket gone")

        now = [0.0]
        pipeline = VcVideoPipeline(broken_send, clock=lambda: now[0])
        assert await pipeline.submit(_frame()) is False  # never raises
        assert pipeline.failed == 1
        # Malformed frame also fails open, and the next good frame
        # still goes out once the sample window passes.
        now[0] += 1.0
        bad = VcVideoFrame(data=b"\x00" * 3, width=64, height=48)
        assert await pipeline.submit(bad) is False
        assert pipeline.failed == 2

    asyncio.run(run())


def test_synthetic_frame_end_to_end_to_gemini_payload():
    async def run():
        client = GeminiLiveClient(GeminiLiveConfig(api_key="x"), None)
        payloads = []

        async def fake_send(payload):
            payloads.append(payload)

        client._send = fake_send
        pipeline = VcVideoPipeline(client.send_image)
        assert await pipeline.submit(_frame(device="camera")) is True
        video = payloads[0]["realtimeInput"]["video"]
        assert video["mimeType"] == "image/jpeg"
        jpeg = base64.b64decode(video["data"])
        assert Image.open(io.BytesIO(jpeg)).size == (64, 48)

    asyncio.run(run())


class _Device(Flag):
    MICROPHONE = auto()
    SPEAKER = auto()
    CAMERA = auto()
    SCREEN = auto()


class _Direction(Flag):
    OUTGOING = auto()
    INCOMING = auto()


def _bridge(on_video_frame=None, video_enabled=True):
    recorded = []
    bridge = VcBridge(
        client=object(),
        on_recorded=recorded.append,
        on_played=lambda n: b"\x00" * n,
        on_video_frame=on_video_frame,
        video_enabled=video_enabled,
    )
    bridge._api = SimpleNamespace(
        Device=_Device, Direction=_Direction,
        AudioQuality=SimpleNamespace(HIGH="high"),
        RecordStream=lambda **kw: kw,
    )
    bridge._chat_id = -1001
    return bridge, recorded


def _update(device, frames):
    return SimpleNamespace(chat_id=-1001, direction=_Direction.INCOMING,
                           device=device, frames=frames)


def _raw_frame(width=64, height=48):
    return SimpleNamespace(
        ssrc=7, frame=_i420(width, height),
        info=SimpleNamespace(width=width, height=height, rotation=0,
                             capture_time=0))


def test_bridge_routes_camera_frames_to_video_not_audio():
    seen = []
    bridge, recorded = _bridge(on_video_frame=seen.append)
    bridge._handle_frames(_update(_Device.CAMERA, [_raw_frame()]))
    bridge._handle_frames(_update(_Device.SCREEN, [_raw_frame(32, 32)]))
    assert [f.device for f in seen] == ["camera", "screen"]
    assert seen[0].width == 64 and seen[0].ssrc == 7
    assert recorded == []  # I420 bytes never enter the audio path
    # Audio still routes to on_recorded.
    audio = SimpleNamespace(ssrc=7, frame=b"\x01\x02" * 100, info=None)
    bridge._handle_frames(_update(_Device.MICROPHONE, [audio]))
    assert recorded == [b"\x01\x02" * 100]


def test_bridge_combined_device_flag_never_enters_audio():
    seen = []
    bridge, recorded = _bridge(on_video_frame=seen.append)
    bridge._handle_frames(
        _update(_Device.CAMERA | _Device.SCREEN, [_raw_frame()]))
    assert len(seen) == 1 and recorded == []


def test_bridge_video_off_drops_video_frames():
    seen = []
    bridge, recorded = _bridge(on_video_frame=seen.append,
                               video_enabled=False)
    bridge._handle_frames(_update(_Device.CAMERA, [_raw_frame()]))
    assert seen == [] and recorded == []


def test_bridge_record_fail_open_to_audio_only():
    async def run():
        bridge, _recorded = _bridge(on_video_frame=lambda f: None)
        attempts = []

        class App:
            async def record(self, chat_id, stream):
                attempts.append(stream)
                if stream.get("camera"):
                    raise RuntimeError("no video source")

        await bridge._record(App())
        assert bridge.video_active is False
        assert attempts[0]["camera"] is True
        assert attempts[0]["screen"] is True
        assert "camera" not in attempts[1] or not attempts[1]["camera"]
        assert attempts[1]["audio"] is True

    asyncio.run(run())


def test_frame_from_bridge_adapts_info():
    frame = frame_from_bridge(_raw_frame(128, 96), _Device.CAMERA)
    assert (frame.width, frame.height, frame.device) == (128, 96, "camera")
    assert len(frame.data) == 128 * 96 * 3 // 2


class _FakeBridge:
    def __init__(self, client, **handlers):
        self.handlers = handlers

    async def start(self, chat):
        pass

    async def stop(self):
        pass


class _FakeGemini:
    def __init__(self, config, on_tool_call):
        self.config = config
        self.sent_audio = []
        self.sent_images = []

    async def open(self):
        pass

    async def close(self):
        pass

    async def send_audio(self, pcm):
        self.sent_audio.append(pcm)

    async def send_image(self, jpeg):
        self.sent_images.append(jpeg)
        return True

    async def send_context(self, text):
        pass

    async def send_turn(self, text):
        pass

    async def events(self):
        await asyncio.Event().wait()
        yield  # pragma: no cover


class _FakeAssistant:
    async def disconnect(self):
        pass

    async def get_me(self):
        return SimpleNamespace(id=42, username="assistantacct",
                               first_name="Assistant")


def _manager(tmp_path, monkeypatch, cfg):
    import plugins.platforms.telegram.live_voice.manager as manager_mod
    monkeypatch.setattr(manager_mod, "_config", lambda: cfg)
    (tmp_path / "voice").mkdir(exist_ok=True)
    (tmp_path / "voice" / "assistant.session").write_bytes(b"x")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    async def client_factory(path):
        return _FakeAssistant()

    return LiveVoiceManager(home=tmp_path, bridge_factory=_FakeBridge,
                            gemini_factory=_FakeGemini,
                            client_factory=client_factory)


async def _drain(manager):
    while manager._background:
        await asyncio.gather(*list(manager._background),
                             return_exceptions=True)


def test_manager_vision_on_forwards_vc_frames(tmp_path, monkeypatch):
    async def run():
        manager = _manager(tmp_path, monkeypatch, {"vision": True})

        async def ask_hermes(request, speaker):
            return ""

        await manager.join(chat_id=-1001, ask_hermes=ask_hermes)
        assert manager._vision is True
        manager._on_video_frame(_frame(device="camera"))
        # Second frame inside the same second is sampled away.
        manager._on_video_frame(_frame(device="camera"))
        await _drain(manager)
        assert len(manager._gemini.sent_images) == 1
        assert manager._gemini.sent_images[0][:2] == b"\xff\xd8"
        assert manager.status()["video_frames_sent"] == 1
        assert manager.status()["vision"] is True
        await manager.leave()

    asyncio.run(run())


def test_manager_vision_off_by_default_sends_no_video(tmp_path, monkeypatch):
    async def run():
        manager = _manager(tmp_path, monkeypatch, {})

        async def ask_hermes(request, speaker):
            return ""

        await manager.join(chat_id=-1001, ask_hermes=ask_hermes)
        assert manager._vision is False  # designed default: off
        manager._on_video_frame(_frame(device="camera"))
        await _drain(manager)
        assert manager._gemini.sent_images == []
        await manager.leave()

    asyncio.run(run())


def test_manager_video_error_audio_continues(tmp_path, monkeypatch):
    async def run():
        manager = _manager(tmp_path, monkeypatch, {"vision": True})

        async def ask_hermes(request, speaker):
            return ""

        await manager.join(chat_id=-1001, ask_hermes=ask_hermes)

        async def broken_image(jpeg):
            raise RuntimeError("gemini socket gone")

        manager._gemini.send_image = broken_image
        manager._on_video_frame(_frame(device="screen"))
        await _drain(manager)
        assert manager._video_pipeline.failed == 1
        assert manager.state == "live"  # session untouched
        # Audio path still delivers to Gemini after the video failure.
        manager._on_recorded(b"\x00\x10" * 1920)
        for _ in range(50):
            if manager._gemini.sent_audio:
                break
            await asyncio.sleep(0)
        assert manager._gemini.sent_audio
        await manager.leave()

    asyncio.run(run())
