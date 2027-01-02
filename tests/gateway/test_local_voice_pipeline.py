"""Standalone tests for local_pipeline.py.

Runnable from /tmp/voice-pieces with ``python3 -m pytest``: a fake
``live_voice`` package is built in sys.modules with a stub ``audio``
module copying the real converters' logic (48 kHz stereo 10 ms frames,
call_to_gemini -> 16 kHz mono, pcm_level), then local_pipeline.py is
loaded by file path as ``live_voice.local_pipeline`` so its relative
``from .audio import ...`` resolves exactly as it will in the repo.
"""
from __future__ import annotations

import array
import asyncio
import importlib.util
import io
import json
import sys
import types
import urllib.error
from pathlib import Path

import pytest

# --- stub audio module: same logic as live_voice/audio.py -----------------
audio = types.ModuleType("live_voice.audio")
audio.CALL_RATE = 48_000
audio.CALL_CHANNELS = 2
audio.FRAME_MS = 10
audio.SAMPLE_WIDTH = 2
audio.CALL_FRAME_BYTES = (48_000 * 10 // 1000) * 2 * 2
audio.GEMINI_INPUT_RATE = 16_000
audio.GEMINI_OUTPUT_RATE = 24_000


def _decode(pcm):
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def _encode(samples):
    out = array.array("h", [max(-32768, min(32767, s)) for s in samples])
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


def _resample(mono, src_rate, dst_rate):
    if not mono:
        return []
    dst_n = round(len(mono) / src_rate * dst_rate)
    if dst_n <= 0:
        return []
    step = (len(mono) - 1) / max(dst_n - 1, 1)
    out = []
    for i in range(dst_n):
        pos = i * step
        lo = int(pos)
        hi = min(lo + 1, len(mono) - 1)
        frac = pos - lo
        out.append(round(mono[lo] * (1 - frac) + mono[hi] * frac))
    return out


def _pcm_level(pcm):
    samples = _decode(pcm)
    if not samples:
        return 0, 0
    peak = max(abs(s) for s in samples)
    rms = int((sum(s * s for s in samples) / len(samples)) ** 0.5)
    return peak, rms


def _call_to_gemini(pcm):
    samples = _decode(pcm)
    mono = [(samples[i] + samples[i + 1]) / 2
            for i in range(0, len(samples) - 1, 2)]
    return _encode(_resample(mono, 48_000, 16_000))


audio.pcm_level = _pcm_level
audio.call_to_gemini = _call_to_gemini

package = types.ModuleType("live_voice")
package.__path__ = []
sys.modules.setdefault("live_voice", package)
sys.modules["live_voice.audio"] = audio
package.audio = audio

_spec = importlib.util.spec_from_file_location(
    "live_voice.local_pipeline",
    Path(__file__).with_name("local_pipeline.py"))
lp = importlib.util.module_from_spec(_spec)
sys.modules["live_voice.local_pipeline"] = lp
_spec.loader.exec_module(lp)

CALL_FRAME_BYTES = audio.CALL_FRAME_BYTES
SILENCE = b"\x00" * CALL_FRAME_BYTES


def loud_frame(amplitude=8000):
    return _encode([amplitude] * (CALL_FRAME_BYTES // 2))


def feed(vad_or_pipe, frame, count, **kwargs):
    result = None
    for _ in range(count):
        result = vad_or_pipe.feed(frame, **kwargs) if hasattr(
            vad_or_pipe, "feed") else vad_or_pipe.feed_frame(frame, **kwargs)
        if result is not None:
            return result
    return result


# --- config ---------------------------------------------------------------
def test_config_defaults_and_silence_clamp():
    cfg = lp.LocalVoiceConfig.from_cfg({})
    assert cfg.enabled is False
    assert cfg.silence_ms == 600
    assert lp.LocalVoiceConfig.from_cfg({"silence_ms": 100}).silence_ms == 500
    assert lp.LocalVoiceConfig.from_cfg({"silence_ms": 5000}).silence_ms == 700
    assert lp.LocalVoiceConfig.from_cfg({"silence_ms": "bad"}).silence_ms == 600


def test_config_nested_env_override_and_owner_ids(monkeypatch):
    monkeypatch.setenv("HERMES_VOICE_ASR_URL", "http://127.0.0.1:9001/asr")
    cfg = lp.LocalVoiceConfig.from_cfg({
        "asr_url": "http://cfg/asr", "tts_url": "http://cfg/tts",
        "local": {"enabled": True, "owner_only": True,
                  "owner_ids": ["42", 7, "junk"],
                  "holding_line": "Ek minute."}})
    assert cfg.enabled is True
    assert cfg.asr_url == "http://127.0.0.1:9001/asr"  # env wins
    assert cfg.tts_url == "http://cfg/tts"
    assert cfg.owner_ids == frozenset({42, 7})
    assert cfg.holding_line == "Ek minute."
    assert cfg.missing_services() == []
    monkeypatch.delenv("HERMES_VOICE_ASR_URL")
    assert lp.LocalVoiceConfig.from_cfg({}).missing_services() == ["ASR", "TTS"]


# --- VAD ------------------------------------------------------------------
def test_vad_utterance_after_silence():
    events = []
    vad = lp.SilenceVad(silence_ms=600, rms_threshold=500,
                        min_speech_ms=200, on_event=events.append)
    assert feed(vad, SILENCE, 5) is None
    assert feed(vad, loud_frame(), 30) is None  # 300 ms speech
    assert vad.in_speech
    utterance = feed(vad, SILENCE, 60)          # 600 ms silence ends it
    assert utterance is not None
    assert not vad.in_speech
    assert events == ["speech_start", "speech_end"]
    # 16 kHz mono PCM16: ~ (100 ms preroll capped at 5 fed + 300 ms) audio
    assert 0 < len(utterance) <= (400 * 16 * 2)
    assert len(utterance) % 2 == 0


def test_vad_discards_short_burst_and_close_discards_partial():
    vad = lp.SilenceVad(silence_ms=500, rms_threshold=500, min_speech_ms=200)
    feed(vad, loud_frame(), 5)                  # 50 ms: below min speech
    assert feed(vad, SILENCE, 60) is None

    vad = lp.SilenceVad(silence_ms=500, rms_threshold=500, min_speech_ms=200)
    feed(vad, loud_frame(), 30)
    vad.close()                                 # mic-mute hard close
    assert not vad.in_speech
    assert feed(vad, SILENCE, 60) is None       # nothing emitted


def test_vad_quiet_frame_is_silence():
    vad = lp.SilenceVad(rms_threshold=500)
    assert feed(vad, loud_frame(amplitude=100), 50) is None
    assert not vad.in_speech


# --- classify_turn ----------------------------------------------------------
@pytest.mark.parametrize("text,expected", [
    ("", "auxiliary"),
    ("hello, how are you", "auxiliary"),
    ("haan theek hai", "auxiliary"),
    ("हाँ ठीक है", "auxiliary"),
    ("send the file to the group", "task"),
    ("ek gana lagao", "task"),
    ("गाना लगाओ", "task"),
    ("फाइल भेजो", "task"),
    (" ".join(["word"] * 25), "task"),          # length alone
])
def test_classify_turn(text, expected):
    assert lp.classify_turn(text) == expected


# --- ASR / TTS clients ------------------------------------------------------
class FakeResponse(io.BytesIO):
    def __init__(self, body, headers=None):
        super().__init__(body)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def test_asr_client_posts_pcm_and_parses_json(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["body"] = request.data
        seen["content_type"] = request.headers.get("Content-type")
        return FakeResponse(json.dumps(
            {"text": "namaste", "language": "hi"}).encode())

    monkeypatch.setattr(lp.urllib.request, "urlopen", fake_urlopen)
    result = lp.AsrClient("http://127.0.0.1:9001/asr").transcribe(b"\x01\x00" * 160)
    assert result.text == "namaste" and result.language == "hi"
    assert seen["body"] == b"\x01\x00" * 160
    assert "rate=16000" in seen["content_type"]


def test_asr_client_errors_are_plain(monkeypatch):
    with pytest.raises(lp.LocalVoiceError):
        lp.AsrClient("").transcribe(b"\x01\x00")
    monkeypatch.setattr(
        lp.urllib.request, "urlopen",
        lambda request, timeout: FakeResponse(b"not json"))
    with pytest.raises(lp.LocalVoiceError):
        lp.AsrClient("http://x/asr").transcribe(b"\x01\x00")

    def http_error(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 500, "err", {}, None)

    monkeypatch.setattr(lp.urllib.request, "urlopen", http_error)
    with pytest.raises(lp.LocalVoiceError, match="HTTP 500"):
        lp.AsrClient("http://x/asr").transcribe(b"\x01\x00")


def test_tts_client_resamples_and_chunks(monkeypatch):
    seen = {}
    mono_22050 = _encode([4000] * 2205)  # 100 ms at 22050 Hz

    def fake_urlopen(request, timeout):
        seen["payload"] = json.loads(request.data.decode())
        return FakeResponse(mono_22050, {"X-Sample-Rate": "22050"})

    monkeypatch.setattr(lp.urllib.request, "urlopen", fake_urlopen)
    frames = lp.TtsClient("http://127.0.0.1:9002/tts").synthesize_frames(
        "namaste", "hi")
    assert seen["payload"] == {"text": "namaste", "language": "hi"}
    assert frames and all(len(f) == CALL_FRAME_BYTES for f in frames)
    assert 9 <= len(frames) <= 11  # ~100 ms of 10 ms frames
    peak, _rms = _pcm_level(frames[0])
    assert peak == 4000


def test_tts_default_rate_and_bad_rate(monkeypatch):
    monkeypatch.setattr(
        lp.urllib.request, "urlopen",
        lambda request, timeout: FakeResponse(_encode([1000] * 2205)))
    assert lp.TtsClient("http://x/tts").synthesize("hi")  # default 22050
    monkeypatch.setattr(
        lp.urllib.request, "urlopen",
        lambda request, timeout: FakeResponse(
            _encode([1000] * 100), {"X-Sample-Rate": "999999"}))
    with pytest.raises(lp.LocalVoiceError):
        lp.TtsClient("http://x/tts").synthesize("hi")


# --- pipeline ---------------------------------------------------------------
class FakeAsr:
    async def atranscribe(self, pcm):
        return lp.AsrResult(text="gana lagao", language="hi")


class FakeTts:
    async def asynthesize(self, text, language=""):
        return lp.mono_to_call(_encode([3000] * 4800), 48_000)


def make_pipe(**cfg_kwargs):
    cfg = lp.LocalVoiceConfig(enabled=True, asr_url="http://x/asr",
                              tts_url="http://x/tts", **cfg_kwargs)
    heard = []
    pipe = lp.LocalVoicePipeline(
        cfg, on_utterance=lambda text, sid: heard.append((text, sid)),
        asr_client=FakeAsr(), tts_client=FakeTts())
    return pipe, heard


def speak_utterance(pipe, speaker_id=None):
    result = None
    for _ in range(30):
        pipe.feed_frame(loud_frame(), speaker_id)
    for _ in range(70):
        result = pipe.feed_frame(SILENCE, speaker_id) or result
    return result


def test_pipeline_disabled_ignores_and_refuses_speak():
    pipe, _ = make_pipe()
    pipe.config.enabled = False
    assert speak_utterance(pipe) is None
    with pytest.raises(lp.LocalVoiceError):
        asyncio.run(pipe.speak("hello"))


def test_pipeline_utterance_to_callback():
    pipe, heard = make_pipe()

    async def run():
        utterance = speak_utterance(pipe, speaker_id=42)
        assert utterance is not None
        # feed_frame scheduled handle_utterance on the running loop
        await asyncio.sleep(0.05)
        return utterance

    asyncio.run(run())
    assert heard == [("gana lagao", 42)]
    assert pipe.last_language == "hi"
    assert lp.classify_turn(heard[0][0]) == "task"


def test_pipeline_owner_gating():
    pipe, _ = make_pipe(owner_only=True, owner_ids=frozenset({42}))
    assert speak_utterance(pipe, speaker_id=99) is None   # stranger ignored
    assert speak_utterance(pipe, speaker_id=42) is not None
    # owner_only with no known ids does not deafen the call
    pipe2, _ = make_pipe(owner_only=True)
    assert speak_utterance(pipe2, speaker_id=99) is not None


def test_pipeline_muted_discards_partial():
    pipe, _ = make_pipe()
    for _ in range(30):
        pipe.feed_frame(loud_frame(), 42)
    assert pipe.feed_frame(loud_frame(), 42, muted=True) is None
    result = None
    for _ in range(70):
        result = pipe.feed_frame(SILENCE, 42) or result
    assert result is None


def test_pipeline_speak_pull_and_echo_guard():
    pipe, _ = make_pipe()  # barge_in off
    queued = asyncio.run(pipe.speak("namaste"))
    assert queued > 0 and pipe.playback_active
    # inbound ignored while playing back (echo guard)
    assert speak_utterance(pipe, speaker_id=42) is None
    pulled = b""
    while pipe.playback_active:
        pulled += pipe.pull(CALL_FRAME_BYTES)
    assert len(pulled) == queued
    assert pipe.pull(CALL_FRAME_BYTES) == SILENCE  # silence when empty


def test_pipeline_barge_in_clears_playback():
    pipe, _ = make_pipe(barge_in=True)
    asyncio.run(pipe.speak("long reply"))
    assert pipe.playback_active
    pipe.feed_frame(loud_frame(), 42)
    assert not pipe.playback_active
