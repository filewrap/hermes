"""Tests for Telegram document handling on the fork's Telethon/MTProto path.

Fork contract (this file is NOT a port of upstream's
``tests/gateway/test_telegram_documents.py`` — it replaces it):

- There is no upstream Bot API library here: the adapter is
  ``plugins/platforms/telegram/telethon_adapter.py`` (``TelethonAdapter``),
  and ``plugins/platforms/telegram/adapter.py`` is only a registration shim.
  Messages are Telethon-shaped ``SimpleNamespace`` stand-ins: ``.message``
  is the caption/text, ``.document`` / ``.photo`` mark the media, and
  ``.file`` carries ``name`` / ``size`` / ``mime_type``.
- Downloads go through ``client.download_media(message, file=bytes)``; the
  rig stubs it to return the bytes the ``_make_file_obj`` payload holds.
- Document text is NEVER inlined into the turn: the fork's inbound path
  caches small files (<= 8 MiB cumulative, within the 128 MiB inbound cap)
  to ``media_urls`` and describes larger ones in the event text with a
  "download deferred" note. ``media_text_inlined`` stays ``[]``.
- Albums arrive whole via ``TelethonAdapter._on_album`` as ONE turn; a
  grouped ``NewMessage`` without the album-representative marker is dropped.

The helper names match upstream's so the other Telegram test files can keep
importing them (``_make_document``, ``_make_file_obj``, ``_make_message``,
``_make_update``, ``_make_photo``), but every helper builds fork-shaped
objects.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import types

from agent.context_references import parse_context_references
from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageType
from gateway.session import SessionSource
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter

# A 1x1 PNG: the smallest bytes the image cache accepts as an image.
_PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c6360000000020001e221bc330000000049454e44ae426082"
)
TOO_BIG = 500 * 1024 * 1024


# ---------------------------------------------------------------------------
# Helpers to build fake Telethon messages (same names as upstream's file)
# ---------------------------------------------------------------------------


def _make_file_obj(data: bytes = b"hello"):
    """The bytes ``client.download_media`` returns for this file."""
    return SimpleNamespace(data=bytearray(data))


def _make_document(
    file_name="report.pdf",
    mime_type="application/pdf",
    file_size=1024,
    file_obj=None,
):
    """A Telethon document stand-in: the message's ``.document`` plus its bytes."""
    doc = SimpleNamespace(file_name=file_name, mime_type=mime_type, file_size=file_size)
    if file_obj is not None:
        doc._test_bytes = bytes(file_obj.data)
    return doc


def _make_photo(file_obj=None):
    """A Telethon photo stand-in (one photo size)."""
    photo = SimpleNamespace()
    if file_obj is not None:
        photo._test_bytes = bytes(file_obj.data)
    return photo


def _make_video(file_obj=None):
    """A Telethon video stand-in."""
    video = SimpleNamespace()
    if file_obj is not None:
        video._test_bytes = bytes(file_obj.data)
    return video


def _make_message(
    document=None, caption=None, media_group_id=None, photo=None, video=None
):
    """Build a fake Telethon Message with the given document/photo/video."""
    if document is not None:
        file_info = SimpleNamespace(
            name=document.file_name,
            size=document.file_size,
            mime_type=document.mime_type,
        )
        test_bytes = getattr(document, "_test_bytes", b"")
    elif photo is not None:
        sizes = photo if isinstance(photo, list) else [photo]
        test_bytes = getattr(sizes[0], "_test_bytes", b"")
        file_info = SimpleNamespace(
            name="photo.jpg", size=len(test_bytes), mime_type="image/jpeg"
        )
    elif video is not None:
        test_bytes = getattr(video, "_test_bytes", b"")
        file_info = SimpleNamespace(
            name="video.mp4", size=len(test_bytes), mime_type="video/mp4"
        )
    else:
        test_bytes = b""
        file_info = SimpleNamespace(name="", size=0, mime_type="")
    msg = SimpleNamespace(
        id=42,
        grouped_id=media_group_id,
        message=caption or "",
        photo=photo,
        video=video,
        video_note=None,
        audio=None,
        voice=None,
        sticker=None,
        document=document,
        file=file_info,
        reply_to_msg_id=None,
        reply_to=None,
        fwd_from=None,
        chat_id=7,
        sender_id=1,
        entities=[],
        date=None,
    )
    msg._test_bytes = test_bytes
    return msg


def _make_update(msg):
    """Wrap a message in a fake Telethon NewMessage event."""
    return SimpleNamespace(message=msg, chat_id=7, sender_id=1)


