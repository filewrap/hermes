"""Native rich body and readable MTProto companion for one live delegation board."""
from __future__ import annotations

from collections import Counter
from html import escape
from html.parser import HTMLParser

from .mtproto_rich import MAX_RICH_MESSAGE_CHARS, rich_button

_STATES = {
    "pending": ("Queued", None), "running": ("Working", "primary"),
    "done": ("Completed", "success"), "failed": ("Failed", "danger"),
    "cancelled": ("Cancelled", None), "interrupted": ("Cancelled", None),
    "unresponsive": ("Unresponsive", "danger"), "stalled": ("Unresponsive", "danger"),
}
_MAX_BLOCKS = 500  # rich message recursive block limit, including the outer Details
_PLAIN_UNITS = 4096
REPLACEMENT_NOTICE = "<p><i>Replacement status card</i></p>"


def _state(value):
    return _STATES.get(value, ("Unknown", None))


def _badge(value):
    label, style = _state(value)
    # Same in-body tg-button primitive as the Settings badges. These are
    # indicators, not controls: don't attach an inert or unauthorised callback.
    return rich_button(label, kind="disabled", style=style)


def _worker(worker, index, started_at):
    role = "Nanobot" if worker.kind == "nanobot" else "Subagent"
    name = f"{role} {index + 1}"
    meta = [] if worker.label == name else [worker.label]
    meta += [str(v) for v in (worker.provider, worker.model) if v]
    if worker.depth is not None:
        meta.append(f"depth {worker.depth}")
    if worker.activity:
        meta.append(worker.activity)
    if worker.tool_count is not None:
        n = worker.tool_count
        meta.append(f"{n} tool call" + ("s" if n != 1 else ""))
    if worker.retries is not None and worker.retries > 0:
        meta.append(f"{worker.retries} retr" + ("y" if worker.retries == 1 else "ies"))
    if worker.detail:
        meta.append(worker.detail)  # managed projection contains typed reasons only
    if worker.updated_at and started_at:
        t = max(0, int(worker.updated_at - started_at))
        meta.append(f"updated +{t // 60}:{t % 60:02d}")
    caption = " · ".join(escape(v) for v in meta)
    # Each worker is a single block; its anchor remains legible when collapsed
    # histories are omitted. Never render raw model text, tool args or thought.
    return (f"<p><b>{name}</b> {_badge(worker.state)}"
            + (f" · <i>{caption}</i>" if caption else "") + "</p>")


def render_board(board):
    """Budget complete blocks, never cut a tag, split into messages, or mutate state."""
    counts = Counter(_state(worker.state)[0] for worker in board.agents)
    total = len(board.agents)
    summary = " · ".join(f"{n} {name.lower()}" for name, n in counts.items())
    kinds = {worker.kind for worker in board.agents}
    if kinds == {"nanobot"}:
        kind = "Nanobot" if total == 1 else "Nanobots"
    elif kinds == {"subagent"}:
        kind = "Swarm" if board.is_swarm else ("Subagent" if total == 1 else "Subagents")
    else:
        kind = "Delegated work"
    title = f"<h1>{kind}</h1>"
    sub = f'<p><b>{total} {"agent" if total == 1 else "agents"}</b>'
    if summary:
        sub += " · " + escape(summary)
    head = title + sub + "</p>"
    if board.goal:
        head += f"<p>{escape(board.goal)}</p>"  # sanitized public task label
    elapsed = max(0, int(board.updated_at - board.started_at)) if board.updated_at and board.started_at else None
    timing = "" if elapsed is None else f" · +{elapsed // 60}m {elapsed % 60:02d}s"
    footer = f"<p><i>Update {board.revision}{timing} · " + ("Final status" if board.terminal else "Live status") + "</i></p>"
    rows = []
    completed = []
    # Long batches retain an open working list; only completed work folds.
    fold = total > 6 and bool(counts["Completed"])
    wrap = ("<details><summary>Completed agents</summary>", "</details>")
    prefix_len = len(head) + len(footer) + (sum(map(len, wrap)) if fold else 0)
    # Hold space for an accurate omission notice, regardless of digit count.
    omitted = f"<p>{total} additional agents included in totals.</p>"
    used = prefix_len + len(omitted) + len(REPLACEMENT_NOTICE)
    block_count = 5 + int(fold) + int(bool(board.goal))  # title, summary, footer, reserved omission
    workers = enumerate(board.agents)
    if fold:
        workers = sorted(workers, key=lambda item: item[1].state == "done")
    for index, worker in workers:
        row = _worker(worker, index, board.started_at)
        if len(row) + used > MAX_RICH_MESSAGE_CHARS or block_count + 1 > _MAX_BLOCKS:
            continue
        (completed if fold and worker.state == "done" else rows).append(row)
        used += len(row)
        block_count += 1
    missing = total - len(rows) - len(completed)
    if completed:
        rows += [wrap[0], *completed, wrap[1]]
    if missing:
        rows.append(f"<p>{missing} additional agents included in totals.</p>")
    return head + "".join(rows) + footer


class _Companion(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_endtag(self, tag):
        if tag in {"p", "summary", "h1"}:
            self.parts.append("\n")


def plain_companion(body):
    """Plain TL message field / fallback. No tags, callback IDs or broken Unicode."""
    parser = _Companion()
    parser.feed(body)
    parser.close()
    text = "".join(parser.parts).strip()
    encoded = text.encode("utf-16-le")
    if len(encoded) <= 2 * _PLAIN_UNITS:
        return text
    # Reserve the footer / successor label first, then clip whole worker rows.
    # This keeps the compact copy honest about finality at large batch sizes.
    lines = text.split("\n")
    footer = []
    if lines[-1] == "Replacement status card":
        footer.insert(0, lines.pop())
    if lines and lines[-1].startswith("Update ") and lines[-1].endswith(("Live status", "Final status")):
        footer.insert(0, lines.pop())
    tail = "\n".join(["", "… More agents included in totals.", *footer])
    n = 2 * _PLAIN_UNITS - len(tail.encode("utf-16-le"))
    clipped = "\n".join(lines).encode("utf-16-le")[:n].decode("utf-16-le", errors="ignore")
    return clipped.rsplit("\n", 1)[0] + tail
