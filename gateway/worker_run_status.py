"""In-memory projection of one Telegram turn; never a worker control plane.

Only typed worker lifecycle metadata crosses into the card. Tool arguments,
command lines, reasoning, child output and raw provider errors do not.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque
import re
from uuid import uuid4

from gateway.swarm_observer import SwarmChild, SwarmRoute, observer_for_runner
from gateway.swarm_status import SwarmAgentSection

logger = logging.getLogger(__name__)

_EVENTS = {
    "subagent.spawn_requested", "subagent.start", "subagent.waiting",
    "subagent.complete", "subagent.settled", "subagent.registered", "subagent.detached",
    "subagent.tool", "subagent.api_error", "subagent.retry",
}
_TERMINAL = {"done", "failed", "cancelled", "unresponsive"}
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:/@+-]{1,128}")
_FAIL_LABELS = {"timeout": "Timed out", "rate_limit": "Rate limited", "rate_limited": "Rate limited",
                "budget": "Budget reached", "max_iterations": "Step limit reached",
                "authentication": "Authentication failed", "admission_failed": "Admission refused"}


def _display_text(text, limit):
    if not isinstance(text, str) or not text.strip():
        return ""
    try:
        from agent.subagents.redaction import redact_child_text
        safe = redact_child_text(text, force=True)
    except Exception:
        return ""  # A display failure must not send the unredacted value.
    return " ".join(safe.split())[:limit]


def _identifier(value):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value) or "://" in value:
        return None
    return _display_text(value, 128) or None


class WorkerRunStatus:
    def __init__(self, runner, route, *, run_key=None):
        self.runner = runner
        self.route = route
        self.key = run_key or "turn:" + uuid4().hex
        self.slots = {}
        self.detached = set()
        self.closed = False
        self.host_outcome = None
        self._publishing = None
        self._pending = deque()
        self._lock = threading.Lock()

    @classmethod
    def from_turn(cls, runner, ctx):
        source = getattr(ctx, "source", None)
        platform = getattr(source, "platform", None)
        if getattr(platform, "value", platform) != "telegram" or getattr(ctx, "scheduled_heartbeat", False):
            return None
        if (getattr(ctx, "mute_notification_reply", False)
                or getattr(source, "detached_route", None)
                or getattr(source, "delivered_via_upstream_relay", False)
                or getattr(source, "profile_route_rejected", False)
                or getattr(source, "b2b_session_key", None)):
            return None
        chat = str(getattr(source, "chat_id", "") or "")
        actor = str(getattr(source, "user_id", "") or "")
        trigger = str(getattr(ctx, "inbound_message_id", None) or getattr(source, "message_id", "") or "")
        if not chat or not actor or not trigger:
            return None
        return cls(runner, SwarmRoute(platform="telegram", chat_id=chat, user_id=actor,
            chat_type=str(getattr(source, "chat_type", "") or "dm"),
            session_key=str(getattr(ctx, "session_key", "") or ""),
            profile=getattr(source, "profile", None), scope_id=getattr(source, "scope_id", None),
            thread_id=str(getattr(source, "thread_id", "") or "") or None, spawn_message_id=trigger))

    def capture(self, loop, event, tool_name, data):
        """Agent thread -> loop. Don't retain raw content while queued."""
        if not (event.startswith("subagent.") or event == "subagent_progress"):
            return False
        worker = data.get("subagent_id")
        if event not in _EVENTS or not isinstance(worker, str) or not worker:
            return True  # Includes ignored scratch / transcript / batched text.
        if self.closed or loop is None or loop.is_closed():
            return True
        meta = {k: data.get(k) for k in ("status", "failure_reason", "depth", "tool_count", "retries",
                                         "status_code", "unit_id", "delegation_id", "worker_kind", "task_count", "parent_id")}
        meta["goal"] = _display_text(data.get("goal"), 100) if event in {"subagent.spawn_requested", "subagent.start"} else ""
        for k in ("provider", "model"):
            meta[k] = _identifier(data.get(k))
        meta["tool"] = _identifier(tool_name) if event == "subagent.tool" else None
        with self._lock:
            schedule = not self._pending
            self._pending.append((event, worker, meta))
        if schedule:
            loop.call_soon_threadsafe(self._drain)
        return True

    def _drain(self):
        with self._lock:
            events, self._pending = self._pending, deque()
        for event, worker, meta in events:
            self.apply(event, worker, meta)

    def apply(self, event, worker, meta):
        if self.closed:
            return
        if self.host_outcome is not None and worker not in self.detached:
            if meta.get("parent_id") not in self.detached:
                return  # a stale callback cannot open a new run/card after the turn ends
            self.detached.add(worker)
        try:
            self._apply(event, worker, meta)
        except Exception:
            logger.debug("Could not update worker status", exc_info=True)

    def _apply(self, event, worker, data):
        obs = observer_for_runner(self.runner)
        goal = data.get("goal") or ""
        card = obs.observe(kind="delegate", unit_id=self.key, goal=goal or "Delegated work", route=self.route)
        card.managed = True
        card.last_seen_at = obs._clock()
        board = obs.status_publisher.board_for(self.key, card.goal, self.route, started_at=card.started_at)
        board.managed = True
        if type(data.get("task_count")) is int and data["task_count"] > 1 and data.get("worker_kind") != "nanobot":
            board.is_swarm = True
        if card.terminal:
            self.closed = True
            return
        idx = self.slots.get(worker)
        if idx is None:
            idx = self.slots[worker] = len(card.children)
            kind = "nanobot" if data.get("worker_kind") == "nanobot" else "subagent"
            label = goal or f"{kind.capitalize()} {idx + 1}"
            card.children.append(SwarmChild(label=label, ref=worker if kind == "subagent" else None))
            board.agents.append(SwarmAgentSection(label=label, kind=kind))
        row = board.agents[idx]
        child = card.children[idx]
        obs._worker_aliases[worker] = self.key
        for key in ("unit_id", "delegation_id"):
            if isinstance(data.get(key), str) and data[key]:
                obs._worker_aliases[data[key]] = self.key
        if event == "subagent.detached":
            self.detached.add(worker)
        if row.state in _TERMINAL:
            return
        if goal:
            child.label = row.label = goal
        for key in ("provider", "model"):
            if data.get(key):
                setattr(row, key, data[key])
        for key in ("depth", "tool_count", "retries"):
            n = data.get(key)
            if type(n) is int and n >= 0:
                setattr(row, key, n)
        if event == "subagent.start":
            row.state, row.detail, row.activity = "running", None, None
        elif event == "subagent.waiting":
            row.state, row.activity = "pending", "Waiting for capacity"
        elif event == "subagent.tool":
            row.state, row.detail = "running", None
            row.activity = data.get("tool") or "Using a tool"
        elif event in {"subagent.api_error", "subagent.retry"}:
            row.state, row.activity = "pending", "Provider returned an error"
            code = data.get("status_code")
            if type(code) is int and 400 <= code < 600:
                row.detail = "HTTP 429 · rate limited" if code == 429 else f"HTTP {code}"
            if event == "subagent.retry":
                row.activity = "Retry scheduled"
        elif event in {"subagent.complete", "subagent.settled"}:
            state = data.get("status")
            if state in {"completed", "succeeded", "done", "proposed"}:
                row.state, row.detail = "done", None
            elif state in {"interrupted", "cancelled", "canceled", "stopped"}:
                row.state = "cancelled"
            elif state in {"failed", "error", "timeout", "not_started", "stalled", "truncated", "incomplete"}:
                row.state = "failed"
                row.detail = row.detail or _FAIL_LABELS.get(data.get("failure_reason")) or _FAIL_LABELS.get(state) or "Worker did not complete"
            else:
                row.state, row.detail = "unresponsive", "No confirmed outcome"
            row.activity = None
        row.updated_at = board.updated_at = card.last_seen_at = obs._clock()
        child.state = row.state
        child.reason = row.detail if row.state == "failed" else None
        obs._mark_dirty(card)
        obs.status_publisher.note_update(board)
        self._settle_if_ready(obs, card, board)
        self._publish(obs)

    def _publish(self, obs):
        if self._publishing is None or self._publishing.done():
            self._publishing = asyncio.get_running_loop().create_task(obs.refresh_dirty())

    def finish(self, result):
        """Turn ended. A detached child can still report into this same card."""
        if self.host_outcome is not None:
            return
        # The executor may already have posted events whose loop callback hasn't run yet.
        self._drain()
        self.host_outcome = ("failed" if not isinstance(result, dict) or result.get("failed") else
                             "interrupted" if result.get("interrupted") or result.get("completed") is False else "done")
        obs = getattr(self.runner, "_swarm_observer", None)
        if obs is not None and (card := obs.cards.get(("delegate", self.key))) is not None:
            board = obs.board_for(self.key)
            for worker, idx in self.slots.items():
                row = board.agents[idx]
                if worker not in self.detached and row.state not in _TERMINAL:
                    row.state = card.children[idx].state = "unresponsive"
                    row.detail = "Turn ended without a confirmed worker outcome"
            card.host_finished = True
            self._settle_if_ready(obs, card, board)
            self._publish(obs)
        else:
            self.closed = True

    def _settle_if_ready(self, obs, card, board):
        if self.host_outcome is None or not board or not board.agents:
            return
        states = {r.state for r in board.agents}
        if states - _TERMINAL:
            return
        outcome = ("failed" if states & {"failed", "unresponsive"} else
                   "interrupted" if "cancelled" in states else self.host_outcome)
        card.terminal = self.closed = True
        card.state = outcome
        board.finish(outcome)
        obs._mark_dirty(card)
        obs.status_publisher.note_update(board)
