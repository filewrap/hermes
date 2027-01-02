"""A group that became a supergroup: deliveries follow it, its conversation goes on, access rules do not move.

Telethon-native rewrite of upstream's migration tests: the pair is learned from the MTProto service
message (``messageActionChatMigrateTo`` in the old ``peerChat``) or the old chat's ``migrated_to``,
never from a claim in the new chat, and a scripted Telethon client stands in for the wire. The
gateway-lookalike e2e version only exercised the other transport and is not ported.
"""

import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import types

from approval import clarify_gateway
from gateway.config import ChannelOverride, GatewayConfig, Platform, PlatformConfig
from gateway.profile_routing import match_profile_route, parse_profile_routes
from gateway.run import GatewayRunner, _get_channel_override
from gateway.session import SessionSource, build_session_key
from gateway.telegram_identity import conversation_key, message_chat, migrated_chats
import gateway.telegram_identity as identity
from plugins.platforms.telegram.telegram_chat_migration import (
    delivery_chat_id, learn_chat_migration, learn_from_chat, learn_from_service_message,
    moved_message_id, sent_message_id, stale_message_refusal)
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter

# Raw ids as Telegram states them; marked ids as the fork carries them.
RAW_OLD, RAW_NEW = 4012345678, 2012345678
OLD, NEW, STRANGER = -4012345678, -1002012345678, -1002099999999


@pytest.fixture(autouse=True)
def _isolated_migrations(tmp_path, monkeypatch):
    monkeypatch.setattr(identity, "_path", lambda: tmp_path / "telegram_chat_migrations.json")


def _service_message():
    return SimpleNamespace(
        action=types.MessageActionChatMigrateTo(channel_id=RAW_NEW),
        peer_id=types.PeerChat(chat_id=RAW_OLD), chat_id=OLD, id=7)


def _learn():
    assert learn_from_service_message(_service_message()) == (OLD, NEW)


def test_learned_from_service_message_in_old_chat_only():
    _learn()
    assert migrated_chats() == {str(OLD): NEW}
    assert delivery_chat_id(str(OLD)) == str(NEW)
    assert delivery_chat_id(str(NEW)) == str(NEW)
    assert delivery_chat_id("12345") == "12345"  # a private chat never follows


def test_claim_in_new_chat_teaches_nothing():
    claim = SimpleNamespace(
        action=types.MessageActionChannelMigrateFrom(title="Team", chat_id=RAW_OLD),
        peer_id=types.PeerChannel(channel_id=RAW_NEW), chat_id=NEW, id=1)
    assert learn_chat_migration(SimpleNamespace(message=claim)) is None
    assert migrated_chats() == {}


def test_learned_from_old_chat_entity():
    chat = SimpleNamespace(id=RAW_OLD, migrated_to=types.InputChannel(channel_id=RAW_NEW, access_hash=9))
    assert learn_from_chat(chat) == (OLD, NEW)
    assert learn_from_chat(SimpleNamespace(id=RAW_OLD, migrated_to=None)) is None


def test_a_move_changes_no_access_rule_or_setting(monkeypatch):
    """One bot learns of the move; what every profile's settings admit stays what the user wrote."""
    _learn()
    monkeypatch.setenv("TELEGRAM_GROUP_ALLOWED_CHATS", str(OLD))
    config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(
        channel_overrides={str(OLD): ChannelOverride(model="group/model")})})
    routes = parse_profile_routes([{"platform": "telegram", "chat_id": OLD, "profile": "work"}])
    runner = GatewayRunner.__new__(GatewayRunner)
    for chat_id, applies in ((str(OLD), True), (str(NEW), False)):
        source = SessionSource(platform=Platform.TELEGRAM, chat_id=chat_id, chat_type="group", user_id="5")
        assert runner._chat_scoped_grant(source, None, True, False) is applies
        assert (match_profile_route(routes, "telegram", chat_id=chat_id) is not None) is applies
        assert (_get_channel_override(config, Platform.TELEGRAM, chat_id) is not None) is applies


