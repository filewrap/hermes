"""Task-end line for Telegram turns (Beta, ``platforms.telegram.task_end_line``).

One factual line at the end of a turn's final message: a verdict clause
(done / not done / partly done), elapsed time, edited files with line
deltas, commands run, messages sent, the turn number, and tokens used
this turn. The clause transport is the owner's choice on the dedicated
Task-end line settings screen
(``platforms.telegram.task_end_line_transport``): ``llm`` makes one
extra auxiliary call per qualifying turn; ``offline`` makes no model
call at all — the clause comes from the counted facts plus the Drain3
offline template miner (``agent/log_summarizer.py``) over the final
reply. The CLI turn summary (``agent/turn_summary.py``,
``display.turn_summary``) is untouched; this is the Telegram broadening
of the same accounting, reusing its collector for the edit/command tally.

Gates (all must hold, checked in :func:`task_end_gates_pass` plus the
caller's platform/silence/bot-peer checks): the Beta is on, the turn had
at least 4 counted steps (tool calls + assistant messages — a plain
"hi"/"hi" exchange never qualifies), and it either ran at least one tool
call or took at least 30 seconds. A turn that ended in a hard error with
no tool work gets no line; the error message stands alone. A failed
verdict call omits only the clause — the counted facts still show.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from agent.turn_summary import TurnSummaryCollector, format_elapsed

logger = logging.getLogger(__name__)

MIN_COUNTED_STEPS = 4
MIN_TOOLLESS_SECONDS = 30.0
_VERDICT_TIMEOUT_SECONDS = 20.0
_VERDICT_MAX_TOKENS = 120
_CLAUSE_MAX_CHARS = 160
_VERDICT_RE = re.compile(r"^(Done|Not done|Partly done):\s*(.+)$")


def task_end_line_enabled(user_config: dict[str, Any] | None, platform_key: str | None = None) -> bool:
    """True only on Telegram when ``platforms.telegram.task_end_line`` is on.

    A Beta, off by default. Defensive reads only — a malformed config
    reads as off, never raises (same shape as ``footer_badges_enabled``).
    """
    if str(platform_key or "") != "telegram":
        return False
    platforms = (user_config or {}).get("platforms") if isinstance(user_config, dict) else None
    telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
    return bool(telegram.get("task_end_line", False)) if isinstance(telegram, dict) else False


TASK_END_TRANSPORTS = ("llm", "offline")


def task_end_line_transport(user_config: dict[str, Any] | None) -> str:
    """Verdict-clause transport: ``llm`` (one extra auxiliary call, the
    historical default) or ``offline`` (Drain3 template mining, no model
    call). Anything unrecognised reads as ``llm`` — never raises."""
    platforms = (user_config or {}).get("platforms") if isinstance(user_config, dict) else None
    telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
    value = telegram.get("task_end_line_transport") if isinstance(telegram, dict) else None
    return value if value in TASK_END_TRANSPORTS else "llm"


@dataclass(frozen=True)
class TaskEndStats:
    """Counted facts of one finished turn, from its own message rows."""

    elapsed_seconds: float
    tool_calls: int
    assistant_messages: int
    messages_sent: int
    edited_files: int
    lines_added: int
    lines_removed: int
    has_line_deltas: bool
    commands: int
    turn_number: int
    tokens: Optional[int]  # this turn only; None when the runtime reported no delta

    @property
    def counted_steps(self) -> int:
        return self.tool_calls + self.assistant_messages


def _turn_slice(agent_result: dict[str, Any], history: list[Any]) -> list[dict[str, Any]]:
    """This turn's message rows: the exported user anchor when it still
    points at the turn's user row, else the history-offset slice (the
    same boundary the failed-turn notice uses)."""
    messages = [m for m in (agent_result.get("messages") or []) if isinstance(m, dict)]
    anchor = agent_result.get("current_turn_user_idx")
    if type(anchor) is int and 0 <= anchor < len(messages) and messages[anchor].get("role") == "user":
        return messages[anchor:]
    offset = agent_result.get("history_offset")
    if type(offset) is not int or offset < 0:
        offset = len(history or [])
    from gateway.media_repair import _current_turn_messages

    return _current_turn_messages(messages, offset)


def _tool_result_is_error(content: Any) -> bool:
    """Whether a tool row's result reports failure, so the tally skips it
    the way the CLI collector skips ``is_error`` completions."""
    if isinstance(content, dict):
        return bool(content.get("error"))
    if not isinstance(content, str):
        return False
    text = content.strip()
    if text.startswith("{"):
        try:
            payload = json.loads(text, strict=False)
        except ValueError:
            return False
        return isinstance(payload, dict) and bool(payload.get("error")) and not payload.get("diff")
    return text.lower().startswith(("error:", "error -", "failed:"))


def _turn_tokens(agent_result: dict[str, Any]) -> Optional[int]:
    """Tokens used THIS turn from the runner's before/after delta stamp.

    ``input_tokens``/``total_tokens`` on the result are session-cumulative
    counters, never a per-turn figure, so they are not read here. A
    runtime that stamped no delta yields None and the segment is omitted
    rather than guessed."""
    incoming = agent_result.get("_turn_input_tokens")
    outgoing = agent_result.get("_turn_output_tokens")
    if type(incoming) is int and type(outgoing) is int and incoming >= 0 and outgoing >= 0:
        total = incoming + outgoing
        return total if total > 0 else None
    return None


def collect_task_end_stats(
    agent_result: dict[str, Any], history: list[Any] | None, elapsed_seconds: float,
) -> TaskEndStats:
    """Count the turn's steps and work from its message rows."""
    from gateway.media_repair import tool_name_by_call_id
    from session_rules.turns import flatten_message_text

    rows = _turn_slice(agent_result, history or [])
    assistant = [m for m in rows if m.get("role") == "assistant"]
    tool_calls = sum(len(m.get("tool_calls") or []) for m in assistant)
    tool_rows = [m for m in rows if m.get("role") in ("tool", "function")]
    if tool_calls == 0:
        tool_calls = len(tool_rows)
    messages_sent = sum(1 for m in assistant if flatten_message_text(m.get("content")).strip())

    collector = TurnSummaryCollector()
    names = tool_name_by_call_id(rows)
    for row in tool_rows:
        call_id = str(row.get("tool_call_id") or row.get("call_id") or "")
        name = names.get(call_id) or str(row.get("name") or "")
        collector.record_tool(
            name, result=row.get("content"), is_error=_tool_result_is_error(row.get("content")),
        )
    tally = collector.tally
    edited_files = sum((tally.verbs.get("edited") or {}).values())
    commands = sum((tally.verbs.get("ran") or {}).values())

    prior_turns = sum(
        1 for m in (history or [])
        if isinstance(m, dict) and m.get("role") == "user" and m.get("display_kind") != "steer"
    )
    return TaskEndStats(
        elapsed_seconds=max(float(elapsed_seconds or 0.0), 0.0),
        tool_calls=tool_calls,
        assistant_messages=len(assistant),
        messages_sent=messages_sent,
        edited_files=edited_files,
        lines_added=tally.lines_added,
        lines_removed=tally.lines_removed,
        has_line_deltas=tally.has_line_deltas,
        commands=commands,
        turn_number=prior_turns + 1,
        tokens=_turn_tokens(agent_result),
    )


