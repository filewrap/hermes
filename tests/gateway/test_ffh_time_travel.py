"""/ffh time-travel sessions (V3 item 9): fork-from-here + reply addressing.

Drives the REAL ffh dispatch/routing against a REAL SessionStore (SQLite in
the test HERMES_HOME). The contract: replying with /ffh forks from that exact
message in the same chat; main and fork live side by side; a reply addresses
its session by saved message id (both sides); plain DM follows the active
pointer, plain group stays on main; a deleted fork's quoted pair joins the
active session; deleting the parent leaves the fork standing.
"""

from __future__ import annotations

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.ffh import load_state
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource, SessionStore
from tests.fixtures.storage_read import session_row, transcript_rows
from tests.fixtures.storage_seed import seed_messages


@pytest.fixture()
def store(tmp_path):
    store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    yield store
    store.close_all_db_handles()


def _runner(store):
    from gateway.run import GatewayRunner

    class _Runner(GatewayRunner):
        persistence = None  # the session store's storage interface handle, set below

    runner = object.__new__(_Runner)
    runner.adapters = {}
    runner._profile_adapters = {}
    runner.config = {}
    runner._background_tasks = set()
    runner.session_store = store
    runner.persistence = store.persistence
    return runner


def _dm_source():
    return SessionSource(platform=Platform.TELEGRAM, chat_id="c1", chat_type="dm",
                         user_id="u1", user_name="owner")


def _group_source():
    return SessionSource(platform=Platform.TELEGRAM, chat_id="g1", chat_type="group",
                         user_id="u1", user_name="owner")


def _seed_main(store, source):
    """Three turns; platform ids 101..106 (odd = owner, even = Hermes)."""
    entry = store.get_or_create_session(source)
    rows = []
    for turn in (1, 2, 3):
        rows.append({"role": "user", "content": f"question {turn}",
                     "platform_message_id": str(100 + turn * 2 - 1)})
        rows.append({"role": "assistant", "content": f"answer {turn}",
                     "platform_message_id": str(100 + turn * 2)})
    seed_messages(store.persistence, entry.session_id, *rows)
    return entry


def _event(text, source, *, message_id="900", reply_to=None, reply_text=None):
    return MessageEvent(
        text=text, message_type=MessageType.COMMAND if text.startswith("/") else MessageType.TEXT,
        source=source, user_id=source.user_id, message_id=message_id,
        reply_to_message_id=reply_to, reply_to_text=reply_text)


async def _fork(runner, source, reply_to="104", prompt="try again differently"):
    event = _event(f"/ffh {prompt}", source, message_id="901", reply_to=reply_to)
    handled, result = await runner._ffh_dispatch(
        event, source, runner._session_key_for_source(source))
    return event, handled, result


@pytest.mark.asyncio
async def test_ffh_forks_from_exact_message_and_runs_prompt_in_fork(store):
    source = _dm_source()
    main = _seed_main(store, source)
    runner = _runner(store)

    event, handled, _result = await _fork(runner, source, reply_to="104")

    # Prompt falls through to a turn; the chat binding is now the fork.
    assert handled is False
    assert event.text == "try again differently"
    fork_id = store.get_or_create_session(source).session_id
    assert fork_id != main.session_id
    # Copied through answer 2 (the replied message), not answer 3.
    assert [m["content"] for m in transcript_rows(store.persistence, fork_id)] == [
        "question 1", "answer 1", "question 2", "answer 2"]
    # Copied rows carry no platform id: originals keep addressing main.
    assert all(not m.get("platform_message_id")
               for m in transcript_rows(store.persistence, fork_id))
    row = session_row(store.persistence, fork_id)
    assert row["parent_session_id"] == main.session_id
    assert row["chat_id"] == "c1"
    state = load_state(store.persistence, source)
    assert state["main"] == main.session_id
    assert state["active"] == fork_id
    assert state["forks"][fork_id] == {"parent": main.session_id, "label": "2.1"}
    assert state["addresses"]["901"] == fork_id