def _make_album(messages):
    """Wrap messages in a fake Telethon Album event (the sole delivery path)."""
    return SimpleNamespace(messages=list(messages), message=messages[0], chat_id=7)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _redirect_cache(tmp_path, monkeypatch):
    """Point the media caches at tmp_path so tests don't touch ~/.hermes."""
    for attr in (
        "DOCUMENT_CACHE_DIR",
        "VIDEO_CACHE_DIR",
        "AUDIO_CACHE_DIR",
        "IMAGE_CACHE_DIR",
    ):
        monkeypatch.setattr(f"gateway.platforms.base.{attr}", tmp_path / attr.lower())


def adapter_for(monkeypatch, tmp_path, *, authorized=True):
    """A TelethonAdapter whose inbound path ends at a stubbed handle_message.

    Mirrors ``tests/plugins/platforms/telegram/test_control_media_integration.py``:
    ``client.download_media`` returns the bytes the message's file payload
    holds, so small files really download and cache.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    source = SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="7",
        chat_type="dm",
        user_id="7",
        user_name="Alice",
    )
    adapter = TelethonAdapter(PlatformConfig())
    adapter._client = AsyncMock()

    async def _download_media(message, file=None, **_kw):
        return bytes(getattr(message, "_test_bytes", b""))

    adapter._client.download_media = AsyncMock(side_effect=_download_media)
    adapter._source = AsyncMock(return_value=source)
    adapter._multiuser_home = lambda _source: None
    adapter._authorized = lambda _source: authorized
    adapter._group_triggered = AsyncMock(return_value=True)
    adapter._refresh_command_menu = AsyncMock()
    adapter._cache_inbound_peer = AsyncMock()
    adapter._send_rich_ui = AsyncMock()
    adapter.handle_message = AsyncMock()
    adapter._remember_peer("7", types.InputPeerUser(7, 0))
    return adapter, source


async def _dispatched(adapter, messages):
    """Drive messages through _on_album (or _on_new_message for one) and return the event."""
    if len(messages) == 1 and not getattr(messages[0], "grouped_id", None):
        await adapter._on_new_message(_make_update(messages[0]))
    else:
        await adapter._on_album(_make_album(messages))
    adapter.handle_message.assert_awaited_once()
    return adapter.handle_message.await_args.args[0]


# ---------------------------------------------------------------------------
# Document type detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_document_message_is_typed_document(monkeypatch, tmp_path):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    event = await _dispatched(adapter, [_make_message(document=_make_document())])
    assert event.message_type == MessageType.DOCUMENT


# ---------------------------------------------------------------------------
# Forwarded text / adapter notes carry no live @ references (upstream
# TestDocumentDownloadBlock additions, Telethon form: a forward is
# ``fwd_from``; document text is cached, never inlined, so only the
# caption's own reference can be live)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("forwarded", [True, False])
async def test_forwarded_caption_carries_no_live_reference(monkeypatch, tmp_path, forwarded):
    """A forwarded caption was written by somebody else; the sender's own stays live."""
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    content = b"read @file:notes.txt now"
    doc = _make_document(file_name="todo.txt", mime_type="text/plain",
                         file_size=len(content), file_obj=_make_file_obj(content))
    msg = _make_message(document=doc, caption="see @diff too")
    msg.fwd_from = object() if forwarded else None
    event = await _dispatched(adapter, [msg])
    assert len(parse_context_references(event.text)) == (0 if forwarded else 1)
    assert "todo.txt" in event.text


@pytest.mark.asyncio
@pytest.mark.parametrize("forwarded", [True, False])
async def test_forwarded_text_carries_no_live_reference(monkeypatch, tmp_path, forwarded):
    """Also when our own handle, cut out of the text, was what kept a reference apart."""
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    adapter._bot_username, adapter._bot_id = "hermes_bot", 999
    msg = _make_message(caption="@hermes_bot read @file:notes.txt and @@hermes_bot diff now")
    msg.fwd_from = object() if forwarded else None
    event = await _dispatched(adapter, [msg])
    # Fork: forwarded messages carry an origin banner line before the text.
    body = event.text.replace("\uff20", "@")
    if forwarded:
        assert body.startswith("[Forwarded")
        body = body.split("\n", 1)[1]
    assert body == "read @file:notes.txt and @diff now"
    assert len(parse_context_references(event.text)) == (0 if forwarded else 2)


