"""A text file sent with a slash-command caption (``/goal summarize this``) keeps the command first.

Fork contract: the Telegram path never inlines a document's text into the
turn (see ``tests/gateway/test_telegram_documents.py``), so a command
caption cannot be hidden by inlined content in the first place — the file
stays attached as a cached path and the agent is told to read it. What this
file pins is the other half of the same behaviour: the joined captions stay
the event text, the command still parses, and the file bodies live only in
the cached ``media_urls`` files, never in ``event.text``.

The ``inline_document_text`` unit cases below cover the shared helper
(Discord/Slack still inline); the Telegram cases drive the real Telethon
adapter through ``_on_album``.
"""

from unittest.mock import AsyncMock, MagicMock
from unittest.mock import patch

import pytest


@pytest.mark.parametrize(
    "caption, injection, expected",
    [
        (
            "look at this",
            "[Content of a.txt]:\nx",
            ("[Content of a.txt]:\nx\n\nlook at this", [True]),
        ),
        ("", "[Content of a.txt]:\nx", ("[Content of a.txt]:\nx", [True])),
        (
            "/goal summarize the report",
            "[Content of a.txt]:\nx",
            ("/goal summarize the report", [False]),
        ),
        (
            "/home/me/notes.txt is attached",
            "[Content of a.txt]:\nx",  # a path, not a command
            ("[Content of a.txt]:\nx\n\n/home/me/notes.txt is attached", [True]),
        ),
        (
            "@file:/tmp/a.txt\n/goal go",
            "[Content of a.txt]:\nx",
            ("@file:/tmp/a.txt\n/goal go", [False]),
        ),
    ],
)
def test_inline_document_text_keeps_a_command_caption_first(
    caption, injection, expected
):
    from gateway.platforms.helpers import (
        inline_document_text,
    )  # here, so the adapter cases run on any base

    assert inline_document_text(caption, injection, [True]) == expected


@pytest.mark.asyncio
async def test_whatsapp_cloud_command_caption_on_a_text_file_stays_a_command(
    tmp_path, monkeypatch
):
    from plugins.platforms.whatsapp_cloud import adapter as wac
    from tests.gateway.test_whatsapp_cloud import _make_adapter

    # No WHATSAPP_ALLOW_ALL_USERS here: the fork deliberately excludes
    # _ALLOW_ALL_ from _PROFILE_GATE_ENV_MARKERS, so the var is inert.
    # _make_adapter already seeds _allow_from with the fixture senders.
    adapter = _make_adapter(app_secret="key")
    adapter._http_client = MagicMock()
    adapter._http_client.get = AsyncMock(
        side_effect=[
            MagicMock(
                status_code=200,
                json=MagicMock(
                    return_value={
                        "url": "https://lookaside.fbsbx.com/whatsapp/m/doc",
                        "mime_type": "text/plain",
                    }
                ),
            ),
            MagicMock(status_code=200, content=b"quarterly numbers: 42"),
        ]
    )
    raw_message = {
        "from": "1555",
        "id": "wamid.doc3",
        "timestamp": "0",
        "type": "document",
        "document": {
            "id": "media_doc_abc",
            "mime_type": "text/plain",
            "filename": "report.txt",
            "caption": "/goal summarize the report",
        },
    }
    with patch.object(wac, "_INBOUND_MEDIA_CACHE", tmp_path):
        event = await adapter._build_message_event_from_cloud(
            raw_message, {"1555": "U"}, {"phone_number_id": "1"}
        )

    assert event is not None
    assert event.get_command() == "goal"
    assert event.get_command_args() == "summarize the report"
    assert len(event.media_urls) == 1 and event.media_text_inlined in ([], [False])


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


async def _telegram_album(tmp_path, monkeypatch, captions):
    """Drive a small album through the real Telethon adapter; return its one turn."""
    from pathlib import Path

    from tests.gateway.test_telegram_documents import (
        _make_album,
        _make_document,
        _make_file_obj,
        _make_message,
        adapter_for,
    )

    adapter, _source = adapter_for(monkeypatch, tmp_path)
    messages = []
    for name, caption in zip(("a.txt", "b.txt", "c.pdf", "d.txt"), captions):
        body = (
            f"SECRETBODY_{name}: 42\n".encode()
        )  # a trailing newline, as real files have
        mime = (
            "application/pdf" if name.endswith(".pdf") else "text/plain"
        )  # a PDF is never inlined
        doc = _make_document(
            file_name=name,
            mime_type=mime,
            file_size=len(body),
            file_obj=_make_file_obj(body),
        )
        messages.append(
            _make_message(document=doc, caption=caption, media_group_id="mg")
        )
    await adapter._on_album(_make_album(messages))
    adapter.handle_message.assert_awaited_once()
    event = adapter.handle_message.await_args.args[0]
    event._cached_bodies = {Path(url).read_bytes() for url in event.media_urls}
    return event


@pytest.mark.asyncio
async def test_telegram_album_with_a_plain_caption_keeps_files_cached_not_inlined(
    tmp_path, monkeypatch
):
    event = await _telegram_album(tmp_path, monkeypatch, ("compare these", None))
    assert event.text.startswith("compare these")
    assert "SECRETBODY" not in event.text
    assert event.media_text_inlined == []
    assert len(event.media_urls) == 2
    assert event._cached_bodies == {
        b"SECRETBODY_a.txt: 42\n",
        b"SECRETBODY_b.txt: 42\n",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("captioned", [0, 1])
async def test_telegram_album_with_a_command_caption_keeps_sibling_files_as_attachments(
    captioned, tmp_path, monkeypatch
):
    """Only one album item carries the caption. Its uncaptioned sibling's text is
    never inlined (the fork never inlines), so it cannot become the goal's
    arguments or hide the command; the files stay attached as cached paths."""
    captions = tuple(
        "/goal summarize both reports" if i == captioned else None for i in range(2)
    )
    event = await _telegram_album(tmp_path, monkeypatch, captions)
    assert event.get_command() == "goal"
    assert event.get_command_args().split("\n", 1)[0] == "summarize both reports"
    assert "SECRETBODY" not in event.text
    assert len(event.media_urls) == 2 and event.media_text_inlined == []
    assert event._cached_bodies == {
        b"SECRETBODY_a.txt: 42\n",
        b"SECRETBODY_b.txt: 42\n",
    }


@pytest.mark.asyncio
async def test_telegram_album_keeps_a_later_items_caption_after_the_command(
    tmp_path, monkeypatch
):
    """A caption on an item merged after the command one survives in the joined text."""
    event = await _telegram_album(
        tmp_path,
        monkeypatch,
        (None, "/goal summarize these", "Use only the 2026 figures", None),
    )
    assert event.get_command() == "goal"
    assert "Use only the 2026 figures" in event.get_command_args()
    assert "SECRETBODY" not in event.text and not any(event.media_text_inlined)
    assert len(event.media_urls) == 4
