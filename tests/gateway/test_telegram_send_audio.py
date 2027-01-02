"""Audio sends on the Telethon adapter: a voice bubble is Ogg/Opus by content, not extension, and
an .mp3/.m4a carries the track's own performer/title/cover tags into the music player.

Telethon-native rewrite of upstream's send-audio tests against a scripted client: the wire shape
asserted here is ``send_file`` kwargs (``voice_note`` / ``force_document`` / ``attributes`` /
``thumb``), not the other transport's method names.
"""

import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter

_needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed (the CI runner ships without them)",
)


def _adapter():
    adapter = TelethonAdapter(PlatformConfig(enabled=True, extra={}))
    calls = []

    async def _send_file(peer, file_path, **kwargs):
        if kwargs.get("thumb"):
            with open(kwargs["thumb"], "rb") as fh:
                kwargs["_thumb_head"] = fh.read(2)
        calls.append((peer, file_path, kwargs))
        return SimpleNamespace(id=2)

    adapter._client = SimpleNamespace(send_file=_send_file)
    adapter._calls = calls
    return adapter


def _tagged_mp3(tmp_path, size="64x64"):
    cover, mp3 = tmp_path / "cover.png", tmp_path / "song.mp3"
    run = lambda *a: subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *a], check=True,
                                    stdin=subprocess.DEVNULL)
    run("-f", "lavfi", "-i", f"color=c=red:s={size}", "-frames:v", "1", str(cover))
    run("-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-i", str(cover), "-map", "0:a", "-map", "1:v",
        "-c:v", "mjpeg", "-disposition:v", "attached_pic", "-metadata", "artist=Hermes Band",
        "-metadata", "title=Probe Song", "-id3v2_version", "3", str(mp3))
    return mp3


@_needs_ffmpeg
@pytest.mark.asyncio
async def test_mp3_send_carries_player_tags_and_cover(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.platforms.base.transcode_to_ogg_opus", lambda *a, **kw: None)
    adapter = _adapter()
    result = await adapter.send_voice("123", str(_tagged_mp3(tmp_path)), caption="Here is **your song**")

    assert result.success is True
    _peer, _path, kwargs = adapter._calls[0]
    assert not kwargs.get("voice_note") and not kwargs.get("force_document")
    audio = next(a for a in kwargs["attributes"] if type(a).__name__ == "DocumentAttributeAudio")
    assert (audio.performer, audio.title) == ("Hermes Band", "Probe Song")
    assert kwargs["_thumb_head"] == b"\xff\xd8"  # the embedded cover, as a JPEG


@pytest.mark.asyncio
async def test_mp3_player_fields_reach_send_and_cover_is_removed(tmp_path, monkeypatch):
    """Runs without ffmpeg (as on CI): whatever the tag reader found reaches the send, then the cover is deleted."""
    track, cover = tmp_path / "song.mp3", tmp_path / "cover.jpg"
    track.write_bytes(b"not really an mp3")
    cover.write_bytes(b"\xff\xd8 cover")
    monkeypatch.setattr("gateway.platforms.base.transcode_to_ogg_opus", lambda *a, **kw: None)
    monkeypatch.setattr(
        "plugins.platforms.telegram.telegram_audio_meta.audio_player_fields",
        lambda _path: {"performer": "Hermes Band", "title": "Probe Song", "thumbnail_path": str(cover)})
    adapter = _adapter()

    result = await adapter.send_voice("123", str(track), caption="track")

    assert result.success is True
    _peer, _path, kwargs = adapter._calls[0]
    audio = next(a for a in kwargs["attributes"] if type(a).__name__ == "DocumentAttributeAudio")
    assert (audio.performer, audio.title, kwargs["thumb"]) == ("Hermes Band", "Probe Song", str(cover))
    assert not cover.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("codec, voice_note, force_document", [
    (b"OpusHead", True, False), (b"\x01vorbis", False, True)])
async def test_only_real_opus_is_sent_as_a_voice_note(tmp_path, monkeypatch, codec, voice_note, force_document):
    """An ``.ogg`` can hold Vorbis, which a voice bubble cannot play: unconverted, it goes out as the file it is."""
    monkeypatch.setattr("gateway.platforms.base.transcode_to_ogg_opus", lambda *a, **kw: None)
    ogg = tmp_path / "reply.ogg"
    ogg.write_bytes(b"OggS" + bytes(22) + b"\x01\x1e" + codec + bytes(40))
    adapter = _adapter()

    assert (await adapter.send_voice("123", str(ogg), is_voice=True)).success
    _peer, _path, kwargs = adapter._calls[0]
    assert bool(kwargs.get("voice_note")) is voice_note
    assert bool(kwargs.get("force_document")) is force_document


@pytest.mark.asyncio
async def test_non_opus_voice_transcodes_to_ogg_opus(tmp_path, monkeypatch):
    """An explicit voice request for other audio transcodes first; the bubble carries the result."""
    track, converted = tmp_path / "reply.mp3", tmp_path / "reply.ogg"
    track.write_bytes(b"not really an mp3")
    converted.write_bytes(b"OggS" + bytes(22) + b"\x01\x1eOpusHead" + bytes(40))
    monkeypatch.setattr("gateway.platforms.base.transcode_to_ogg_opus", lambda *a, **kw: str(converted))
    adapter = _adapter()

    assert (await adapter.send_voice("123", str(track), is_voice=True)).success
    _peer, path, kwargs = adapter._calls[0]
    assert path == str(converted) and kwargs.get("voice_note") is True
    assert not converted.exists()  # the transcoded temp file is cleaned up