def task_end_gates_pass(stats: TaskEndStats, *, failed: bool, interrupted: bool) -> bool:
    """The locked display gates (the Beta/platform checks are the caller's)."""
    if stats.counted_steps < MIN_COUNTED_STEPS:
        return False
    if stats.tool_calls < 1 and stats.elapsed_seconds < MIN_TOOLLESS_SECONDS:
        return False
    # Hard error / interruption with no tool work: the error stands alone.
    if (failed or interrupted) and stats.tool_calls < 1:
        return False
    return True


def format_task_end_line(stats: TaskEndStats, verdict_clause: str = "") -> str:
    """The one line: verdict clause first, then the counted facts."""
    segments: list[str] = []
    clause = " ".join(str(verdict_clause or "").split()).strip()
    if clause:
        segments.append(clause)
    segments.append(format_elapsed(stats.elapsed_seconds))
    if stats.edited_files:
        edited = f"edited {stats.edited_files} file" + ("s" if stats.edited_files != 1 else "")
        if stats.has_line_deltas:
            edited += f" +{stats.lines_added} -{stats.lines_removed}"
        segments.append(edited)
    if stats.commands:
        segments.append(f"ran {stats.commands} command" + ("s" if stats.commands != 1 else ""))
    if stats.messages_sent:
        segments.append(
            f"{stats.messages_sent} message" + ("s" if stats.messages_sent != 1 else "") + " sent"
        )
    segments.append(f"turn {stats.turn_number}")
    if stats.tokens:
        segments.append(f"{stats.tokens:,} tokens")
    return "— " + " · ".join(segments)


_VERDICT_SYSTEM = (
    "You write the verdict clause for a chat agent's turn-end line. "
    "Reply with exactly one line in one of these forms:\n"
    "Done: <what was completed, one short factual clause>\n"
    "Not done: <what failed or was not completed, one short factual clause>\n"
    "Partly done: <completed part>; pending: <remaining part>\n"
    "State only what the evidence shows. No guarantee language, no "
    "\"successfully\", no promise that anything will work. No markdown, "
    "no extra lines."
)


def _parse_verdict(text: Any) -> str:
    """The validated one-line clause, or "" when the reply is unusable."""
    line = " ".join(str(text or "").split()).strip().strip("`*_")
    match = _VERDICT_RE.match(line)
    if not match:
        return ""
    clause = match.group(2).strip().rstrip(".")
    if not clause:
        return ""
    if len(clause) > _CLAUSE_MAX_CHARS:
        clause = clause[: _CLAUSE_MAX_CHARS - 1].rstrip() + "…"
    return f"{match.group(1)}: {clause}"


