"""An album item that skips the normal cache (a video sent as a document, a file too large to
download, a native video) still joins its album: one album, one turn. Driven through the real
Telethon ``_on_album``: Telethon delivers the album whole, so every item is in the one turn
and there is no per-item debounce to outrun.

Fork wording: a deferred file is described as "download deferred", never as
"too large" — that phrasing does not exist in the fork.
"""

import pytest

from tests.gateway.test_telegram_documents import (
    _make_album,
    _make_document,
    _make_file_obj,
    _make_message,
    _make_video,
    adapter_for,
)

TOO_BIG = 500 * 1024 * 1024


@pytest.fixture(autouse=True)
def _redirect_cache(tmp_path, monkeypatch):
    for attr in (
        "DOCUMENT_CACHE_DIR",
        "VIDEO_CACHE_DIR",
        "AUDIO_CACHE_DIR",
        "IMAGE_CACHE_DIR",
    ):
        monkeypatch.setattr(f"gateway.platforms.base.{attr}", tmp_path / attr.lower())


async def _album_event(monkeypatch, tmp_path, items):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    await adapter._on_album(_make_album(items))
    adapter.handle_message.assert_awaited_once()
    return adapter.handle_message.await_args.args[0], adapter


def _video_as_document():
    return _make_message(
        document=_make_document("clip.mp4", "video/mp4", 3, _make_file_obj(b"vid")),
        media_group_id="mg",
    )


def _too_large_document():
    return _make_message(
        document=_make_document("huge.zip", "application/zip", file_size=TOO_BIG),
        media_group_id="mg",
    )


def _oversized_video():
    return _make_message(
        video=_make_video(_make_file_obj(b"fake-mp4")), media_group_id="mg"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second_item", [_video_as_document, _too_large_document, _oversized_video]
)
async def test_album_item_on_an_early_exit_path_joins_the_album_turn(
    monkeypatch, tmp_path, second_item
):
    pdf = _make_message(
        document=_make_document(
            "report.pdf", "application/pdf", 13, _make_file_obj(b"%PDF-1.4 fake")
        ),
        caption="see both",
        media_group_id="mg",
    )
    event, adapter = await _album_event(monkeypatch, tmp_path, [pdf, second_item()])
    assert "see both" in event.text
    assert any(url.endswith("report.pdf") for url in event.media_urls), event.media_urls
    if second_item is _too_large_document:
        assert "huge.zip" in event.text and "download deferred" in event.text
        assert adapter._client.download_media.await_count == 1  # only the pdf downloads
    elif second_item is _video_as_document:
        # A video sent as a document caches as video (generated name, .mp4 ext).
        assert len(event.media_urls) == 2
        assert any(url.endswith(".mp4") for url in event.media_urls), event.media_urls
        assert adapter._client.download_media.await_count == 2
    else:  # a native video is not an attachment: no media, but still one turn
        assert len(event.media_urls) == 1
        assert adapter._client.download_media.await_count == 1


@pytest.mark.asyncio
async def test_caption_on_an_album_item_too_large_to_download_reaches_the_album_turn(
    monkeypatch, tmp_path
):
    big = _make_message(
        document=_make_document("huge.zip", "application/zip", file_size=TOO_BIG),
        caption="see both",
        media_group_id="mg",
    )
    pdf = _make_message(
        document=_make_document(
            "report.pdf", "application/pdf", 13, _make_file_obj(b"%PDF-1.4 fake")
        ),
        media_group_id="mg",
    )
    event, _adapter = await _album_event(monkeypatch, tmp_path, [big, pdf])
    assert "see both" in event.text and "download deferred" in event.text
    assert "huge.zip" in event.text
    assert any(url.endswith("report.pdf") for url in event.media_urls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "names",
    [("a.zip", "b.zip"), ("r.zip", "r.zip")],
    ids=["distinct-names", "same-name"],
)
async def test_each_too_large_album_item_keeps_its_own_note(
    monkeypatch, tmp_path, names
):
    """Two too-large documents: the agent is told about both (#151871), even when
    they share a name, and the caption still arrives once. Native videos ride
    along in the same turn but get no note of their own — the intake only
    describes photo/document attachments (see test_telegram_documents.py)."""
    items = [
        _make_message(
            document=_make_document(name, "application/zip", file_size=TOO_BIG),
            caption="see" if index == 0 else None,
            media_group_id="mg",
        )
        for index, name in enumerate(names)
    ]
    items += [_oversized_video(), _oversized_video()]
    event, _adapter = await _album_event(monkeypatch, tmp_path, items)
    # The caption is the turn's own first line; the intake note echoes it once
    # inside the first attachment's context line ("caption: see").
    assert event.text.split("\n", 1)[0] == "see", event.text
    assert event.text.count("caption: see") == 1, event.text
    assert event.text.count("download deferred") == 2, event.text
    if names[0] == names[1]:
        assert event.text.count(names[0]) == 2, event.text
    else:
        assert event.text.count(names[0]) == 1 and event.text.count(names[1]) == 1, (
            event.text
        )
    assert event.media_urls == []
