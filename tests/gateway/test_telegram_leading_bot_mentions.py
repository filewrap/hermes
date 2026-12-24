"""``exclusive_bot_mentions`` must only drop a message *addressed* to another bot.

A foreign bot handle that merely appears later in the text/caption talks *about* that bot and
must not silence this one (#136236): the gate reads a leading run of handles only. Our own
handle anywhere still wins, unless the opening command explicitly targets another bot. Cases
mirror the table in the issue, plus the entity-less raw-text fallback and the skip logging
the issue asks for.

Fork transport is Telethon/MTProto: these cases drive the real
``TelethonAdapter`` (``_explicit_bot_mentions_exclude_self`` /
``_group_triggered`` / ``_process_inbound_event``) with Telethon-shaped
messages and entities. The upstream version imported helpers from a
group-gating test module the fork never ported and drove Bot-API-shaped
message objects; rewritten Telethon-native. One deliberate fork
difference: a foreign ``/cmd@OtherBot`` in a code span is still dropped,
because the fork's inbound veto reads raw text, not entities (pinned by
test_telegram_command_botname.py).
"""

import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import types

from gateway.config import PlatformConfig
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter
from tests.gateway.test_telegram_command_botname import _telegram_entities

LOGGER = "plugins.platforms.telegram.telethon_adapter"