@pytest.mark.asyncio
async def test_ffh_on_user_message_reasks_in_fork(store):
    source = _dm_source()
    main = _seed_main(store, source)
    runner = _runner(store)

    event, handled, _ = await _fork(runner, source, reply_to="105", prompt="")

    assert handled is False
    assert event.text == "question 3"
    fork_id = store.get_or_create_session(source).session_id
    assert [m["content"] for m in transcript_rows(store.persistence, fork_id)] == [
        "question 1", "answer 1", "question 2", "answer 2"]


@pytest.mark.asyncio
async def test_ffh_without_reply_or_unknown_message_refuses_cleanly(store):
    source = _dm_source()
    main = _seed_main(store, source)
    runner = _runner(store)
    key = runner._session_key_for_source(source)

    handled, result = await runner._ffh_dispatch(_event("/ffh hi", source), source, key)
    assert handled is True and "Reply to the message" in result
    handled, result = await runner._ffh_dispatch(
        _event("/ffh hi", source, reply_to="424242"), source, key)
    assert handled is True and "not part of a session" in result
    assert store.get_or_create_session(source).session_id == main.session_id


@pytest.mark.asyncio
async def test_reply_addresses_main_and_fork_both_sides(store):
    source = _dm_source()
    main = _seed_main(store, source)
    runner = _runner(store)
    await _fork(runner, source, reply_to="104")
    fork_id = store.get_or_create_session(source).session_id
    key = runner._session_key_for_source(source)

    # Hermes' fork answer is sent as message 950; the owner's fork message 951.
    seed_messages(store.persistence, fork_id,
                  {"role": "assistant", "content": "fork answer"})
    await runner._ffh_record_outbound(_event("x", source), key, ["950"])
    assert store.persistence.messages.has_platform_message_id(fork_id, "950")

    # Reply to a main Hermes message -> main.
    await runner._ffh_route_inbound(
        _event("back to main", source, message_id="960", reply_to="106"), source, key)
    assert store.get_or_create_session(source).session_id == main.session_id
    # Reply to the fork Hermes message -> fork.
    await runner._ffh_route_inbound(
        _event("fork again", source, message_id="961", reply_to="950"), source, key)
    assert store.get_or_create_session(source).session_id == fork_id
    # Reply to an owner main message -> main (inbound ids persisted already).
    await runner._ffh_route_inbound(
        _event("main again", source, message_id="962", reply_to="101"), source, key)
    assert store.get_or_create_session(source).session_id == main.session_id
    state = load_state(store.persistence, source)
    assert state["active"] == main.session_id
    assert state["addresses"]["960"] == main.session_id
    assert state["addresses"]["961"] == fork_id


@pytest.mark.asyncio
async def test_plain_dm_follows_active_plain_group_stays_main(store):
    dm = _dm_source()
    main = _seed_main(store, dm)
    runner = _runner(store)
    await _fork(runner, dm, reply_to="104")
    fork_id = store.get_or_create_session(dm).session_id
    key = runner._session_key_for_source(dm)

    # Plain DM stays on the active fork; switch to main, plain DM follows.
    await runner._ffh_route_inbound(_event("plain", dm, message_id="970"), dm, key)
    assert store.get_or_create_session(dm).session_id == fork_id
    handled, _ = await runner._ffh_dispatch(
        _event(f"/ffh switch {main.session_id}", dm, message_id="971"), dm, key)
    assert handled is True
    await runner._ffh_route_inbound(_event("plain", dm, message_id="972"), dm, key)
    assert store.get_or_create_session(dm).session_id == main.session_id

    group = _group_source()
    gmain = _seed_main(store, group)
    gkey = runner._session_key_for_source(group)
    await _fork(runner, group, reply_to="104")
    gfork = store.get_or_create_session(group).session_id
    assert gfork != gmain.session_id
    # Plain group message returns to main even though the fork is active.
    await runner._ffh_route_inbound(_event("plain", group, message_id="973"), group, gkey)
    assert store.get_or_create_session(group).session_id == gmain.session_id
    # A reply to the fork's /ffh message reaches the fork in the group too.
    await runner._ffh_route_inbound(
        _event("to fork", group, message_id="974", reply_to="901"), group, gkey)
    assert store.get_or_create_session(group).session_id == gfork