@pytest.mark.asyncio
async def test_a_note_names_a_file_without_a_live_reference(monkeypatch, tmp_path):
    """The uploader picks a file's name, and the note about it joins the sender's text."""
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    doc = _make_document(file_name="@diff report @file:notes.txt x.zip",
                         mime_type="application/zip", file_size=TOO_BIG)
    event = await _dispatched(adapter, [_make_message(document=doc, caption="see this")])
    assert "notes.txt x.zip" in event.text
    assert parse_context_references(event.text) == []

@pytest.mark.asyncio
async def test_photo_message_is_typed_photo(monkeypatch, tmp_path):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    event = await _dispatched(
        adapter, [_make_message(photo=_make_photo(_make_file_obj(_PNG_1X1)))]
    )
    assert event.message_type == MessageType.PHOTO


@pytest.mark.asyncio
async def test_plain_text_message_is_typed_text(monkeypatch, tmp_path):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    event = await _dispatched(adapter, [_make_message(caption="hello there")])
    assert event.message_type == MessageType.TEXT
    assert event.text == "hello there"
    assert event.media_urls == []


@pytest.mark.asyncio
async def test_command_message_is_typed_command(monkeypatch, tmp_path):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    event = await _dispatched(adapter, [_make_message(caption="/new")])
    assert event.message_type == MessageType.COMMAND
    assert event.get_command() == "new"


@pytest.mark.parametrize(
    "kind, message",
    [
        ("photo", SimpleNamespace(photo=object())),
        ("video", SimpleNamespace(video=object())),
        ("voice", SimpleNamespace(voice=object())),
        ("audio", SimpleNamespace(audio=object())),
        ("sticker", SimpleNamespace(sticker=object())),
        ("document", SimpleNamespace(document=object())),
        ("command", SimpleNamespace()),
        ("text", SimpleNamespace()),
    ],
)
def test_message_kind_detection(kind, message):
    message.message = "/new" if kind == "command" else ""
    for attr in ("photo", "video", "voice", "audio", "sticker", "document"):
        if not hasattr(message, attr):
            setattr(message, attr, None)
    expected = {
        "photo": MessageType.PHOTO,
        "video": MessageType.VIDEO,
        "voice": MessageType.VOICE,
        "audio": MessageType.AUDIO,
        "sticker": MessageType.STICKER,
        "document": MessageType.DOCUMENT,
        "command": MessageType.COMMAND,
        "text": MessageType.TEXT,
    }[kind]
    assert TelethonAdapter._message_kind(message, [], message.message) == expected


# ---------------------------------------------------------------------------
# Small files: cached to media_urls, never inlined
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_small_text_document_is_cached_not_inlined(monkeypatch, tmp_path):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    body = b"Hello from a text file"
    doc = _make_document(
        file_name="notes.txt",
        mime_type="text/plain",
        file_size=len(body),
        file_obj=_make_file_obj(body),
    )
    event = await _dispatched(adapter, [_make_message(document=doc)])
    assert "Hello from a text file" not in event.text
    assert "notes.txt" in event.text
    assert event.media_text_inlined == []
    assert len(event.media_urls) == 1
    assert Path(event.media_urls[0]).read_bytes() == body
    assert event.media_types == ["text/plain"]


@pytest.mark.asyncio
async def test_document_caption_survives_alongside_the_cached_file(
    monkeypatch, tmp_path
):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    body = b"file text"
    doc = _make_document(
        file_name="doc.txt",
        mime_type="text/plain",
        file_size=len(body),
        file_obj=_make_file_obj(body),
    )
    event = await _dispatched(
        adapter, [_make_message(document=doc, caption="Please summarize")]
    )
    assert "Please summarize" in event.text
    assert "file text" not in event.text
    assert len(event.media_urls) == 1
    assert Path(event.media_urls[0]).read_bytes() == body


@pytest.mark.asyncio
async def test_photo_is_cached_as_an_image(monkeypatch, tmp_path):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    event = await _dispatched(
        adapter, [_make_message(photo=_make_photo(_make_file_obj(_PNG_1X1)))]
    )
    assert len(event.media_urls) == 1
    assert event.media_urls[0].endswith(".jpg")
    assert Path(event.media_urls[0]).read_bytes() == _PNG_1X1
    assert event.media_types == ["image/jpeg"]


@pytest.mark.asyncio
async def test_non_image_photo_bytes_are_not_cached(monkeypatch, tmp_path):
    # The cache layer refuses the bytes (see the direct call below), and the
    # turn carries no file. Note the fork gap this pins: _prepare_attachment_intake
    # discards the cache failure note, so the turn still says "ready for
    # automatic download" with no file attached — surfacing that note needs
    # the owner's word, it is not fixed here.
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    message = _make_message(photo=_make_photo(_make_file_obj(b"not an image")))
    paths, _types, note = await adapter._cache_inbound_media(message)
    assert paths == []
    assert note == "[Telegram attachment could not be cached]"
    event = await _dispatched(adapter, [message])
    assert event.media_urls == []


