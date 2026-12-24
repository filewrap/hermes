"""A tap on an expired Telegram card must not die on the answer it can no longer deliver.

Telegram refuses ``SetBotCallbackAnswer`` once the query is older than its
window (MTProto ``QUERY_ID_INVALID``, Telethon ``QueryIdInvalidError``).
Every button handler awaited that call unguarded, so the raise escaped,
whatever the handler had left to do never ran, and the tap produced no
feedback at all (#141587).

Fork transport is Telethon/MTProto, so these cases drive the real
``TelethonAdapter`` with a callback event whose ``answer()`` refuses the
way Telegram does after the card has been sitting in the chat. The
upstream Bot-API-shaped version of this file (a bad-request stand-in,
``adapter._bot.send_message``, a choice picker the fork does not have)
was rewritten Telethon-native: the classifier deliberately narrows to
``QueryIdInvalidError`` when Telethon is present, expired-menu notes go
through the adapter's normal ``send``, and the second expired menu is
the sessions listing pager. Fork picker design also keeps the card live
after a switch (state stays, current model updates) instead of clearing
the picker.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.errors.rpcerrorlist import QueryIdInvalidError

from gateway.config import PlatformConfig
from plugins.platforms.telegram.callback_answer import answer_callback, is_stale_query_error
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter


def _stale_error() -> QueryIdInvalidError:
    return QueryIdInvalidError(request=None)


class _RefusingEvent:
    """Telethon ``CallbackQuery`` event stand-in whose ``answer()`` Telegram refuses."""

    def __init__(self, error=None, *, chat_id=12345, thread_id=None):
        self.data = b"mp:999:select:0"
        self.chat_id = chat_id
        self.message_id = 42
        self.message = SimpleNamespace(
            id=42,
            chat_id=chat_id,
            reply_to=SimpleNamespace(
                reply_to_top_id=thread_id, forum_topic=True,
                reply_to_msg_id=thread_id) if thread_id else None,
        )
        self._error = error if error is not None else _stale_error()

    async def answer(self, text=None, **kwargs):
        raise self._error


def _adapter() -> TelethonAdapter:
    adapter = TelethonAdapter(PlatformConfig(enabled=True, extra={}))
    adapter.send = AsyncMock()
    return adapter


def _picker_state() -> dict:
    return {
        "user_id": "1",
        "chat_id": "12345",
        "thread_id": None,
        "message_id": "42",
        "providers": [{"slug": "acme", "name": "Acme", "models": ["acme/big"]}],
        "model_list": ["acme/big"],
        "current_model": "acme/small",
        "current_provider": "acme",
        "selected_provider": "acme",
        "selected_provider_name": "Acme",
        "session_key": "s",
        "created_at": 0,
        "on_model_selected": AsyncMock(return_value="Switched.\n> acme/big · acme"),
    }


def _wire_picker(adapter, state):
    adapter._model_picker_state[7] = state
    source = SimpleNamespace(user_id="1", chat_id="12345", thread_id=None)
    adapter._source = AsyncMock(return_value=source)
    adapter._authorized = lambda _source: True
    adapter._mtproto_rich_request = AsyncMock()
    adapter._peer_for = lambda chat_id: chat_id
    adapter._prune_model_picker_state = lambda: None
    return source


class TestExpiredCallbackAnswer:
    @pytest.mark.asyncio
    async def test_stale_tap_on_an_expired_picker_is_not_raised_and_tells_the_user(self):
        adapter = _adapter()

        await adapter._handle_model_picker_callback(_RefusingEvent(), "mp:999:select:0")

        notes = adapter.send.await_args_list
        assert len(notes) == 1
        assert notes[0].args[0] == "12345"
        assert notes[0].kwargs.get("metadata") is None
        assert "/model" in notes[0].args[1]

    @pytest.mark.asyncio
    async def test_stale_tap_in_a_forum_topic_posts_the_note_in_that_topic(self):
        adapter = _adapter()

        await adapter._handle_model_picker_callback(
            _RefusingEvent(thread_id=77), "mp:999:select:0")

        notes = adapter.send.await_args_list
        assert len(notes) == 1
        assert notes[0].kwargs["metadata"] == {"thread_id": "77"}

    @pytest.mark.asyncio
    async def test_stale_tap_on_an_expired_listing_also_answers_in_the_chat(self):
        # The fork has no choice picker; the sessions listing pager is the
        # other expired-menu surface that answers via answer_or_note.
        adapter = _adapter()
        adapter.gateway_runner = SimpleNamespace(
            render_sessions_listing_page=lambda token, page: None)

        await adapter._handle_sessions_page_callback(
            _RefusingEvent(), SimpleNamespace(chat_id="12345"),
            "hm:sessions:page:tok:1")

        notes = adapter.send.await_args_list
        assert len(notes) == 1
        assert "/sessions" in notes[0].args[1]

    @pytest.mark.asyncio
    async def test_stale_answer_on_a_model_switch_still_switches_and_edits_the_picker(self):
        adapter = _adapter()
        state = _picker_state()
        _wire_picker(adapter, state)

        await adapter._handle_model_picker_callback(_RefusingEvent(), "mp:7:select:0")

        state["on_model_selected"].assert_awaited_once()
        # Fork design: the card stays live with the new model current.
        assert state["current_model"] == "acme/big"
        assert adapter._mtproto_rich_request.await_count >= 1, \
            "the switch result must still replace the card"

    @pytest.mark.asyncio
    async def test_other_answer_errors_still_raise(self):
        adapter = _adapter()
        state = _picker_state()
        _wire_picker(adapter, state)
        event = _RefusingEvent(RuntimeError("message to edit not found"))

        with pytest.raises(RuntimeError, match="message to edit not found"):
            await adapter._handle_model_picker_callback(event, "mp:7:select:0")

    @pytest.mark.asyncio
    async def test_answer_callback_reports_whether_the_answer_landed(self):
        class Event:
            def __init__(self, error=None):
                self.error = error
                self.answered = []

            async def answer(self, text=None, **kwargs):
                if self.error:
                    raise self.error
                self.answered.append(text)

        assert await answer_callback(Event(), "hi") is True
        assert await answer_callback(Event(_stale_error()), "hi") is False


class TestStaleQueryDetection:
    def test_matches_the_error_telegram_uses_for_an_expired_query(self):
        assert is_stale_query_error(_stale_error())

    def test_does_not_match_unrelated_errors(self):
        # Deliberate fork narrowing: wording alone is not enough when
        # Telethon is present — only QueryIdInvalidError counts, so an
        # unrelated failure carrying similar text still fails loudly.
        assert not is_stale_query_error(
            RuntimeError("Query is too old and response timeout expired"))
        assert not is_stale_query_error(RuntimeError("boom"))
