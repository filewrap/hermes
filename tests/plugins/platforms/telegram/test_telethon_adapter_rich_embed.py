"""Behaviour contracts: MEDIA photos embedded as ``<img>`` blocks inside the
rich message the Telegram adapter sends (see
``plugins/platforms/telegram/rich_media_embed.py``).

The adapter binds ``tg://photo?id=`` references in a split part to uploaded
files and carries them in the request's ``files=`` list. A part whose
references cannot be bound (a redelivery replayed the text without its
bindings, or an upload failed) still sends its text, with the image tags
stripped, instead of the whole reply dying on one photo.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter


def _embed_photo():
    from telethon import types

    return types.Photo(
        id=123, access_hash=456, file_reference=b"ref",
        date=0, sizes=[types.PhotoSize(type="s", w=1, h=1, size=1)], dc_id=1,
    )


class _EmbedClient:
    """Fake Telethon client: uploads a photo, then answers sends."""

    def __init__(self, fail_upload=False):
        self.requests = []
        self.fail_upload = fail_upload

    async def upload_file(self, path):
        if self.fail_upload:
            raise RuntimeError("upload failed")
        from telethon import types

        return types.InputFile(id=1, parts=1, name="x", md5_checksum="")

    async def __call__(self, request):
        from telethon import functions, types

        self.requests.append(request)
        if isinstance(request, functions.messages.UploadMediaRequest):
            return types.MessageMediaPhoto(photo=_embed_photo())
        return SimpleNamespace(id=900)


def _send_requests(client):
    from telethon import functions

    return [r for r in client.requests
            if isinstance(r, functions.messages.SendMessageRequest)]


def _adapter_with_client(client):
    from telethon import types

    adapter = TelethonAdapter(PlatformConfig())
    adapter._client = client
    adapter._input_peer_for = AsyncMock(return_value=types.InputPeerUser(42, 0))
    return adapter


_EMBED_HTML = ("<p>NodeSeek summary.</p><p><img src=\"tg://photo?id=1\"></p>"
               "<p>claude-opus-5-5 · 7% · ~</p>")


@pytest.mark.asyncio
async def test_send_binds_embedded_photo_into_the_rich_message(tmp_path):
    """A part carrying ``tg://photo?id=`` refs and bindings sends one rich
    message whose ``files=`` holds the uploaded photo — the preview sits
    inside the message, not in a separate photo message."""
    from telethon import types

    png = tmp_path / "ns_img.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n")
    client = _EmbedClient()
    adapter = _adapter_with_client(client)
    metadata = {"telegram_rich_media": [
        {"id": "1", "media": {"type": "photo", "media": str(png)}}]}
    result = await adapter.send("123", _EMBED_HTML, metadata=metadata)
    assert result.success
    sent = _send_requests(client)
    assert len(sent) == 1
    rich = sent[0].rich_message
    assert isinstance(rich, types.InputRichMessageHTML)
    assert "tg://photo?id=1" in rich.html
    assert len(rich.files) == 1
    assert isinstance(rich.files[0], types.InputRichFilePhoto)
    assert rich.files[0].id == "1"


@pytest.mark.asyncio
async def test_send_strips_unbound_img_refs_on_redelivery_replay():
    """A redelivery replays the stored text without its bindings: the image
    tags are stripped and the text still lands instead of the reply failing
    on an unbound reference."""
    from telethon import types

    client = _EmbedClient()
    adapter = _adapter_with_client(client)
    result = await adapter.send("123", _EMBED_HTML, metadata={})
    assert result.success
    sent = _send_requests(client)
    assert len(sent) == 1
    rich = sent[0].rich_message
    assert isinstance(rich, types.InputRichMessageHTML)
    assert "tg://photo?id=1" not in rich.html
    assert "NodeSeek summary." in rich.html
    assert not getattr(rich, "files", None)


@pytest.mark.asyncio
async def test_send_strips_img_when_the_upload_fails(tmp_path):
    """A failed upload must not kill the reply: the image tag is stripped and
    the text still lands."""
    png = tmp_path / "ns_img.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n")
    client = _EmbedClient(fail_upload=True)
    adapter = _adapter_with_client(client)
    metadata = {"telegram_rich_media": [
        {"id": "1", "media": {"type": "photo", "media": str(png)}}]}
    result = await adapter.send("123", _EMBED_HTML, metadata=metadata)
    assert result.success
    sent = _send_requests(client)
    assert len(sent) == 1
    assert "tg://photo?id=1" not in sent[0].rich_message.html