# ---------------------------------------------------------------------------
# Large files: described, never downloaded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_large_document_is_deferred_with_a_note(monkeypatch, tmp_path):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    doc = _make_document(
        file_name="huge.zip", mime_type="application/zip", file_size=TOO_BIG
    )
    event = await _dispatched(
        adapter, [_make_message(document=doc, caption="see this")]
    )
    assert "see this" in event.text
    assert "huge.zip" in event.text and "download deferred" in event.text
    assert event.media_urls == []
    adapter._client.download_media.assert_not_awaited()
    adapter._send_rich_ui.assert_awaited_once()  # the explicit-download prompt


@pytest.mark.asyncio
async def test_oversize_cache_call_is_refused_without_downloading(
    monkeypatch, tmp_path
):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    message = _make_message(
        document=_make_document("huge.zip", "application/zip", TOO_BIG)
    )
    paths, _types, note = await adapter._cache_inbound_media(message)
    assert paths == []
    assert note == "[Telegram attachment omitted: it exceeds the configured size limit]"
    adapter._client.download_media.assert_not_awaited()


@pytest.mark.asyncio
async def test_downloaded_bytes_over_the_cap_are_refused(monkeypatch, tmp_path):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    body = b"x" * 1024
    message = _make_message(
        document=_make_document(
            "small.txt", "text/plain", len(body), _make_file_obj(body)
        )
    )
    adapter._client.download_media = AsyncMock(return_value=b"x" * (200 * 1024 * 1024))
    paths, _types, note = await adapter._cache_inbound_media(message)
    assert paths == []
    assert note == "[Telegram attachment omitted: it exceeds the configured size limit]"


@pytest.mark.asyncio
async def test_unverifiable_size_is_omitted_without_downloading(monkeypatch, tmp_path):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    message = _make_message(
        document=_make_document("mystery.bin", "application/octet-stream", 0)
    )
    paths, _types, note = await adapter._cache_inbound_media(message)
    assert paths == []
    assert note == "[Telegram attachment omitted: size could not be verified]"
    adapter._client.download_media.assert_not_awaited()


# ---------------------------------------------------------------------------
# Albums: one turn, joined captions, cached files
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_album_arrives_as_one_turn_with_the_joined_caption(monkeypatch, tmp_path):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    first = _make_message(
        document=_make_document("a.txt", "text/plain", 5, _make_file_obj(b"alpha")),
        caption="compare these",
        media_group_id="mg",
    )
    second = _make_message(
        document=_make_document("b.txt", "text/plain", 4, _make_file_obj(b"beta")),
        media_group_id="mg",
    )
    event = await _dispatched(adapter, [first, second])
    assert event.text.startswith("compare these")
    assert "alpha" not in event.text and "beta" not in event.text
    assert event.media_text_inlined == []
    assert len(event.media_urls) == 2
    assert {Path(url).read_bytes() for url in event.media_urls} == {b"alpha", b"beta"}


@pytest.mark.asyncio
async def test_grouped_new_message_without_the_album_marker_is_dropped(
    monkeypatch, tmp_path
):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    message = _make_message(
        document=_make_document("a.txt", "text/plain", 5, _make_file_obj(b"alpha")),
        caption="compare these",
        media_group_id="mg",
    )
    # Telethon fires one NewMessage per album member plus one Album event;
    # only the Album event is admitted, so the NewMessage copy is dropped.
    await adapter._on_new_message(_make_update(message))
    adapter.handle_message.assert_not_awaited()
    adapter._client.download_media.assert_not_awaited()


@pytest.mark.asyncio
async def test_video_message_is_not_cached(monkeypatch, tmp_path):
    # Fork gap (noted, not fixed here): the attachment intake only covers
    # photo/document, so a native video reaches the turn with no media.
    # Upstream cached it; changing that needs the owner's word.
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    event = await _dispatched(
        adapter,
        [
            _make_message(
                video=_make_video(_make_file_obj(b"fake-mp4")),
                caption="what is in this clip?",
            )
        ],
    )
    assert event.message_type == MessageType.VIDEO
    assert "what is in this clip?" in event.text
    assert event.media_urls == []
    adapter._client.download_media.assert_not_awaited()