def test_each_conversation_goes_on_where_it_already_runs():
    """Alice was answered in the new chat before Hermes knew it was the old one; Bob was not."""
    _learn()

    def key(user, chat_id=NEW):
        source = SessionSource(platform=Platform.TELEGRAM, chat_id=str(chat_id), chat_type="group", user_id=user)
        return conversation_key(source, {build_session_key(replace(source, chat_id=str(NEW), user_id="alice"))},
                                build_session_key)

    assert str(NEW) in key("alice") and key("bob") == key("bob", OLD)
    assert str(STRANGER) in key("bob", STRANGER)
    # Alice's turn in the old conversation asks her something: what she types next is the answer.
    clarify_gateway.register("q1", key("alice", OLD), "Which one?", None)
    try:
        assert key("alice") == key("alice", OLD)
    finally:
        clarify_gateway.clear_session(key("alice", OLD))
    assert str(NEW) in key("alice")


def test_resume_knows_the_chat_by_both_ids():
    _learn()
    old, new, other = (SessionSource(platform=Platform.TELEGRAM, chat_id=str(c), chat_type="group", user_id="5")
                       for c in (OLD, NEW, STRANGER))
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig()
    assert runner._same_origin_chat(new, old) and not runner._same_origin_chat(other, old)


def test_sent_message_id_is_tied_to_the_chat_it_landed_in():
    _learn()
    sent = SimpleNamespace(id=42, chat_id=NEW, peer_id=types.PeerChannel(channel_id=RAW_NEW))
    tied = sent_message_id(sent)
    assert tied == "42" and message_chat(str(OLD), tied) == str(NEW)
    # str() copies keep the chat; a plain id addressed to the old chat is never followed.
    assert message_chat(str(OLD), str(tied)) == str(NEW)
    assert message_chat(str(OLD), "42") == str(OLD)
    assert stale_message_refusal(str(OLD), "42") == {"raw_response": {"chat_moved": True}}
    assert stale_message_refusal(str(OLD), tied) == {}
    assert moved_message_id("42", str(OLD)) == "42"


def _adapter():
    adapter = TelethonAdapter(PlatformConfig(enabled=True, extra={}))
    adapter._client = SimpleNamespace(
        delete_messages=AsyncMock(return_value=True),
        get_input_entity=AsyncMock(side_effect=lambda target: target),
    )
    return adapter


@pytest.mark.asyncio
async def test_send_to_old_id_lands_in_new_chat_without_the_quote(monkeypatch):
    _learn()
    adapter = _adapter()
    peers, anchors = [], []

    async def _peer(chat_id):
        peers.append(str(chat_id))
        return chat_id

    monkeypatch.setattr(adapter, "_input_peer_for", _peer)
    monkeypatch.setattr(adapter, "_rich_files_for_part",
                        AsyncMock(side_effect=lambda part, metadata, peer: (part, None)))
    monkeypatch.setattr(adapter, "_send_part",
                        AsyncMock(return_value=(SimpleNamespace(id=42), SimpleNamespace(random_id=1))))
    monkeypatch.setattr(adapter, "_sent_message_id", lambda response=None, **kw: "42")
    monkeypatch.setattr(
        "plugins.platforms.telegram.threaded_replies.threaded_reply_target",
        lambda adapter_, chat_id, reply_id, metadata, task_chain: anchors.append(reply_id) or (False, None, reply_id))

    result = await adapter.send(str(OLD), "answer", reply_to="7", metadata={})

    assert result.success
    assert peers == [str(NEW)]  # delivery followed the group
    assert anchors == [None]  # the quote stayed in the old chat
    assert message_chat(str(OLD), result.message_id) == str(NEW)


