"""Observed-group attribution must not drop a typed clarify answer (upstream 2026-12-16).

``dataclasses.replace`` builds a fresh event without the adapter-private
``__dict__`` attributes (``_telegram_typed_text`` / the voice-reply twin), so a
typed reply to a voice note in an observed group lost the text that answers a
pending clarify. The fork's live copy is
``telegram_event_context.apply_group_observe_attribution``.
"""

from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from plugins.platforms.telegram.telegram_event_context import apply_group_observe_attribution
from plugins.platforms.telegram.telegram_media_fetch import TYPED_ATTR, VOICE_TYPED_ATTR


def _event(text):
    source = SessionSource(
        platform=Platform.TELEGRAM, chat_id="-100", chat_type="group",
        user_id="2", user_name="Alice")
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source,
                        user_id="2", user_name="Alice")


def _apply(event):
    return apply_group_observe_attribution(
        event, observe_enabled=True, allowed_chats={"-100"},
        bot_username="hermes_bot", bot_id="9")


def test_typed_voice_reply_answer_survives_observe_attribution():
    event = _event("2\n[Replied-to voice 'voice.ogg' saved at: cache/audio/voice.ogg]")
    event.__dict__[TYPED_ATTR] = "2"
    event.__dict__[VOICE_TYPED_ATTR] = "2"
    attributed = _apply(event)
    assert attributed.__dict__.get(VOICE_TYPED_ATTR) == "2"
    assert attributed.__dict__.get(TYPED_ATTR) == "2"
    assert "Alice" in attributed.text and "saved at:" in attributed.text


def test_plain_chunk_records_its_typed_text_before_attribution():
    attributed = _apply(_event("please"))
    assert attributed.__dict__.get(TYPED_ATTR) == "please"
    assert attributed.text.startswith("[Alice|2]")