@pytest.mark.asyncio
async def test_fork_of_fork_chains_lineage_label(store):
    source = _dm_source()
    main = _seed_main(store, source)
    runner = _runner(store)
    await _fork(runner, source, reply_to="104")
    fork_id = store.get_or_create_session(source).session_id
    seed_messages(store.persistence, fork_id,
                  {"role": "user", "content": "fork question", "platform_message_id": "951"},
                  {"role": "assistant", "content": "fork answer", "platform_message_id": "952"})

    await _fork(runner, source, reply_to="952", prompt="deeper")
    child_id = store.get_or_create_session(source).session_id
    state = load_state(store.persistence, source)
    assert state["forks"][child_id] == {"parent": fork_id, "label": "2.1.1"}
    assert await runner._ffh_fork_parent(source, child_id) == fork_id
    assert await runner._ffh_fork_parent(source, fork_id) == main.session_id
    assert await runner._ffh_fork_parent(source, main.session_id) is None


@pytest.mark.asyncio
async def test_deleted_fork_reply_injects_quoted_pair_into_active(store):
    source = _dm_source()
    main = _seed_main(store, source)
    runner = _runner(store)
    await _fork(runner, source, reply_to="104")
    fork_id = store.get_or_create_session(source).session_id
    key = runner._session_key_for_source(source)
    # Back to main, then the fork is deleted (row + messages gone).
    await runner._ffh_dispatch(_event(f"/ffh switch {main.session_id}", source), source, key)
    store.persistence.sessions.delete(fork_id, media_root=str(store.sessions_dir))
    runner._ffh_note_session_deleted(source, fork_id)

    event = _event("what about this?", source, message_id="980", reply_to="901",
                   reply_text="fork answer text")
    await runner._ffh_route_inbound(event, source, key)

    assert store.get_or_create_session(source).session_id == main.session_id
    assert "fork answer text" in event.text
    assert "deleted" in event.text


@pytest.mark.asyncio
async def test_delete_parent_fork_survives(store):
    source = _dm_source()
    main = _seed_main(store, source)
    runner = _runner(store)
    await _fork(runner, source, reply_to="104")
    fork_id = store.get_or_create_session(source).session_id

    store.persistence.sessions.delete(main.session_id, media_root=str(store.sessions_dir))
    runner._ffh_note_session_deleted(source, main.session_id)

    assert session_row(store.persistence, fork_id) is not None
    assert [m["content"] for m in transcript_rows(store.persistence, fork_id)] == [
        "question 1", "answer 1", "question 2", "answer 2"]
    # The fork badge still names the deleted parent.
    assert await runner._ffh_fork_parent(source, fork_id) == main.session_id


@pytest.mark.asyncio
async def test_listing_rows_carry_fork_lineage(store):
    source = _dm_source()
    main = _seed_main(store, source)
    runner = _runner(store)
    await _fork(runner, source, reply_to="104")
    fork_id = store.get_or_create_session(source).session_id

    rows = [{"id": main.session_id}, {"id": fork_id}]
    await runner._ffh_enrich_listing_rows(source, rows)
    assert rows[0].get("ffh_main") is True
    assert rows[1]["ffh_parent"] == main.session_id
    assert rows[1]["ffh_label"] == "2.1"

    from plugins.platforms.telegram.command_cards import sessions_listing_html
    html = sessions_listing_html(
        [{"id": fork_id, "title": "Fork 2.1", "ffh_parent": main.session_id,
          "ffh_label": "2.1"}],
        current_session_id=main.session_id)
    assert "Forked" in html
    assert f"fb:f:{main.session_id}" in html
    assert f"hm:ffh:switch:{fork_id}" in html
    assert "Switch" in html
