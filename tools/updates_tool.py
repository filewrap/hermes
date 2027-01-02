"""``updates`` — the Updates inbox tool (owner design 2026-11-23).

External events (email, relay, other agents) land in the inbox instead of
firing a turn; the agent sees only a pointer line. This tool is how it
looks: ``list`` shows pointer metadata (source, sender, summary — never
bodies), ``open`` reads one update and moves it to Done automatically,
``reject`` judges spam on sight without opening, ``complete`` clears one,
``defer`` puts a small task back to pending with a scheduled reminder, and
``claim`` is away acting — oldest due update delivered as the one current
item, backpressure until cleared, per-day cap. Store and lifecycle live in
:mod:`gateway.updates`.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime

from gateway import updates
from hermes_constants import get_hermes_home
from tools.registry import registry, tool_error
from tools.schedule_wakeup_tool import schedule_wakeup_tool

logger = logging.getLogger(__name__)


def _home():
    return get_hermes_home()


def _parse_when(delay, when) -> float | None:
    """Epoch seconds from a delay span (30s/5m/2h/1d, bare = seconds) or ISO time."""
    if when:
        try:
            return datetime.fromisoformat(str(when)).timestamp()
        except ValueError:
            return None
    if delay is None:
        return None
    text = str(delay).strip().lower()
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    try:
        if text and text[-1] in units:
            return time.time() + float(text[:-1]) * units[text[-1]]
        return time.time() + float(text)
    except ValueError:
        return None


def updates_tool(action: str = "list", update_id: str = "", state: str = "",
                 verdict: str = "", delay=None, when=None, source: str = "",
                 summary: str = "", body: str = "", sender: str = "") -> str:
    home = _home()
    action = (action or "list").strip().lower()
    if action == "status":
        return json.dumps(updates.status(home), ensure_ascii=False)
    if action == "list":
        items = updates.list_updates(home, state=state.strip().lower())
        return json.dumps({"updates": items, "count": len(items)}, ensure_ascii=False)
    if action == "add":
        if not (summary or body):
            return tool_error("add needs summary or body")
        item = updates.record_update(home, source=source or "agent", summary=summary,
                                     body=body, sender=sender)
        return json.dumps({"recorded": item}, ensure_ascii=False)
    if action == "claim":
        result = updates.claim_next(home)
        if "error" in result:
            return tool_error(result["error"], **{k: v for k, v in result.items() if k != "error"})
        return json.dumps(result, ensure_ascii=False)
    if action not in ("open", "complete", "reject", "defer"):
        return tool_error(f"unknown action {action!r}; use list, status, open, claim, "
                          "complete, reject, defer or add")
    if not update_id:
        return tool_error(f"update_id is required for action={action!r}")
    if action == "open":
        result = updates.open_update(home, update_id)
    elif action == "complete":
        result = updates.complete_update(home, update_id, verdict=verdict)
    elif action == "reject":
        result = updates.reject_update(home, update_id, verdict=verdict or "spam")
    else:  # defer: back to pending + a scheduled reminder in this session
        defer_until = _parse_when(delay, when)
        if defer_until is None or defer_until <= time.time():
            return tool_error("defer needs a future delay (e.g. 2h) or when (ISO-8601)")
        result = updates.defer_update(home, update_id, defer_until=defer_until)
        if "error" not in result:
            result["reminder"] = _schedule_reminder(update_id, defer_until)
    if "error" in result:
        return tool_error(result["error"], **{k: v for k, v in result.items() if k != "error"})
    return json.dumps(result, ensure_ascii=False)


def _schedule_reminder(update_id: str, defer_until: float) -> str:
    """Reminder via the existing schedule_wakeup machinery; honest when unavailable."""
    try:
        delay = max(int(defer_until - time.time()), 10)
        out = schedule_wakeup_tool(
            action="schedule", kind="reminder", delay=str(delay),
            prompt=f"Deferred update {update_id} is due. Open it with the updates "
                   f"tool (action='open', update_id='{update_id}') and handle it.",
            reason=f"deferred update {update_id}")
        parsed = json.loads(out)
        if parsed.get("scheduled"):
            return "scheduled"
        return f"not scheduled: {parsed.get('error') or out}"
    except Exception:
        logger.debug("deferred-update reminder failed", exc_info=True)
        return ("not scheduled: wakeup unavailable in this session; the update "
                "reappears in the pointer line when due")


UPDATES_SCHEMA = {
    "name": "updates",
    "description": (
        "The Updates inbox for external events, shown as pointer lines. "
        "External events (email, relay, other agents) land here instead of "
        "interrupting you; you only ever see a pointer line with counts. "
        "action='list' shows pending/draft updates as pointers (source, sender, "
        "summary — bodies are never bulk-fed). action='open' with update_id reads "
        "one update and moves it to Done automatically. Judge spam on sight from "
        "the list and action='reject' it without opening. action='complete' clears "
        "one you handled. action='defer' with delay (2h) or when (ISO time) puts a "
        "small task back to pending with a scheduled reminder. action='claim' is "
        "for acting on your own while the user is away: it delivers the oldest due "
        "update as the one current item — until you complete/reject/defer it, no "
        "next update is delivered (backpressure), and claims are capped per day. "
        "Unopened pending updates move to draft after 3 days, never to Done. "
        "action='add' records an external event you learned about elsewhere; "
        "action='status' shows counts, current item and today's cap usage."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string",
                       "enum": ["list", "status", "open", "claim", "complete",
                                "reject", "defer", "add"],
                       "default": "list"},
            "update_id": {"type": "string",
                          "description": "Required for open/complete/reject/defer."},
            "state": {"type": "string", "enum": ["pending", "draft", "done", "rejected"],
                      "description": "list filter; default pending+draft."},
            "verdict": {"type": "string",
                        "description": "Why you completed/rejected it (e.g. 'spam')."},
            "delay": {"type": "string",
                      "description": "defer: relative span, e.g. 30m, 2h, 1d."},
            "when": {"type": "string",
                     "description": "defer: absolute ISO-8601 date-time."},
            "source": {"type": "string", "description": "add: where it came from."},
            "summary": {"type": "string", "description": "add: one-line pointer summary."},
            "body": {"type": "string", "description": "add: full content, stored not fed."},
            "sender": {"type": "string", "description": "add: who sent it."},
        },
        "required": [],
    },
}


registry.register(
    name="updates", toolset="updates", schema=UPDATES_SCHEMA,
    handler=lambda args, **kw: updates_tool(
        action=args.get("action", "list"), update_id=args.get("update_id", ""),
        state=args.get("state", ""), verdict=args.get("verdict", ""),
        delay=args.get("delay"), when=args.get("when"), source=args.get("source", ""),
        summary=args.get("summary", ""), body=args.get("body", ""),
        sender=args.get("sender", "")),
    emoji="📥",
)
