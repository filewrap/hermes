"""Network-free tests using the repository's native Telethon constructors."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from gateway.swarm_observer import SwarmObserver, SwarmRoute
from gateway.swarm_status import SwarmStatusBoard
from plugins.platforms.telegram.delegation_card import NativeDelegationCard
from plugins.platforms.telegram.delegation_card_view import plain_companion, render_board

telethon = pytest.importorskip("telethon")
errors, functions, types = telethon.errors, telethon.functions, telethon.types


def worker(label="Researcher", state="running", **extras):
    attrs = dict(label=label, state=state, kind="subagent", model="Example model",
                 provider="Local", tool_count=2, retries=None, activity="search", detail=None, depth=1, updated_at=179)
    return NS(**(attrs | extras))


def board(source=None):
    source = source or SwarmRoute("telegram", "11", thread_id="7", spawn_message_id="9")
    b = SwarmStatusBoard("internal-only", "Inspect & compare", source, started_at=100)
    b.managed = True
    b.is_swarm = False
    b.updated_at = 180
    b.agents = [worker(), worker("Verifier", "pending", tool_count=None, activity=None)]
    return b


class Client:
    def __init__(self, handler=None):
        self.handler = handler
        self.requests = []
        self.lookup = {}
        self.gate = None
        self.started = asyncio.Event()

    async def get_messages(self, peer, ids):
        return self.lookup.get(ids, NS(id=ids, peer_id=types.PeerUser(11), out=ids != 9,
                                       reply_to=NS(reply_to_msg_id=9), topic="7"))

    async def __call__(self, request):
        assert bytes(request)  # serialize native TL, not merely a dict or a parsed HTML string
        self.requests.append(request)
        if self.handler:
            outcome = self.handler(request, len(self.requests))
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome is not None:
                return outcome
        self.started.set()
        if self.gate:
            await self.gate.wait()
        if isinstance(request, functions.messages.SendMessageRequest):
            return types.Updates([types.UpdateMessageID(20, request.random_id + 1),
                                  types.UpdateMessageID(100 + len(self.requests), request.random_id)], [], [], None, 1)
        return types.Updates([], [], [], None, 1)


class Adapter:
    def __init__(self, client):
        self._client = client

    async def _input_peer_for(self, chat_id):
        assert str(chat_id) == "11"
        return types.InputPeerUser(11, 0)

    @staticmethod
    def _message_thread_id(msg):
        return msg.topic


def test_live_rich_rows_and_plain_limits_are_distinct():
    b = board()
    b.agents += [worker("<unsafe>", "failed", retries=1, detail="HTTP 429 · rate limited")] + [worker("Finished", "done") for _ in range(700)]
    b.revision = 8
    html = render_board(b)
    assert html.startswith("<h1>Subagents</h1>")
    assert "703 agents" in html and "700 completed" in html
    assert "additional agents included in totals" in html and "<details><summary>" in html
    assert 'type="disabled" style="danger">Failed' in html
    assert "&lt;unsafe&gt;" in html and "<unsafe>" not in html
    assert "1 retry" in html and "Update 8 · +1m 20s" in html
    assert "HTTP 429 · rate limited" in html and "updated +1:19" in html
    assert 'type="callback_data"' not in html and len(html) <= 32768
    assert "internal-only" not in html and html.count("<p>") + html.count("<h1>") + html.count("<details>") <= 500
    plain = plain_companion(html)
    assert len(plain.encode("utf-16-le")) <= 8192
    assert "<tg-button" not in plain and "Failed" in plain
    assert plain_companion("<p>🙂</p>" + "<p>🙂</p>" * 5000).endswith("More agents included in totals.")


def test_each_known_state_uses_its_own_honest_badge():
    b = board()
    b.agents = [worker(str(i), state) for i, state in enumerate(
        ("pending", "running", "done", "failed", "cancelled", "unresponsive"))]
    rich = render_board(b)
    for name in ("Queued", "Working", "Completed", "Failed", "Cancelled", "Unresponsive"):
        assert f">{name}</tg-button>" in rich


def test_first_send_and_final_edit_during_initial_rpc_use_same_topic_receipt():
    async def run():
        client = Client()
        client.gate = asyncio.Event()
        observer = SwarmObserver(resolve_adapter=lambda _: Adapter(client))
        b = board()
        observer.status_publisher.note_update(b)
        initial = asyncio.create_task(observer._submit_managed_board(b))
        await asyncio.wait_for(client.started.wait(), 1)
        b.agents[0].state = "done"
        b.terminal = True
        observer.status_publisher.note_update(b)
        await observer._submit_managed_board(b)
        client.gate.set()
        await initial
        await asyncio.wait_for(b.publication.scheduler._worker, 1)
        assert b.message_id == "101"
        first, final = client.requests
        assert isinstance(first, functions.messages.SendMessageRequest)
        assert isinstance(first.rich_message, types.InputRichMessageHTML)
        assert first.reply_to.reply_to_msg_id == 9 and first.reply_to.top_msg_id == 7
        assert isinstance(final, functions.messages.EditMessageRequest) and final.id == 101
        assert isinstance(final.rich_message, types.InputRichMessageHTML) and "Final status" in final.message
        assert "Final status" not in first.message and "<" not in first.message
        assert "Working</tg-button>" in first.rich_message.html
        assert "Completed</tg-button>" in final.rich_message.html
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["no-correlated-id", "ambiguous-write", "permission"])
def test_ambiguous_or_failed_initial_send_is_never_repeated_by_refresh(failure):
    async def run():
        def outcome(req, n):
            if failure == "no-correlated-id":
                return types.Updates([types.UpdateMessageID(20, req.random_id + 1)], [], [], None, 1)
            return TimeoutError() if failure == "ambiguous-write" else errors.ForbiddenError(req, "DENIED")
        client = Client(outcome)
        observer = SwarmObserver(resolve_adapter=lambda _: Adapter(client))
        b = board()
        await observer._submit_managed_board(b)
        b.terminal = True
        observer.status_publisher.note_update(b)
        await observer._submit_managed_board(b)
        assert len(client.requests) == 1 and b.message_id is None
    asyncio.run(run())


def test_confirmed_deleted_id_replaces_once_at_original_anchor():
    async def run():
        def outcome(req, n):
            if n == 2:
                return errors.MessageIdInvalidError(req)
        client = Client(outcome)
        adapter = Adapter(client)
        observer = SwarmObserver(resolve_adapter=lambda _: adapter)
        b = board()
        await observer._submit_managed_board(b)
        client.lookup[101] = None  # read alone is NOT a replace signal
        b.terminal = True
        observer.status_publisher.note_update(b)
        await observer._submit_managed_board(b)
        await asyncio.wait_for(b.publication.scheduler._worker, 1)
        first, refused, replacement = client.requests
        assert refused.id == 101 and b.message_id == "103"
        assert type(first) is type(replacement) is functions.messages.SendMessageRequest
        assert bytes(first.reply_to) == bytes(replacement.reply_to)
        assert "Final status" in replacement.message
        assert "Replacement status card" in replacement.message and "Replacement status card" not in first.message
    asyncio.run(run())


def test_no_root_fallback_for_missing_or_cross_topic_original_and_no_cross_topic_edit():
    async def run():
        client = Client()
        io = NativeDelegationCard(Adapter(client), board().route)
        client.lookup[9] = NS(id=9, peer_id=types.PeerUser(11), out=False, topic="8")
        assert not (await io.send("<p>Progress</p>")).success
        client.lookup[9] = None
        assert not (await io.send("<p>Progress</p>")).success
        assert client.requests == []
        del client.lookup[9]
        result = await io.send("<p>Progress</p>")
        client.lookup[101] = NS(id=101, peer_id=types.PeerUser(11), out=True, topic="8")
        result = await io.edit(result.message_id, "<p>Changed</p>")
        assert not result.success and not result.replaceable and len(client.requests) == 1
    asyncio.run(run())


def test_native_plain_fallback_only_after_rejection_and_sticks_for_edits():
    async def run():
        client = Client(lambda req, n: errors.BadRequestError(req, "RICH_MESSAGE_INVALID") if n == 1 else None)
        io = NativeDelegationCard(Adapter(client), board().route)
        html = render_board(board())
        result = await io.send(html)
        assert result.message_id == "102"
        assert (await io.edit("102", html)).success
        rich, plain, edited = client.requests
        assert isinstance(rich.rich_message, types.InputRichMessageHTML)
        assert plain.rich_message is None and edited.rich_message is None
        assert plain.message == edited.message == rich.message
        assert bytes(plain.reply_to) == bytes(rich.reply_to)
    asyncio.run(run())


def test_floodwait_coalesces_to_latest_terminal_payload():
    async def run():
        def outcome(req, n):
            if n == 1:
                exc = errors.FloodWaitError(req, capture=5)
                exc.seconds = 0.025
                return exc
        client = Client(outcome)
        observer = SwarmObserver(resolve_adapter=lambda _: Adapter(client))
        b = board()
        await observer._submit_managed_board(b)
        b.terminal = True
        observer.status_publisher.note_update(b)
        await observer._submit_managed_board(b)
        await asyncio.wait_for(b.publication.scheduler._worker, 1)
        assert len(client.requests) == 2 and "Final status" in client.requests[-1].message
        assert b.message_id == "102"
    asyncio.run(run())


def test_transient_edit_retries_only_same_id_and_not_modified_is_success():
    async def run():
        def outcome(req, n):
            if n == 2:
                return TimeoutError()
            if n == 3:
                return errors.MessageNotModifiedError(req)
        client = Client(outcome)
        io = NativeDelegationCard(Adapter(client), board().route)
        assert (await io.send("<p>Start</p>")).success
        timed = await io.edit("101", "<p>Updated</p>")
        assert timed.retry_after > 0 and not timed.replaceable
        assert (await io.edit("101", "<p>Updated</p>")).success
        assert [r.id for r in client.requests[1:]] == [101, 101]
    asyncio.run(run())


def test_wrong_peer_and_message_id_cannot_be_edited_or_replaced():
    async def run():
        client = Client()
        io = NativeDelegationCard(Adapter(client), board().route)
        await io.send("<p>Start</p>")
        assert not (await io.edit("999", "<p>Change</p>")).replaceable
        client.lookup[101] = NS(id=101, peer_id=types.PeerUser(17), out=True, topic="7")
        wrong = await io.edit("101", "<p>Change</p>")
        assert not wrong.success and not wrong.replaceable and len(client.requests) == 1
    asyncio.run(run())


def test_titles_do_not_turn_any_parallelism_into_a_swarm():
    b = board()
    assert render_board(b).startswith("<h1>Subagents</h1>")
    b.is_swarm = True
    assert render_board(b).startswith("<h1>Swarm</h1>")
    b.agents[1].kind = "nanobot"
    assert render_board(b).startswith("<h1>Delegated work</h1>")
    b.agents[0].kind = "nanobot"
    assert render_board(b).startswith("<h1>Nanobots</h1>")


def test_expired_accessible_card_replies_to_superseded_id_not_original_message():
    async def run():
        client = Client(lambda req, n: errors.MessageEditTimeExpiredError(req) if n == 2 else None)
        adapter = Adapter(client)
        observer = SwarmObserver(resolve_adapter=lambda _: adapter)
        b = board()
        await observer._submit_managed_board(b)
        b.terminal = True
        observer.status_publisher.note_update(b)
        await observer._submit_managed_board(b)
        await asyncio.wait_for(b.publication.scheduler._worker, 1)
        first, refused, replacement = client.requests
        assert first.reply_to.reply_to_msg_id == 9
        assert refused.id == replacement.reply_to.reply_to_msg_id == 101
        assert first.reply_to.top_msg_id == replacement.reply_to.top_msg_id == 7
        assert "Replacement status card" in replacement.rich_message.html
        assert "Final status" in replacement.message and b.message_id == "103"
    asyncio.run(run())


def test_fifty_workers_drive_one_rich_card_and_keep_answer_separate(monkeypatch):
    from gateway import swarm_status, telegram_progress_scheduler, worker_run_status
    from plugins.platforms.telegram.mtproto_rich import send_request

    # Fixture text has no secrets. Keep this test on the worker-to-Telegram
    # seam rather than GPG/vault setup or waiting through real flood windows.
    monkeypatch.setattr(worker_run_status, "_display_text", lambda text, limit: (text or "")[:limit])
    monkeypatch.setattr(swarm_status, "MIN_EDIT_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(telegram_progress_scheduler, "minimum_edit_spacing", lambda _: 0)

    async def run():
        loop = asyncio.get_running_loop()
        writes = asyncio.Queue()
        client = Client(lambda request, _n: writes.put_nowait(request))
        adapter = Adapter(client)
        observed_routes = []

        def resolve(route):
            observed_routes.append(route)
            return adapter

        obs = SwarmObserver(resolve_adapter=resolve)
        ctx = NS(
            source=NS(platform="telegram", chat_type="dm", chat_id="11", thread_id="7",
                      user_id="41", profile="home", scope_id="owner-scope"),
            inbound_message_id="9", session_key="owner-session",
        )
        status = worker_run_status.WorkerRunStatus.from_turn(NS(_swarm_observer=obs), ctx)

        def report(event, i, tool_name=None, **metadata):
            return status.capture(loop, event, tool_name, {"subagent_id": f"test-private-{i}", **metadata})

        async def snapshot():
            request = await asyncio.wait_for(writes.get(), 2)
            await asyncio.wait_for(status._publishing, 2)
            assert isinstance(request.rich_message, types.InputRichMessageHTML)
            return request, request.rich_message.html

        for i in range(50):
            assert report("subagent.spawn_requested", i, goal=f"Review item {i + 1}",
                          provider="local-demo", model="worker-mini", task_count=50)
        initial, initial_html = await snapshot()
        assert isinstance(initial, functions.messages.SendMessageRequest)
        assert (initial.reply_to.reply_to_msg_id, initial.reply_to.top_msg_id) == (9, 7)
        assert initial.peer.user_id == 11
        assert initial_html.startswith("<h1>Swarm</h1>") and "50 queued" in initial_html
        assert initial_html.count("local-demo · worker-mini") == 50
        assert len(obs.cards) == 1 and len(observed_routes) == 1
        route = observed_routes[0]
        assert (route.profile, route.user_id) == ("home", "41")

        report("subagent.start", 0)
        report("subagent.api_error", 0, status_code=429, preview="PRIVATE-PROVIDER-ERROR")
        report("subagent.retry", 0, status_code=429, retries=1)
        limited, limited_html = await snapshot()
        assert "<b>Subagent 1</b> <tg-button type=\"disabled\">Queued</tg-button>" in limited_html
        assert "Retry scheduled" in limited_html and "1 retry" in limited_html
        assert "HTTP 429 · rate limited" in limited_html and "PRIVATE-PROVIDER-ERROR" not in limited_html

        report("subagent.start", 0, provider="fallback-demo", model="worker-free")
        report("subagent.tool", 0, "read_file", tool_count=2, args={"body": "PRIVATE-TOOL-ARG"})
        working, working_html = await snapshot()
        assert '<b>Subagent 1</b> <tg-button type="disabled" style="primary">Working</tg-button>' in working_html
        assert "fallback-demo · worker-free · read_file · 2 tool calls · 1 retry" in working_html
        assert working_html.count("local-demo · worker-mini") == 49
        assert "HTTP 429" not in working_html and "PRIVATE-TOOL-ARG" not in working_html

        for i in range(50):
            report("subagent.complete", i, status="completed", summary="PRIVATE-CHILD-OUTPUT")
        answer = "The final answer is separate from this status card."
        result = {"completed": True, "final_response": answer}
        await asyncio.sleep(0)  # deliver queued worker callbacks at the turn boundary
        status.finish(result)
        terminal, terminal_html = await snapshot()
        b = obs.board_for(status.key)
        await asyncio.wait_for(b.publication.scheduler._worker, 2)
        assert result["final_response"] == answer
        assert b.terminal and b.state == "done" and b.message_id == "101"
        assert "50 completed" in terminal_html and "Final status" in terminal_html
        assert terminal_html.count(">Completed</tg-button>") == 50
        assert "<details><summary>Completed agents</summary>" in terminal_html
        assert all(isinstance(r, functions.messages.EditMessageRequest) and r.id == 101
                   for r in (limited, working, terminal))
        assert client.requests == [initial, limited, working, terminal]
        assert all(answer not in r.message and answer not in r.rich_message.html for r in client.requests)
        assert all("test-private-" not in r.rich_message.html and "PRIVATE-" not in r.rich_message.html
                   for r in client.requests)

        # The supplied final answer still uses the normal MTProto send
        # constructor, not an edit of the progress card or another status.
        normal = send_request(initial.peer, f"<p>{result['final_response']}</p>",
                              reply_to=9, top_msg_id=7, rich_format="html")
        reply = await client(normal)
        assert reply.updates[-1].id != int(b.message_id)
        assert [r for r in client.requests if isinstance(r, functions.messages.SendMessageRequest)] == [initial, normal]
        assert normal.rich_message.html == f"<p>{answer}</p>"

    asyncio.run(run())


def test_long_plain_fallback_keeps_terminal_and_replacement_footer():
    from plugins.platforms.telegram.delegation_card_view import REPLACEMENT_NOTICE

    b = board()
    b.agents = [worker("Check a long work item " + str(i), "done") for i in range(50)]
    b.terminal = True
    b.revision = 12
    plain = plain_companion(render_board(b) + REPLACEMENT_NOTICE)
    assert len(plain.encode("utf-16-le")) <= 8192
    assert plain.endswith("More agents included in totals.\nUpdate 12 · +1m 20s · Final status\nReplacement status card")
