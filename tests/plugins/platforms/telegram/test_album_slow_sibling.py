"""A Telegram album stays one turn while a sibling's download is still running (#74965, #150720).

Fork shape: Telethon delivers the album whole via ``_on_album``, so there is
no debounce race to win — the intake caches the items in order and the one
turn waits for both downloads. This pins that a slow second download still
lands in the same turn, with both files. The upstream debounce tests are
gone with the debounce: ``media_group_wait_seconds`` has no callers in the
fork, and there is no max-wait flush that would split a stuck sibling off
into its own turn.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from tests.gateway.test_telegram_documents import (
    _PNG_1X1,
    _make_album,
    _make_file_obj,
    _make_message,
    _make_photo,
    adapter_for,
)
from tests.waiting import async_wait_until


@pytest.fixture(autouse=True)
def _redirect_cache(tmp_path, monkeypatch):
    for attr in (
        "DOCUMENT_CACHE_DIR",
        "VIDEO_CACHE_DIR",
        "AUDIO_CACHE_DIR",
        "IMAGE_CACHE_DIR",
    ):
        monkeypatch.setattr(f"gateway.platforms.base.{attr}", tmp_path / attr.lower())


@pytest.mark.asyncio
async def test_album_waits_for_a_sibling_still_downloading(monkeypatch, tmp_path):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    release, started = asyncio.Event(), asyncio.Event()
    first = _make_message(
        caption="front and back",
        photo=_make_photo(_make_file_obj(_PNG_1X1)),
        media_group_id="mg",
    )
    second = _make_message(
        photo=_make_photo(_make_file_obj(_PNG_1X1)), media_group_id="mg"
    )
    first.id, second.id = 1, 2

    async def _download(message, file=None, **_kw):
        if getattr(message, "id", None) == 2:
            started.set()
            await release.wait()
        return bytes(getattr(message, "_test_bytes", b""))

    adapter._client.download_media = AsyncMock(side_effect=_download)
    task = asyncio.create_task(adapter._on_album(_make_album([first, second])))
    await async_wait_until(lambda: started.is_set(), timeout=5)
    adapter.handle_message.assert_not_awaited()  # the turn waits for the slow sibling
    release.set()
    await task

    adapter.handle_message.assert_awaited_once()
    event = adapter.handle_message.await_args.args[0]
    assert len(event.media_urls) == 2
    assert all(url.endswith(".jpg") for url in event.media_urls), event.media_urls
    assert event.text.startswith("front and back")