@pytest.mark.asyncio
async def test_message_id_is_only_used_in_the_chat_it_came_from(monkeypatch):
    """The new chat has another member's post under the number of our old message."""
    _learn()
    adapter = _adapter()
    edited = []
    monkeypatch.setattr(adapter, "_input_peer_for", AsyncMock(side_effect=lambda chat_id: chat_id))
    monkeypatch.setattr(adapter, "_request_with_bounded_retry",
                        AsyncMock(side_effect=lambda request: edited.append(request)))

    # Plain id + old chat: refused as chat_moved, nothing on the wire touches the new chat's post.
    refused = await adapter.edit_message(str(OLD), "42", "changed", finalize=True)
    assert not refused.success and refused.raw_response == {"chat_moved": True}
    assert not await adapter.delete_message(str(OLD), "42")
    adapter._client.delete_messages.assert_not_awaited()
    assert not await adapter.send_reaction(str(OLD), "42", "👍")
    assert edited == []

    # The tied id of a message that landed in the new chat edits/deletes there, even named via old.
    tied = moved_message_id("42", str(NEW))
    assert (await adapter.edit_message(str(OLD), str(tied), "done", finalize=True)).success
    assert edited and str(edited[0].peer) == str(NEW)
    assert await adapter.delete_message(str(OLD), str(tied))
    adapter._client.delete_messages.assert_awaited_once_with(str(NEW), [42])


@pytest.mark.asyncio
async def test_raw_service_message_teaches_the_adapter():
    adapter = _adapter()
    await adapter._on_topic_created_raw(SimpleNamespace(message=_service_message()))
    assert migrated_chats() == {str(OLD): NEW}


@pytest.mark.asyncio
async def test_inbound_lane_waits_for_both_ids(monkeypatch):
    """A message under the new id cannot overtake one still processing under the old id."""
    import asyncio
    _learn()
    adapter = _adapter()
    order = []

    async def _process(event, messages):
        order.append(("start", event.chat_id))
        await asyncio.sleep(0.05 if event.chat_id == str(OLD) else 0)
        order.append(("done", event.chat_id))

    monkeypatch.setattr(adapter, "_process_inbound_event", _process)
    await asyncio.gather(
        adapter._process_inbound_serialized(SimpleNamespace(chat_id=str(OLD)), []),
        adapter._process_inbound_serialized(SimpleNamespace(chat_id=str(NEW)), []),
    )
    assert order == [("start", str(OLD)), ("done", str(OLD)), ("start", str(NEW)), ("done", str(NEW))]


def test_forwarded_media_is_marked_from_fwd_from():
    from plugins.platforms.telegram.telegram_media_group import forwarded_media_origin, is_forwarded
    forwarded = SimpleNamespace(photo=object(), fwd_from=SimpleNamespace())
    own = SimpleNamespace(photo=object(), fwd_from=None)
    assert is_forwarded(forwarded) and not is_forwarded(own)
    assert forwarded_media_origin([forwarded], ["/tmp/a.jpg"]) == {"/tmp/a.jpg": "forwarded"}
    assert forwarded_media_origin([forwarded, own], ["/tmp/a.jpg", "/tmp/b.jpg"]) == {}


def test_two_processes_saving_different_groups_keep_both(tmp_path, monkeypatch):
    # Subprocesses cannot see the monkeypatched path: point them at the same file via HERMES_HOME.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    code = ("import sys; from gateway.telegram_identity import remember_migration\n"
            "print('ready', flush=True); sys.stdin.readline()\n"
            "for n in range(40): remember_migration(-int(sys.argv[1]) - n, -1002000000000 - int(sys.argv[1]) - n)")
    procs = [subprocess.Popen([sys.executable, "-c", code, start], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) for start in ("1000", "2000")]
    for proc in procs:
        assert proc.stdout.readline() == "ready\n"
    for proc in procs:
        proc.stdin.write("go\n")
        proc.stdin.flush()
    for proc in procs:
        proc.communicate()
    monkeypatch.undo()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert len(migrated_chats()) == 80