def verdict_clause(
    *, request_text: str, final_response: str, stats: TaskEndStats,
    failed: bool, interrupted: bool,
    caller: Optional[Callable[..., Any]] = None,
) -> str:
    """One auxiliary call for the verdict clause; "" on any failure.

    Runs on the auxiliary direct caller (task ``task_end_line``, pin-able
    via ``auxiliary.task_end_line`` in config.yaml) with only the request,
    the final reply excerpt, and the counted facts — no system prompt,
    memory, tools, or session history.
    """
    if caller is None:
        from agent.auxiliary_client import call_llm

        caller = call_llm
    facts = (
        f"tool calls: {stats.tool_calls}; assistant messages: {stats.assistant_messages}; "
        f"edited files: {stats.edited_files}; commands run: {stats.commands}; "
        f"turn failed: {bool(failed)}; turn interrupted: {bool(interrupted)}"
    )
    user = (
        f"Request:\n{str(request_text or '')[:2000]}\n\n"
        f"Final reply:\n{str(final_response or '')[:3000]}\n\n"
        f"Counted facts: {facts}"
    )
    try:
        response = caller(
            task="task_end_line",
            messages=[
                {"role": "system", "content": _VERDICT_SYSTEM},
                {"role": "user", "content": user},
            ],
            max_tokens=_VERDICT_MAX_TOKENS,
            temperature=None,
            timeout=_VERDICT_TIMEOUT_SECONDS,
            reasoning_config={"enabled": False},
        )
        content = response.choices[0].message.content
    except Exception:
        logger.debug("task-end verdict call failed; clause omitted", exc_info=True)
        return ""
    return _parse_verdict(content)


def offline_verdict_clause(
    *, final_response: str, stats: TaskEndStats,
    failed: bool, interrupted: bool,
) -> str:
    """Verdict clause with NO model call: Drain3 offline template mining.

    The done / not-done / partly-done word comes from the turn's own
    failed/interrupted flags; the subject is the top mined template of
    the final reply (``agent.log_summarizer.summarize_records``, the
    same offline Drain engine the log summary uses), masked tokens
    dropped. When the reply yields no usable template the subject is
    the counted work itself. This is a template of what the reply said,
    not a semantic judgement — that is the honest limit of offline.
    """
    if failed:
        word = "Not done"
    elif interrupted:
        word = "Partly done"
    else:
        word = "Done"
    subject = ""
    lines = [line.strip() for line in str(final_response or "").splitlines()
             if line.strip()]
    if lines:
        try:
            from agent.log_summarizer import summarize_records

            summary = summarize_records(lines[:200], top_n=1)
            if summary.groups:
                template = summary.groups[0].template or summary.groups[0].sample
                subject = " ".join(
                    token for token in str(template).split()
                    if token != "<*>"
                ).strip("`*_#>- ").rstrip(".")
        except Exception:
            logger.debug("offline task-end clause mining failed", exc_info=True)
            subject = ""
    if not subject:
        work = []
        if stats.edited_files:
            work.append(f"edited {stats.edited_files} file"
                        + ("s" if stats.edited_files != 1 else ""))
        if stats.commands:
            work.append(f"ran {stats.commands} command"
                        + ("s" if stats.commands != 1 else ""))
        if stats.tool_calls:
            work.append(f"{stats.tool_calls} tool call"
                        + ("s" if stats.tool_calls != 1 else ""))
        subject = ", ".join(work) or "turn finished"
    if len(subject) > _CLAUSE_MAX_CHARS:
        subject = subject[: _CLAUSE_MAX_CHARS - 1].rstrip() + "…"
    return f"{word}: {subject}"


async def maybe_task_end_line(
    *, user_config: dict[str, Any] | None, platform_key: str | None,
    agent_result: dict[str, Any], history: list[Any] | None,
    elapsed_seconds: float, request_text: str, final_response: str,
    caller: Optional[Callable[..., Any]] = None,
) -> str:
    """The task-end line for a finished Telegram turn, or "" when gated out.

    Never raises: any failure in counting or in the verdict call degrades
    to no line / no clause, never to a broken turn.
    """
    try:
        if not task_end_line_enabled(user_config, platform_key):
            return ""
        stats = collect_task_end_stats(agent_result, history, elapsed_seconds)
        failed = bool(agent_result.get("failed"))
        interrupted = bool(agent_result.get("interrupted"))
        if not task_end_gates_pass(stats, failed=failed, interrupted=interrupted):
            return ""
        if task_end_line_transport(user_config) == "offline":
            # Offline transport: no auxiliary call, ever. Drain3 mining
            # is CPU-only over at most 200 reply lines.
            clause = offline_verdict_clause(
                final_response=final_response, stats=stats,
                failed=failed, interrupted=interrupted,
            )
        else:
            clause = await asyncio.to_thread(
                verdict_clause,
                request_text=request_text, final_response=final_response,
                stats=stats, failed=failed, interrupted=interrupted, caller=caller,
            )
        return format_task_end_line(stats, clause)
    except Exception:
        logger.warning("task-end line build failed; line omitted", exc_info=True)
        return ""
