"""A slash-command confirmation or a clarify question in a shared chat answers to its requester.

With ``approvals.approvers`` narrowed (the same opt-in as exec approvals), another member's tap on
the prompt gets "Only <requester> can answer this approval." and the prompt stays pending; the
requester's own tap resolves it.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from tests.gateway.test_approval_requester_binding import write_approvers

SESSION = "agent:main:telegram:group:-100:9"


def _raise_as_alice(kind):
    """Register the prompt inside Alice's turn, as the gateway does; returns a 'was it answered' probe."""
    from gateway.session_context import clear_session_vars, set_session_vars
    from approval import clarify_gateway, slash_confirm

    ran = []

    async def handler(choice):
        ran.append(choice)
        return "done"

    tokens = set_session_vars(platform="telegram", user_id="alice", user_name="Alice", chat_type="group",
                              session_key=SESSION)
    try:
        if kind == "slash_confirm":
            slash_confirm.register(SESSION, "cf1", "reload-mcp", handler)
            return lambda: bool(ran)
        entry = clarify_gateway.register("cl1", SESSION, "Which one?", ["red", "blue"])
        return lambda: entry.event.is_set() or entry.awaiting_text
    finally:
        clear_session_vars(tokens)


@pytest.fixture(autouse=True)
def _clean():
    from approval import clarify_gateway, slash_confirm

    write_approvers([])
    yield
    slash_confirm.clear(SESSION)
    clarify_gateway.clear_session(SESSION)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["slash_confirm", "clarify"])
@pytest.mark.parametrize(("clicker", "answered"), [("bob", False), ("alice", True)])
async def test_relay_prompt_answer_bound_to_requester(kind, clicker, answered, monkeypatch):
    import gateway.run as gateway_run
    from gateway.config import GatewayConfig
    from gateway.relay.adapter import RelayAdapter
    from tests.gateway.relay.stub_connector import StubConnector
    from tests.gateway.relay.test_relay_interactive import make_desc

    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: SimpleNamespace(
        config=GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True)})))
    was_answered = _raise_as_alice(kind)
    stub = StubConnector(make_desc())
    adapter = RelayAdapter(PlatformConfig(), make_desc(), transport=stub)
    if kind == "slash_confirm":
        await adapter.send_slash_confirm("c1", "Confirm", "reload?", SESSION, "cf1")
        option = "always"
    else:
        await adapter.send_clarify("c1", "Which one?", ["red", "blue"], "cl1", SESSION)
        option = "c0"
    press = MessageEvent(text=f"/{option}", message_type=MessageType.COMMAND, source=SessionSource(
        platform=Platform.TELEGRAM, chat_id="c1", chat_type="group", user_id=clicker),
        prompt_response={"prompt_id": stub.sent[-1]["prompt_id"], "option_id": option})

    assert await adapter._consume_prompt_response(press) is True
    assert was_answered() is answered


class _FakeTelegramClient:
    """Minimal MTProto client double: a send succeeds and reports message id 101."""

    async def __call__(self, request):
        return SimpleNamespace(id=101)


class _CallbackQueryEvent:
    """A fake Telethon CallbackQuery event for a group member tapping a card."""

    def __init__(self, tapper, data):
        self.data = data
        self.chat_id = -100
        self.sender_id = tapper
        self.sender = SimpleNamespace(id=tapper, first_name=tapper.title(), bot=False)
        self.chat = SimpleNamespace(id=-100, title="Group", megagroup=True)
        # message_id 101 matches the id _FakeTelegramClient reports for the card.
        self.message_id = 101
        self.message = SimpleNamespace(id=101, chat_id=-100, reply_to=None)
        self.answer = AsyncMock()


