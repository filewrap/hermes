"""Zero-mock properties for Telegram overflow delivery on the fork's Telethon transport.

Every decision runs in the real objects: the real ``TelethonAdapter`` (``send``/``edit_message``/
``delete_message``, its bounded same-request retry), the real ``GatewayTurnProgressMixin`` on a real
``TurnContext`` (held bubble, content resets, owed bubbles, overflow roll, idle-tick redelivery) and
the real ``GatewayStreamConsumer`` final edit and fallback send. Outcomes are scripted per MTProto
send attempt from the alphabet ``ok``, ``flood`` (``FloodWaitError``), ``parse``
(``EntityBoundsInvalidError``) / ``anchor`` (``MessageIdInvalidError``), ``lost`` (Telethon
``TimeoutError`` after the message landed), ``reset`` (``ConnectionResetError`` before it landed)
and ``error`` (``ChatWriteForbiddenError``).

How the fork differs from the upstream adapter this file was ported from (the oracle follows the
fork, and says so where it changed):

* Rich messages cap at 32,768 chars, so overflow content is scaled to that cap (padded progress
  lines, thousands of rows) instead of the old 4,096-char cap.
* ``edit_message`` is a single rich edit request; it never splits into continuations. (The
  ``telegram_overflow_edit.edit_overflow_split`` helper is not wired into the adapter: there is no
  ``_edit_overflow_split``/``_send_overflow_continuation`` on ``TelethonAdapter`` and ``edit_message``
  does not call it.) Continuations are ``send`` parts (P2) and stream-fallback chunks (P3), so P2
  walks the ``send`` split and its ``delivered_parts``/``delivered_message_ids`` metadata instead of
  the old edit-split ``partial_overflow`` metadata, which the fork's send result does not carry.
* ``send`` does not split a single structured block: one fenced code block over the cap is a
  formatting failure with nothing sent (pinned below), so P2's split content is unfenced. The
  stream fallback splitter is fence-aware (close/reopen per chunk), so P3 keeps the fenced variant.
* There is no markdown-then-plain ladder and no anchor-drop retry: ``parse``/``anchor``/``error``
  are definitive for that part. ``lost``/``reset`` are retried by the adapter's bounded retry on the
  SAME request object (same ``random_id``, so a landed message is deduplicated server-side and a
  retry that answers returns the same message id), up to three attempts per part. A flood penalty
  past the retry's 60 s inline cap fails closed at once, so ``PENALTY`` is 90 s here.
* A stream final longer than the rich cap cannot be edited in place (the edit request is refused
  locally, before the network), so P3's continuations are the fallback chunks and the script runs
  through the fallback; there is no second resend phase whose sends all land.

Properties
* P1 progress (#151789): N progress lines held over the cap behind a flood window, R content resets
  inside it, then the window closes and the idle tick runs. The closed bubble gets exactly one edit;
  a row shows twice only when a send of it timed out after landing on every retry (the carried lines
  are retried on any non-flood failure, bounded); without a flood refusal every row shows except a
  fresh group whose send definitively failed when nothing was carried; a flood refusal arms
  ``flood_until >= now + penalty`` and nothing is sent after it.
* P2 ``send`` split: the result matches a reference walk of the part ladder over the script
  (bounded same-request retry for ``lost``/``reset``, flood/definitive stop rules): receipts are
  exactly the answered parts in order, ``delivered_parts``/``delivered_message_ids``/``message_id``/
  ``retry_after``/``error`` agree with the script prefix, and no row is ever posted twice.
* P3 stream final (#160041): a fallback chunk accepted before its receipt timed out on every retry
  is never resent, every row shows once, the turn is ``delivery_uncertain`` and
  ``final_content_delivered``; a chunk lost before landing, flood-refused, or definitively refused
  stops the fallback with ``final_content_delivered`` False instead of resending anything.
* P4: a definitive failure of a later chunk after an earlier chunk landed repeats nothing: the head
  shows once, the preview stays, and the turn is not marked delivered. (Upstream's strict-xfail
  repeated-head defect does not reproduce at this layer in the fork: the fallback stops and leaves
  the tail to redelivery rather than deleting a continuation and resending the whole answer.)

Stand-ins (network boundary only)
* ``ScriptedClient``: hand-written Telethon client callable. ``SendMessageRequest`` consumes the
  script and records a chat ``screen`` (landing deduplicated by ``random_id``, as the server does);
  ``EditMessageRequest`` applies the edit (edits are unscripted, except the plain edit test);
  ``delete_messages`` removes from the screen. It deliberately has no ``get_input_entity``, so the
  adapter uses its lightweight-client peer fallback, exactly as it does for compatible clients.
Each example gets a fresh ``HERMES_HOME`` (the adapter resolves its transport home at construction).
``max_examples`` is trimmed from upstream because every exhausted ``lost``/``reset`` part really
sleeps through the adapter's bounded-retry backoff.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import queue
import re
import tempfile
import time
from collections import Counter
from collections.abc import Collection
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from telethon import errors as tl_errors
from telethon import functions as tl_functions

from gateway.config import Platform, PlatformConfig
from gateway.run_turn_progress import GatewayTurnProgressMixin
from gateway.session import SessionSource
from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig
from gateway.turn_context import TurnContext
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter

PENALTY = 90  # seconds in the scripted FloodWaitError: past the bounded retry's 60 s cap, so it fails closed
CHAT = "12345"
OUTCOMES = ("ok", "flood", "parse", "anchor", "lost", "reset", "error")
FAILURES = frozenset({"parse", "anchor", "lost", "reset", "error"})
# The exception class name the adapter reports in SendResult.error for a terminal outcome.
_ERROR_NAMES = {
    "flood": "FloodWaitError", "parse": "EntityBoundsInvalidError", "anchor": "MessageIdInvalidError",
    "lost": "TimeoutError", "reset": "ConnectionResetError", "error": "ChatWriteForbiddenError",
}


class ScriptedClient:
    """Telethon client at the network boundary: ``screen`` maps message id -> visible text."""

    def __init__(self, script=(), screen=None, edit_error=None) -> None:
        self.script = list(script)
        self.screen: dict[str, str] = dict(screen or {})
        self.edit_error = edit_error
        # (outcome, text, monotonic time, random_id, has reply header) per send attempt.
        self.attempts: list[tuple[str, str, float, int, bool]] = []
        self.edits: list[str] = []
        self.receipts: list[str] = []  # ids of sends that landed AND answered, in order
        self._ids = itertools.count(201)
        self._landed: dict[int, int] = {}  # random_id -> message id (server-side deduplication)

    async def __call__(self, request):
        if isinstance(request, tl_functions.messages.EditMessageRequest):
            self.edits.append(str(request.id))
            if self.edit_error is not None:
                raise self.edit_error
            self.screen[str(request.id)] = request.message
            return SimpleNamespace(id=request.id)
        assert isinstance(request, tl_functions.messages.SendMessageRequest), type(request)
        outcome = self.script.pop(0) if self.script else "ok"
        self.attempts.append((outcome, request.message, time.monotonic(),
                              request.random_id, request.reply_to is not None))
        if outcome == "flood":
            raise tl_errors.FloodWaitError(request=request, capture=PENALTY)
        if outcome == "parse":
            raise tl_errors.EntityBoundsInvalidError(request=request)
        if outcome == "anchor":
            raise tl_errors.MessageIdInvalidError(request=request)
        if outcome == "reset":
            raise ConnectionResetError("Connection reset")
        if outcome == "error":
            raise tl_errors.ChatWriteForbiddenError(request=request)
        mid = self._landed.get(request.random_id)
        if mid is None:
            mid = next(self._ids)
            self._landed[request.random_id] = mid
            self.screen[str(mid)] = request.message
        if outcome == "lost":
            raise tl_errors.TimeoutError(request=request)
        if str(mid) not in self.receipts:
            self.receipts.append(str(mid))
        return SimpleNamespace(id=mid)

    async def delete_messages(self, peer, ids):
        for message_id in ids:
            self.screen.pop(str(message_id), None)
        return True


def _rows_in(text: str, pattern: str) -> list[str]:
    return re.findall(pattern, text)


def _counts(client: ScriptedClient, pattern: str) -> Counter:
    return Counter(_rows_in("\n".join(client.screen.values()), pattern))


def _attempt_rows(client: ScriptedClient, kinds: Collection[str], pattern: str) -> set:
    return {row for outcome, text, *_ in client.attempts if outcome in kinds
            for row in _rows_in(text, pattern)}


def _adapter(client: ScriptedClient) -> TelethonAdapter:
    adapter = TelethonAdapter(PlatformConfig(enabled=True, token="fake-token"))
    adapter._client = client
    return adapter


@contextlib.contextmanager
def _fresh_home():
    with tempfile.TemporaryDirectory() as home:
        token = set_hermes_home_override(home)
        try:
            yield
        finally:
            reset_hermes_home_override(token)


def _no_long_failure_runs(script: list) -> bool:
    """Fewer than five failures in a row: the carried lines are never given up (bounded retry)."""
    run = 0
    for outcome in script:
        run = run + 1 if outcome in FAILURES else 0
        if run >= 5:
            return False
    return True


# ── The part ladder: one send part / fallback chunk against the script ──────────────────────────
# A fate is (kind, landed, terminal outcome). ``receipt`` answered; ``lost`` landed but every retry
# timed out; ``reset`` never landed and every retry reset; ``flood``/``stop`` were refused (landed
# only when an earlier attempt of the same part timed out after landing).

def _ladder(script: list, parts: int, *, continue_after_lost: bool) -> tuple[list, int]:
    """Each part's fate and the send attempts consumed, from the documented rules: ``lost``/``reset``
    retry the same request up to three attempts; ``flood`` and definitive refusals stop the part."""
    pending, used, fates = list(script), 0, []

    def take() -> str:
        nonlocal used
        used += 1
        return pending.pop(0) if pending else "ok"

    for _ in range(parts):
        landed, fate = False, None
        for attempt in range(3):
            outcome = take()
            if outcome == "ok":
                fate = ("receipt", True, outcome)
                break
            if outcome == "flood":
                fate = ("flood", landed, outcome)
                break
            if outcome in ("parse", "anchor", "error"):
                fate = ("stop", landed, outcome)
                break
            landed = landed or outcome == "lost"
            if attempt == 2:
                fate = ("lost" if landed else "reset", landed, outcome)
        fates.append(fate)
        if fate[0] != "receipt" and not (continue_after_lost and fate[0] == "lost"):
            break
    return fates, used


def _walked(script: list, attempts: int, *, continue_after_lost: bool) -> list:
    """The fates of the parts actually walked: the shortest ladder that consumed exactly the send
    attempts the client saw (the part count is the splitter's, not the test's)."""
    for k in itertools.count():
        fates, used = _ladder(script, k, continue_after_lost=continue_after_lost)
        stopped = bool(fates) and fates[-1][0] != "receipt" and not (
            continue_after_lost and fates[-1][0] == "lost")
        if used >= attempts or stopped:
            assert used == attempts, (fates, used, attempts)
            return fates
    raise AssertionError("unreachable")


def _landed_rows(client: ScriptedClient, fates: list, pattern: str) -> set:
    """Rows of the parts the ladder says landed, cross-checked against the attempts themselves:
    attempts group by ``random_id`` into parts, and a part landed iff some attempt of it was
    ``ok``/``lost``."""
    groups: list[list] = []
    for attempt in client.attempts:
        if not groups or groups[-1][0][3] != attempt[3]:
            groups.append([])
        groups[-1].append(attempt)
    assert len(groups) == len(fates), (len(groups), fates)
    rows = set()
    for group, (kind, landed, _terminal) in zip(groups, fates):
        assert any(a[0] in ("ok", "lost") for a in group) is landed, (kind, [a[0] for a in group])
        if landed:
            rows |= set(_rows_in(group[0][1], pattern))
    return rows


# ── P1: the tool-progress bubble held over the cap behind a flood window ────────────────────────

STEP = r"build step (\d{3})"
# One progress line is ~820 chars, so a cap-sized bubble holds ~39 lines at the 32,768 rich cap,
# the same overflow shape the old 4,096 cap gave with short lines.
_PAD = " running the long command here" + "x" * 760


async def _progress_run(script: list, n_lines: int, resets: int, ticks: int):
    client = ScriptedClient(script, screen={"7": "held"})
    adapter = _adapter(client)
    loop = GatewayTurnProgressMixin()
    loop._ctx = TurnContext(source=SessionSource(platform=Platform.TELEGRAM, chat_id="-1001"),
                            progress_grouping="grouped", progress_queue=queue.Queue(), _progress_metadata={})
    st_ = loop._progress_edit_state(adapter)
    st_.progress_msg_id, st_.flood_pending, st_.flood_until = "7", True, time.monotonic() + 60
    for i in range(n_lines):
        loop._progress_absorb(st_, f'💻 terminal: "build step {i:03d}{_PAD}"')
    for _ in range(resets):  # content bubbles land while the window is still open
        loop._reset_progress_bubble(st_)
    st_.flood_until = 0.0  # the window closes while the agent keeps working
    for _ in range(ticks):
        await loop._deliver_flood_pending_progress(st_)
    return client, st_


@settings(max_examples=50, deadline=None, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
@given(script=st.lists(st.sampled_from(OUTCOMES), max_size=10).filter(_no_long_failure_runs),
       n_lines=st.integers(1, 330), resets=st.integers(0, 3))
@example(script=["ok", "ok", "flood"], n_lines=160, resets=1)  # a continuation stays refused: no repost, one edit
@example(script=["flood"], n_lines=160, resets=1)  # the first message after the window is refused
@example(script=[], n_lines=160, resets=2)  # a second content bubble inside the window
@example(script=["error"], n_lines=160, resets=1)  # non-flood failures of the carried lines are retried
@example(script=["reset"], n_lines=160, resets=1)  # a reset retries the same request and lands
@example(script=["lost", "lost", "lost"], n_lines=160, resets=1)  # landed, never answered: carried lines repost
@example(script=["lost", "flood"], n_lines=160, resets=1)  # landed, then the retry is flood-refused
def test_held_progress_bubble_is_delivered_once_after_the_window(script, n_lines, resets):
    with _fresh_home():
        client, st_ = asyncio.run(_progress_run(script, n_lines, resets, ticks=len(script) + 10))
    shown = _counts(client, STEP)
    every = {f"{i:03d}" for i in range(n_lines)}
    assert client.edits == ["7"], "the closed bubble gets its owed edit exactly once"
    reposted = {row for row, n in shown.items() if n > 1}
    assert reposted <= _attempt_rows(client, {"lost"}, STEP), f"re-posted without a timeout: {sorted(reposted)[:3]}"
    assert set(shown) <= every
    floods = [i for i, (outcome, *_rest) in enumerate(client.attempts) if outcome == "flood"]
    if floods:
        first = floods[0]
        assert len(client.attempts) == first + 1, "nothing fires into the flood window"
        assert st_.flood_until >= client.attempts[first][2] + PENALTY - 0.5, "the penalty is honoured"
        assert st_.flood_pending, "the refused lines stay owed"
    else:
        # Carried lines (a reset closed their bubble) are retried until they land; a fresh group of
        # the still-open bubble whose send definitively failed is dropped, never resent.
        dropped = _attempt_rows(client, FAILURES, STEP) if resets == 0 else set()
        assert every - set(shown) <= dropped, f"lines lost: {sorted(every - set(shown) - dropped)[:3]}"
        assert st_.owed_bubbles == [] and not (st_.flood_pending and st_.progress_lines), "nothing left owed"
    # No loop: every attempt is a group's first try or the retry of a failure.
    assert len(client.attempts) <= n_lines // 40 + 2 + sum(outcome in FAILURES for outcome, *_ in client.attempts)


def test_carried_lines_are_given_up_after_bounded_failures():
    """Five failures in a row give one carried group up instead of retrying it forever."""
    with _fresh_home():
        client, st_ = asyncio.run(_progress_run(["error"] * 9, 160, 1, ticks=20))
    assert len(client.attempts) < 20 and not st_.flood_pending
    assert client.edits == ["7"]


# ── P2: the send split against a reference walk of the part ladder ──────────────────────────────

ROW = r"row (\d+):"


def _content(n_rows: int, fenced: bool) -> str:
    body = "\n".join(f"row {i}: some plain words" for i in range(n_rows))
    return f"```text\n{body}\n```" if fenced else body


async def _send_run(script: list, n_rows: int, metadata):
    client = ScriptedClient(script)
    result = await _adapter(client).send(CHAT, _content(n_rows, False), metadata=metadata)
    return client, result


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(script=st.lists(st.sampled_from(OUTCOMES), max_size=9), n_rows=st.integers(20, 3600),
       metadata=st.sampled_from([None, {"thread_id": "77"}]))
@example(script=["ok", "error"], n_rows=2600, metadata={"thread_id": "77"})
@example(script=["ok", "flood"], n_rows=2600, metadata=None)
@example(script=["lost", "lost", "lost", "ok"], n_rows=2600, metadata=None)  # uncertain part stops the split
@example(script=["lost", "ok"], n_rows=2000, metadata=None)  # retry answers: same message, one receipt
@example(script=["reset", "reset", "reset"], n_rows=2000, metadata=None)
@example(script=["parse"], n_rows=2000, metadata=None)  # no plain-text ladder in the fork
@example(script=["anchor"], n_rows=2000, metadata=None)  # no anchor-drop retry in the fork
def test_send_split_metadata_follows_the_script_prefix(script, n_rows, metadata):
    with _fresh_home():
        client, result = asyncio.run(_send_run(script, n_rows, metadata))
    fates = _walked(script, len(client.attempts), continue_after_lost=False)
    receipts = client.receipts
    assert [kind for kind, _landed, _t in fates].count("receipt") == len(receipts)
    assert result.continuation_message_ids == ()
    assert all(has_reply is bool(metadata) for *_head, has_reply in client.attempts)
    if all(kind == "receipt" for kind, _landed, _t in fates):
        assert result.success and result.message_id == receipts[-1] and result.raw_response is None
    else:
        kind, _landed, terminal = fates[-1]
        raw = result.raw_response or {}
        assert not result.success and result.message_id is None
        assert raw["delivered_parts"] == len(receipts)
        assert raw.get("delivered_message_ids", []) == receipts
        assert result.error.endswith(_ERROR_NAMES[terminal]), result.error
        assert result.retryable is (kind == "flood")
        assert result.retry_after == (PENALTY if kind == "flood" else None)
    shown = _counts(client, ROW)
    assert not {row for row, n in shown.items() if n > 1}, "a row was posted twice"
    assert set(shown) == _landed_rows(client, fates, ROW)
    if result.success:
        assert set(shown) == {str(i) for i in range(n_rows)}


def test_send_refuses_a_single_fenced_block_over_the_cap():
    """One structured block over the rich cap is not split by ``send``: a formatting failure and
    nothing on screen (the stream fallback's fence-aware chunking is the path that delivers it)."""
    with _fresh_home():
        client = ScriptedClient()
        result = asyncio.run(_adapter(client).send(CHAT, _content(2000, True)))
        assert not result.success and "formatting failed" in result.error
        assert client.attempts == [] and client.screen == {}
        client = ScriptedClient()
        result = asyncio.run(_adapter(client).send(CHAT, _content(600, True)))
        assert result.success and len(client.attempts) == 1


def test_edit_is_one_rich_request_and_not_modified_counts_as_delivered():
    """The fork's edit path: one ``EditMessageRequest``, no continuations; a not-modified refusal
    is success, a flood refusal reports its penalty and changes nothing on screen."""
    with _fresh_home():
        client = ScriptedClient(screen={"100": "preview"})
        result = asyncio.run(_adapter(client).edit_message(CHAT, "100", "final text", finalize=True))
        assert result.success and result.message_id == "100" and result.continuation_message_ids == ()
        assert client.edits == ["100"] and client.attempts == [] and client.screen["100"] == "final text"

        client = ScriptedClient(screen={"100": "final text"},
                                edit_error=tl_errors.MessageNotModifiedError(request=None))
        result = asyncio.run(_adapter(client).edit_message(CHAT, "100", "final text", finalize=True))
        assert result.success and result.message_id == "100"

        client = ScriptedClient(screen={"100": "preview"},
                                edit_error=tl_errors.FloodWaitError(request=None, capture=PENALTY))
        result = asyncio.run(_adapter(client).edit_message(CHAT, "100", "final text", finalize=True))
        assert not result.success and result.retryable and result.retry_after == PENALTY
        assert client.screen["100"] == "preview"


# ── P3/P4: the stream consumer's final edit and fallback ────────────────────────────────────────
# Content always exceeds the 32,768 rich cap, so the final edit is refused locally and the
# fallback chunks are the continuations under script.

async def _final_run(script: list, n_rows: int, fenced: bool):
    client = ScriptedClient(script, screen={"100": "preview"})
    consumer = GatewayStreamConsumer(_adapter(client), CHAT, StreamConsumerConfig())
    content = _content(n_rows, fenced)
    consumer._message_id, consumer._last_sent_text = "100", "preview"
    consumer._accumulated = consumer._stream_ledger = content
    edited = await consumer._edit_existing(content, finalize=True, is_turn_final=True)
    if not edited:
        await consumer._send_fallback_final(content)
    return client, consumer, edited


@settings(max_examples=50, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(script=st.lists(st.sampled_from(OUTCOMES), max_size=8), n_rows=st.integers(1400, 2800), fenced=st.booleans())
@example(script=["lost", "lost", "lost"], n_rows=2000, fenced=True)  # first chunk uncertain
@example(script=["ok", "lost", "lost", "lost"], n_rows=2600, fenced=True)  # middle chunk uncertain
@example(script=["ok", "lost", "lost", "lost"], n_rows=2000, fenced=True)  # last chunk uncertain
@example(script=["lost", "ok"], n_rows=2000, fenced=True)  # retry answers: certain, not uncertain
@example(script=["lost", "flood"], n_rows=2000, fenced=False)  # landed, then flood-refused: stops, no resend
@example(script=["reset", "reset", "reset"], n_rows=2000, fenced=False)  # never landed: not resent either
@example(script=["flood"], n_rows=2000, fenced=False)
def test_final_reply_never_resends_a_chunk_that_may_have_landed(script, n_rows, fenced):
    with _fresh_home():
        client, consumer, edited = asyncio.run(_final_run(script, n_rows, fenced))
    assert edited is False, "an over-cap final cannot be edited in place; the fallback delivers it"
    fates = _walked(script, len(client.attempts), continue_after_lost=True)
    completed = all(kind in ("receipt", "lost") for kind, _landed, _t in fates)
    assert consumer.delivery_uncertain is any(kind == "lost" for kind, _landed, _t in fates)
    assert consumer.final_content_delivered is completed
    shown = _counts(client, ROW)
    assert not {row for row, n in shown.items() if n > 1}, "a row shows twice"
    assert set(shown) == _landed_rows(client, fates, ROW)
    if completed:
        assert set(shown) == {str(i) for i in range(n_rows)}
        assert "100" not in client.screen, "the preview is replaced by the delivered final"
    else:
        assert "100" in client.screen, "a stopped fallback keeps the preview; nothing was resent over it"


@pytest.mark.parametrize("script", [["ok", "flood"], ["ok", "error"], ["ok", "parse"], ["ok", "anchor"]])
def test_a_later_chunk_failure_never_repeats_the_head(script):
    """P4: after a chunk landed, a definitive failure of the next chunk stops the fallback; the
    head shows once, the preview stays, and the turn is not marked delivered."""
    with _fresh_home():
        client, consumer, edited = asyncio.run(_final_run(script, 2600, False))
    assert edited is False
    shown = _counts(client, ROW)
    assert [row for row, n in shown.items() if n > 1] == []
    assert shown["0"] == 1 and len(shown) < 2600
    assert "100" in client.screen
    assert consumer.final_content_delivered is False
