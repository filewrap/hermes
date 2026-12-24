"""A short Telegram question and the photo sent right after it are two turns (#33270).

Fork contract: there is no text batching in the fork — no ``_handle_text_message`` /
``_handle_media_message``, no text debounce claiming a following photo. Each
message is its own turn: the question dispatches at once, and the photo
follows as its own turn carrying the image. The upstream one-turn tests are
rewritten to pin the fork's two-turn behaviour; the topic tests pin that each
turn still routes to the topic bound when IT arrives.

Dropped with the batching: the observe-only-photo test (the fork has no
``_should_process_message`` / ``_gate_or_observe`` machinery — observation is
``_observe_telegram_message`` on admitted messages, a different path).
"""

from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.session import SessionSource
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.gateway.test_telegram_documents import (
    _PNG_1X1,
    _make_album,
    _make_file_obj,
    _make_message,
    _make_photo,
    _make_update,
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


def _text(text: str, user_id: int = 1, msg_id: int = 1):
    msg = _make_message(caption=text)
    msg.id, msg.sender_id = msg_id, user_id
    return msg


def _photo(user_id: int = 1, msg_id: int = 2):
    msg = _make_message(photo=_make_photo(_make_file_obj(_PNG_1X1)))
    msg.id, msg.sender_id = msg_id, user_id
    return msg


def _update(msg):
    return _make_update(msg)


def _adapter(monkeypatch, tmp_path, *, chat_type="dm", chat_id="7"):
    """The fork rig, with _source reading the sender/thread off each message."""
    adapter, _source = adapter_for(monkeypatch, tmp_path)

    async def _source_for(event):
        message = getattr(event, "message", None)
        return SessionSource(
            platform=Platform.TELEGRAM,
            chat_id=chat_id,
            chat_type=chat_type,
            user_id=str(getattr(message, "sender_id", 7) or 7),
            user_name="Alice",
            thread_id=(
                str(getattr(message, "message_thread_id", None))
                if getattr(message, "message_thread_id", None) is not None
                else None
            ),
        )

    adapter._source = AsyncMock(side_effect=_source_for)
    return adapter


async def _text_then_photo(adapter, *, photo_user: int = 1):
    await adapter._on_new_message(_update(_text("Is this a real study?")))
    await adapter._on_new_message(_update(_photo(user_id=photo_user)))
    await async_wait_until(lambda: adapter.handle_message.await_count == 2, timeout=5)
    return [call.args[0] for call in adapter.handle_message.await_args_list]


@pytest.mark.asyncio
async def test_question_then_photo_is_two_turns_with_the_image_on_the_second(
    monkeypatch, tmp_path
):
    events = await _text_then_photo(_adapter(monkeypatch, tmp_path))
    assert len(events) == 2
    assert events[0].text == "Is this a real study?" and events[0].media_urls == []
    assert len(events[1].media_urls) == 1 and events[1].media_urls[0].endswith(".jpg")
    assert events[1].text.startswith("[Telegram attachment 1:")


@pytest.mark.asyncio
async def test_another_senders_photo_is_its_own_turn(monkeypatch, tmp_path):
    events = await _text_then_photo(_adapter(monkeypatch, tmp_path), photo_user=2)
    assert events[0].text == "Is this a real study?"
    assert [event.user_id for event in events] == ["1", "2"]
    assert events[0].media_urls == []
    assert len(events[1].media_urls) == 1


@pytest.mark.asyncio
async def test_group_question_then_photo_is_two_turns(monkeypatch, tmp_path):
    events = await _text_then_photo(
        _adapter(monkeypatch, tmp_path, chat_type="group", chat_id="-100")
    )
    assert len(events) == 2
    assert events[0].text == "Is this a real study?" and events[0].media_urls == []
    assert len(events[1].media_urls) == 1


def _topic_mode_rig(tmp_path, monkeypatch):
    """Topic-mode DM over a real store with real topic recovery; dispatch stops at the session seam."""
    from gateway.session import build_session_key
    from tests.gateway.test_telegram_topic_mode import _make_runner

    db = storage_handle(tmp_path)
    db.routing.enable_topic_mode(chat_id="100", user_id="1")

    def bind(thread_id):
        seed_session(db, f"s-{thread_id}", "telegram", user_id="1")
        source = SessionSource(
            platform=Platform.TELEGRAM,
            chat_id="100",
            user_id="1",
            chat_type="dm",
            thread_id=thread_id,
        )
        db.routing.bind_topic(
            chat_id="100",
            thread_id=thread_id,
            user_id="1",
            session_key=build_session_key(source),
            session_id=f"s-{thread_id}",
        )

    adapter = _adapter(monkeypatch, tmp_path, chat_id="100")
    del (
        adapter.handle_message
    )  # real Telethon + base ingress, up to the session-processing seam
    adapter.set_message_handler(AsyncMock())
    adapter.set_topic_recovery_fn(
        _make_runner(session_db=db)._recover_telegram_topic_thread_id
    )
    adapter._get_dm_topic_info = lambda *_a: {}
    routed = []
    adapter._start_session_processing = lambda event, _key: (
        routed.append((event.text, event.source.thread_id, event.media_urls)) or True
    )
    return adapter, db, bind, routed


def _topic_text(text, thread=None, msg_id=1):
    msg = _text(text, msg_id=msg_id)
    msg.message_thread_id = thread
    return msg


def _topic_photo(thread=None, msg_id=2, album=None):
    msg = _photo(msg_id=msg_id)
    msg.message_thread_id = thread
    msg.grouped_id = album
    return msg


@pytest.mark.asyncio
async def test_photo_in_another_topic_does_not_hold_the_question(tmp_path, monkeypatch):
    """Same user, question in topic 10, photo in topic 20: two turns, each in its own topic."""
    adapter, db, bind, routed = _topic_mode_rig(tmp_path, monkeypatch)
    bind("10")
    try:
        await adapter._on_new_message(
            _update(_topic_text("Is this a real study?", thread=10))
        )
        await adapter._on_new_message(_update(_topic_photo(thread=20)))
        await async_wait_until(lambda: len(routed) == 2, timeout=5)
    finally:
        db.close()
    assert (
        routed[0][0] == "Is this a real study?"
        and routed[0][1] == "10"
        and routed[0][2] == []
    )
    assert routed[1][1] == "20" and len(routed[1][2]) == 1


# Fork: upstream test_stop_discards_recovered_root_media not ported — it drives the Bot API
# adapter's pending-photo buffers (_pending_photo_batches/_media_group_events), which the
# Telethon adapter has no equivalent of (albums arrive as one events.Album, dispatched
# straight into base handling; there is no buffer for /stop to discard).

@pytest.mark.asyncio
@pytest.mark.parametrize("album", [False, True], ids=["single", "album"])
async def test_recovered_question_keeps_its_topic_when_a_newer_topic_binds(
    tmp_path, monkeypatch, album
):
    """Topic-mode DM: the threadless question is recovered into topic 10. The photo is its
    own turn; sent after topic 20 binds newest, it routes to 20 — the question's
    topic is not rewritten by the later binding, and the photo does not inherit it."""
    adapter, db, bind, routed = _topic_mode_rig(tmp_path, monkeypatch)
    bind("10")
    try:
        await adapter._on_new_message(_update(_topic_text("Is this a real study?")))
        bind("20")
        photo = _topic_photo(album="album-1" if album else None)
        if album:
            await adapter._on_album(_make_album([photo]))
        else:
            await adapter._on_new_message(_update(photo))
        await async_wait_until(lambda: len(routed) == 2, timeout=5)
    finally:
        db.close()
    assert routed[0] == ("Is this a real study?", "10", [])
    assert routed[1][1] == "20" and len(routed[1][2]) == 1
    assert routed[1][0].startswith("[Telegram attachment 1:")


@pytest.mark.asyncio
async def test_two_question_photo_pairs_keep_their_own_topics(tmp_path, monkeypatch):
    """A second question+photo pair, with topic 20 bound newest between them, runs in
    topic 20: two turns already routed to different topics never merge."""
    adapter, db, bind, routed = _topic_mode_rig(tmp_path, monkeypatch)
    bind("10")
    try:
        for index, question in enumerate(("first-q", "second-q")):
            # Threadless: each turn recovers into the topic bound newest when it arrives.
            await adapter._on_new_message(
                _update(_topic_text(question, msg_id=1 + 2 * index))
            )
            await adapter._on_new_message(_update(_topic_photo(msg_id=2 + 2 * index)))
            if index == 0:
                bind("20")
        await async_wait_until(lambda: len(routed) == 4, timeout=5)
    finally:
        db.close()
    assert [thread for _text, thread, _media in routed] == ["10", "10", "20", "20"]
    assert routed[0][0] == "first-q" and routed[2][0] == "second-q"
    assert [len(media) for _text, _thread, media in routed] == [0, 1, 0, 1]
    assert all(
        text.startswith("[Telegram attachment 1:")
        for text, _thread, _media in routed[1::2]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("album", [None, "album-1"], ids=["single", "album"])
async def test_burst_across_the_first_topic_binding(tmp_path, monkeypatch, album):
    """Topic-mode DM before the user has any topic binding: photo 1 finds no topic and
    stays in the root session. The first topic turn then binds topic 10 and photo 2
    recovers into it. Two turns, not one — and an album sent before any binding is
    one turn in the root session, never re-routed into the first-bound topic."""
    adapter, db, bind, routed = _topic_mode_rig(tmp_path, monkeypatch)
    try:
        if album:
            photos = [
                _topic_photo(msg_id=1, album="album-1"),
                _topic_photo(msg_id=2, album="album-1"),
            ]
            await adapter._on_album(_make_album(photos))
            await async_wait_until(lambda: len(routed) == 1, timeout=5)
            assert routed[0][1] is None and len(routed[0][2]) == 2
            assert routed[0][0].startswith("[Telegram attachment 1:")
        else:
            await adapter._on_new_message(_update(_topic_photo(msg_id=1)))
            bind("10")  # the user's first topic turn records its binding
            await adapter._on_new_message(_update(_topic_photo(msg_id=2)))
            await async_wait_until(lambda: len(routed) == 2, timeout=5)
            assert routed[0][1] is None and len(routed[0][2]) == 1
            assert routed[1][1] == "10" and len(routed[1][2]) == 1
    finally:
        db.close()