@pytest.mark.asyncio
@pytest.mark.parametrize(("tapper", "answered"), [("bob", False), ("alice", True)])
async def test_telegram_prompt_tap_bound_to_requester(tapper, answered):
    """Telethon-native slash-confirm binding: only the requester (or a listed approver /
    chat admin) may tap the confirm card; another member's tap is refused and the prompt
    stays pending for the requester.

    The fork has no ``cl:`` callback path — a clarify question is answered by poll votes
    or a typed reply, and its requester binding is covered by
    tests/plugins/platforms/telegram/test_clarify_poll.py (another user's vote is ignored,
    the respondent's vote resolves). Only the slash-confirm kind is exercised here, through
    the requester check in ``TelethonAdapter._handle_slash_confirm_callback``.
    """
    from gateway.config import PlatformConfig
    from plugins.platforms.telegram.telethon_adapter import TelethonAdapter

    was_answered = _raise_as_alice("slash_confirm")
    adapter = TelethonAdapter(PlatformConfig(enabled=True, token="test-token"))
    adapter.set_authorization_check(lambda *_a, **_k: True)
    adapter._client = _FakeTelegramClient()
    await adapter.send_slash_confirm("-100", "Confirm", "reload?", SESSION, "cf1")
    await adapter._on_callback_query(_CallbackQueryEvent(tapper, "sc:always:cf1"))
    assert was_answered() is answered


@pytest.mark.asyncio
async def test_poll_clarify_text_reply_must_reply_to_the_poll():
    """A poll-delivered clarify is answered by a text reply TO the poll message:
    the intended user's bare message is their own message, not the answer."""
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from approval import clarify_gateway

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True)})
    runner._delivery_adapter_for = lambda _source: None
    runner._pending_event_audio_paths = lambda _event: []
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="-100", chat_type="group", user_id="alice")

    async def _reply(text, reply_to):
        return await runner._hm_clarify_reply(
            MessageEvent(text=text, message_type=MessageType.TEXT, source=source,
                         reply_to_message_id=reply_to),
            source, SESSION)

    # A reply to the poll message with the option number counts exactly like a vote.
    _raise_as_alice("clarify")
    clarify_gateway.register_clarify_poll("cl1", 777, 555, "-100")
    entry = clarify_gateway.get_pending("cl1")
    assert await _reply("1", "555") == ""
    assert entry.event.is_set() and entry.response == "red"
    clarify_gateway.clear_session(SESSION)

    # The same text as a bare message does not answer: the clarify stays pending.
    _raise_as_alice("clarify")
    clarify_gateway.register_clarify_poll("cl1", 777, 555, "-100")
    assert await _reply("1", None) is None
    assert clarify_gateway.get_pending("cl1") is not None
    assert clarify_gateway.get_clarify_poll("cl1") is not None
    clarify_gateway.clear_session(SESSION)

    # A reply to some other message does not answer either.
    _raise_as_alice("clarify")
    clarify_gateway.register_clarify_poll("cl1", 777, 555, "-100")
    assert await _reply("1", "999") is None
    assert clarify_gateway.get_pending("cl1") is not None


@pytest.mark.asyncio
async def test_voice_reply_settles_only_the_clarify_it_was_checked_against():
    """Alice's question expires while her voice note transcribes and Bob's turn asks its own: her
    transcript is her own message, never the answer to Bob's question."""
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.session_context import clear_session_vars, set_session_vars
    from approval import clarify_gateway

    _raise_as_alice("clarify")
    asked = []

    async def transcribe(_event):
        clarify_gateway.clear_session(SESSION)  # Alice's question timed out
        tokens = set_session_vars(platform="telegram", user_id="bob", user_name="Bob", chat_type="group",
                                  session_key=SESSION)
        try:
            asked.append(clarify_gateway.register("cl2", SESSION, "Bob's question?", None))
        finally:
            clear_session_vars(tokens)
        return "alice says yes"

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True)})
    runner._delivery_adapter_for = lambda _source: None
    runner._pending_event_audio_paths = lambda _event: ["voice.ogg"]
    runner._prepare_clarify_reply_text = transcribe
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="-100", chat_type="group", user_id="alice")

    assert await runner._hm_clarify_reply(MessageEvent(text="", source=source), source, SESSION) is None
    assert not asked[0].event.is_set() and clarify_gateway.get_pending("cl2") is asked[0]