def _mention_entities(text, handles):
    entities = []
    for handle in handles:
        offset = text.index(handle)
        entities.append(types.MessageEntityMention(
            offset=len(text[:offset].encode("utf-16-le")) // 2,
            length=len(handle.encode("utf-16-le")) // 2))
    return entities


def _group_message(text, *, entities=None, caption=None, caption_entities=None):
    return SimpleNamespace(
        id=42,
        message_id=42,
        text=text,
        message=text,
        caption=caption,
        entities=entities or [],
        caption_entities=caption_entities or [],
        chat_id=-100,
        reply_to_msg_id=None,
    )


def _handles_in(text):
    return [f"@{m.group(1)}" for m in re.finditer(r"@([A-Za-z0-9_]{2,31})", text)]


def _mentioning(text):
    return _group_message(text, entities=_mention_entities(text, _handles_in(text)))


def _make_adapter(*, require_mention=True, exclusive_bot_mentions=True, **extra):
    adapter = TelethonAdapter(PlatformConfig(extra={
        "require_mention": require_mention,
        "exclusive_bot_mentions": exclusive_bot_mentions,
        "allowed_chats": ["-100"],
        **extra,
    }))
    adapter._bot_username = "hermes_bot"
    adapter._bot_id = 999
    adapter._bot_name = "Hermes"
    adapter._chat_settings = lambda source: {}
    adapter._guestbot_enabled = lambda: False
    return adapter


def _adapter():
    return _make_adapter()


async def _dispatch(text, *, adapter, entities):
    """Feed one group message through the real inbound path; return dispatched events."""
    source = SimpleNamespace(chat_id="-100", user_id="111", user_name="Alice",
                             chat_type="group", thread_id=None, is_bot=False)
    message = _group_message(text, entities=entities)
    event = SimpleNamespace(message=message, source=source)
    adapter._source = AsyncMock(return_value=source)
    adapter._authorized = lambda _source: True
    adapter._multiuser_home = lambda _source: None
    adapter._observe_telegram_message = lambda _source, _message: None
    adapter._cache_inbound_peer = AsyncMock()
    adapter._refresh_command_menu = AsyncMock()
    seen = []
    adapter.handle_message = AsyncMock(side_effect=lambda dispatched: seen.append(dispatched))
    await adapter._process_inbound_event(event, [message])
    return seen


@pytest.mark.parametrize("text", [
    "@OtherBot add a lead",
    "@BotA @OtherBot compare these",
    "@OtherBot: add a lead",
    "@alice @OtherBot do this",  # human handle first: the leading run keeps scanning
])
def test_leading_foreign_bot_handle_still_excludes(text):
    """A message whose head addresses other bots stays skipped (today's correct half)."""
    adapter = _adapter()

    assert adapter._explicit_bot_mentions_exclude_self(_mentioning(text)) is True


def test_leading_slash_command_for_other_bot_still_excludes():
    adapter = _adapter()
    text = "/status@OtherBot"
    message = _group_message(text, entities=[
        types.MessageEntityBotCommand(offset=0, length=len(text))])

    assert adapter._explicit_bot_mentions_exclude_self(message) is True


@pytest.mark.parametrize("text", [
    "Note: moved to @OtherBot, please confirm",
    "moved to @OtherBot",  # plain text, no entities: raw fallback must not silence us either
])
def test_passing_mention_no_longer_silences(text):
    """A foreign handle later in the message only talks about that bot (#136236)."""
    adapter = _adapter()
    assert adapter._explicit_bot_mentions_exclude_self(_mentioning(text)) is False

    plain = _group_message(text)  # Telegram sent no entities at all
    assert adapter._explicit_bot_mentions_exclude_self(plain) is False


def test_passing_mention_in_caption_no_longer_silences():
    adapter = _adapter()
    caption = "The roof that @OtherBot quoted"
    message = _group_message(
        None, caption=caption, caption_entities=_mention_entities(caption, ["@OtherBot"]))

    assert adapter._explicit_bot_mentions_exclude_self(message) is False


def test_plain_leading_foreign_handle_still_skips():
    """Entity-less fallback keeps skipping a message that opens with a foreign bot handle."""
    adapter = _adapter()
    message = _group_message("@OtherBot moved the wiki")  # no entities

    assert adapter._explicit_bot_mentions_exclude_self(message) is True


def test_own_handle_in_leading_run_wins():
    """``@OtherBot @hermes_bot compare`` addresses us too — process."""
    adapter = _adapter()
    text = "@OtherBot @hermes_bot compare"
    message = _group_message(text, entities=_mention_entities(text, ["@OtherBot", "@hermes_bot"]))

    assert adapter._explicit_bot_mentions_exclude_self(message) is False


def test_own_handle_later_in_message_still_wins():
    """Our own handle anywhere wins: a foreign leading run plus a later own mention
    is a collective address (``@OtherBot hey @hermes_bot``), not a foreign-only one."""
    adapter = _adapter()
    text = "@OtherBot hey @hermes_bot whatsup"
    message = _group_message(text, entities=_mention_entities(text, ["@OtherBot", "@hermes_bot"]))

    assert adapter._explicit_bot_mentions_exclude_self(message) is False


def test_code_span_handle_addresses_no_one():
    """With entities, a leading handle counts only where a mention entity starts."""
    adapter = _adapter()
    text = "`@OtherBot` add"
    message = _group_message(text, entities=[types.MessageEntityCode(offset=0, length=10)])

    assert adapter._explicit_bot_mentions_exclude_self(message) is False


def test_skip_is_logged_with_chat_message_and_handles(caplog):
    """A vanished message costs a long diagnosis — one INFO line per skip (#136236)."""
    adapter = _adapter()
    message = _mentioning("@OtherBot add a lead")
    message.id = 4242

    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert adapter._explicit_bot_mentions_exclude_self(message) is True

    record = next(r for r in caplog.records if "addressed to other bot" in r.getMessage())
    assert "-100" in record.getMessage() and "4242" in record.getMessage()
    assert "@otherbot" in record.getMessage()


@pytest.mark.asyncio
async def test_passing_mention_reaches_the_trigger_gate():
    """End to end (``require_mention`` off, so the exclusive gate is the only veto): the gate
    no longer swallows a message that only talks about another bot; a leading foreign handle
    still vetoes it there."""
    adapter = _make_adapter(require_mention=False)
    source = SimpleNamespace(chat_id="-100", user_id="111", chat_type="group", thread_id=None)

    passing = SimpleNamespace(message=_mentioning("Note: moved to @OtherBot, please confirm"))
    addressed = SimpleNamespace(message=_mentioning("@OtherBot add a lead"))

    assert await adapter._group_triggered(passing, source) is True
    assert await adapter._group_triggered(addressed, source) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "/model@OtherBot gpt-5 @hermes_bot",
    "/model@jarvis gpt-5 @hermes_bot",
    "@hermes_bot /queue@OtherBot ask @hermes_bot",
    "@hermes_bot- /model@jarvis gpt-5",
    "/model@" + "a" * 32 + " gpt-5 @hermes_bot",
    "/set-home@OtherBot @hermes_bot",
])
@pytest.mark.parametrize("with_entities", [True, False])
async def test_foreign_command_target_wins_over_our_mention(text, with_entities, caplog):
    adapter = _make_adapter(require_mention=False)
    rechecks = []
    adapter._schedule_bot_identity_recheck = lambda: rechecks.append(1)
    entities = _telegram_entities(text) if with_entities else []
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert await _dispatch(text, adapter=adapter, entities=entities) == []
    assert rechecks == [1]
    assert any("Skipping message 42 in chat -100: addressed to other bot(s)" in r.message
               for r in caplog.records)
    adapter.config.extra["exclusive_bot_mentions"] = False
    assert len(await _dispatch(text, adapter=adapter, entities=entities)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "/model@OtherBot! gpt-5",
    "@hermes_bot /model@OtherBot! gpt-5",
    "/help@OtherBot! @hermes_bot",
    "@hermes_bot /help@OtherBot! @hermes_bot",
    "@hermes_bot /help@OtherBot.",
])
async def test_foreign_command_entity_ends_before_punctuation(text, caplog):
    await test_foreign_command_target_wins_over_our_mention(text, True, caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize("text, dispatched", [
    ("/model@OtherBot gpt-5 @hermes_bot", 0),
    ("@hermes_bot /model@OtherBot gpt-5", 1),
])
async def test_code_span_command_target_addresses_no_one(text, dispatched):
    # A code-span /cmd@OtherBot addresses no one. Deliberate fork
    # difference from upstream for the leading form: the inbound
    # foreign-command veto reads raw text, not entities, so a leading
    # code-span command is still dropped (pinned by
    # test_telegram_command_botname.py); after our own mention it is prose.
    entities = _telegram_entities(text)
    command = next(e for e in entities if type(e).__name__ == "MessageEntityBotCommand")
    entities[entities.index(command)] = types.MessageEntityCode(
        offset=command.offset, length=command.length)
    assert len(await _dispatch(text, adapter=_adapter(), entities=entities)) == dispatched


@pytest.mark.asyncio
async def test_skip_logs_once_when_observe_is_on(caplog):
    """With observation on, the inbound and trigger gates both ask the exclusive
    check; one skip, one line."""
    adapter = _make_adapter(
        require_mention=True, observe_unmentioned_group_messages=True)
    text = "@OtherBot add a lead"
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert await _dispatch(text, adapter=adapter, entities=_telegram_entities(text)) == []
    assert len([r for r in caplog.records if "addressed to other bot" in r.getMessage()]) == 1
