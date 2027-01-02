"""A photo or file that arrives only inside ``rich_message`` blocks is found, at any nesting, and its caption is
message text (#155902): before, the adapter flattened block text alone and the agent got the caption, not the image."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.platforms.event import MessageType
from tests.waiting import async_wait_until
from plugins.platforms.telegram.telegram_entities import rich_message_text
from plugins.platforms.telegram.telegram_rich_media import rich_media_items


@pytest.fixture(autouse=True)
def _redirect_cache(tmp_path, monkeypatch):
    for attr in ("DOCUMENT_CACHE_DIR", "VIDEO_CACHE_DIR", "AUDIO_CACHE_DIR", "IMAGE_CACHE_DIR"):
        monkeypatch.setattr(f"gateway.platforms.base.{attr}", tmp_path / attr.lower())


def _photo(fid):
    return {"type": "photo", "photo": [{"file_id": f"{fid}-small"}, {"file_id": fid, "file_size": 9}],
            "caption": {"text": f"caption {fid}"}}


def test_every_media_block_is_found_in_order_with_its_caption_as_text():
    msg = SimpleNamespace(text=None, api_kwargs={"rich_message": {"blocks": [
        _photo("p1"),
        {"type": "paragraph", "text": "look at these"},
        {"type": "collage", "blocks": [_photo("p2"), {"type": "video", "video": {"file_id": "v1"}}]},
        {"type": "list", "items": [{"label": "-", "blocks": [
            {"type": "document", "document": {"file_id": "d1", "file_name": "a.pdf", "mime_type": "application/pdf"}}]}]},
        {"type": "photo", "photo": []},  # no sizes: nothing to fetch
    ]}})
    assert [(fid, mime, kind) for _block, fid, _media, mime, kind in rich_media_items(msg)] == [
        ("p1", "", "image"), ("p2", "", "image"), ("v1", "video/mp4", "video"), ("d1", "application/pdf", None)]
    assert rich_message_text(msg).splitlines()[:2] == ["caption p1", "look at these"]



def _rich_photo_message(caption="caption p1", msg_id=2):
    """A Telethon message whose photo lives only in its rich blocks:
    ``rich_message.photos`` (TL ``RichMessage``), caption as block text."""
    from telethon.tl.types import PageBlockPhoto, PageCaption, RichMessage, TextPlain

    from tests.gateway.test_telegram_documents import _PNG_1X1
    from tests.plugins.platforms.telegram.test_text_then_photo_one_turn import _text

    photo = SimpleNamespace(sizes=[SimpleNamespace(size=len(_PNG_1X1))], _test_bytes=_PNG_1X1)
    msg = _text(caption, msg_id=msg_id)
    msg.rich_message = RichMessage(
        blocks=[PageBlockPhoto(photo_id=1, caption=PageCaption(text=TextPlain(text=caption),
                                                                credit=TextPlain(text="")))],
        photos=[photo], documents=[])
    return msg


@pytest.mark.asyncio
async def test_a_question_then_a_rich_photo_is_two_turns_with_the_image_on_the_second(monkeypatch, tmp_path):
    """Fork contract: no text batching — the question is its own turn and the
    rich photo follows as its own turn carrying the image (upstream merged
    them into one). The image must still arrive, not the caption alone."""
    from tests.plugins.platforms.telegram.test_text_then_photo_one_turn import _adapter, _text, _update

    adapter = _adapter(monkeypatch, tmp_path)
    await adapter._on_new_message(_update(_text("Is this a real study?")))
    await adapter._on_new_message(_update(_rich_photo_message()))
    await async_wait_until(lambda: adapter.handle_message.await_count == 2, timeout=5)
    question, photo = [c.args[0] for c in adapter.handle_message.await_args_list]
    assert question.text == "Is this a real study?" and question.media_urls == []
    assert len(photo.media_urls) == 1 and photo.media_urls[0].endswith(".jpg")
    assert photo.message_type == MessageType.PHOTO
    assert "caption p1" in photo.text


@pytest.mark.asyncio
async def test_a_rich_photo_replying_to_a_photo_carries_both_images(monkeypatch, tmp_path):
    """A rich photo sent as a reply downloads the replied-to photo too: both
    images ride the rich photo's turn, after the question's own turn."""
    from tests.gateway.test_telegram_documents import _PNG_1X1, _make_file_obj, _make_message, _make_photo
    from tests.plugins.platforms.telegram.test_text_then_photo_one_turn import _adapter, _text, _update

    adapter = _adapter(monkeypatch, tmp_path)
    replied = _make_message(photo=_make_photo(_make_file_obj(_PNG_1X1)), caption="the post")
    rich = _rich_photo_message()
    rich.reply_to_msg_id = 41
    rich.get_reply_message = AsyncMock(return_value=replied)
    await adapter._on_new_message(_update(_text("Is this a real study?")))
    await adapter._on_new_message(_update(rich))
    await async_wait_until(lambda: adapter.handle_message.await_count == 2, timeout=5)
    question, photo = [c.args[0] for c in adapter.handle_message.await_args_list]
    assert question.text == "Is this a real study?" and question.media_urls == []
    assert len(photo.media_urls) == 2 and all(p.endswith(".jpg") for p in photo.media_urls)
    assert "caption p1" in photo.text
