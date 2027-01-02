#!/usr/bin/env python3
"""debate — Two-Brain Debate tool for the main model (V3 item 8).

When the user asks for a debate in plain words, the main model calls this
tool with the topic. The pinned For/Against models (Settings → Debate (Beta)
on Telegram: Modify For / Modify Against, provider first then model) argue
over alternating rounds and a judge — the chosen judge model, else this
main model — gives the verdict. Rounds run on the auxiliary direct caller
only: side instruction + topic + previous rounds, no memory, no system
prompt, no tools, no session history, no web search (gateway/debate.py).

On Telegram a live rich card is sent in the same chat and edited after every
speech; elsewhere the full transcript and verdict return as the tool result.
The transcript and verdict are saved under ``<profile home>/debates/``.
"""

import logging
from types import SimpleNamespace
from typing import Any, Optional

from tools.registry import registry, tool_error, tool_result

logger = logging.getLogger(__name__)


def _telegram_card():
    """``(dispatch, source)`` for live-card send/edit, or ``(None, None)``.

    ``dispatch(make_coro)`` runs an adapter coroutine on the gateway loop
    from this tool's worker thread (the telegram_client/live_voice shape).
    """
    try:
        from gateway.config import Platform
        from gateway.session_context import get_session_env
        from model_tools import _run_async
        from tools.send_message_senders import _live_adapter
        from tools.send_message_tool import _dispatch_on_gateway_loop

        if (get_session_env("HERMES_SESSION_PLATFORM", "") or "").strip().lower() != "telegram":
            return None, None
        chat_id = (get_session_env("HERMES_SESSION_CHAT_ID", "") or "").strip()
        if not chat_id:
            return None, None
        runner, adapter = _live_adapter(Platform.TELEGRAM)
        if runner is None or adapter is None:
            return None, None
        source = SimpleNamespace(
            chat_id=chat_id,
            thread_id=(get_session_env("HERMES_SESSION_THREAD_ID", "") or "").strip() or None)

        def dispatch(make_coro):
            return _run_async(_dispatch_on_gateway_loop(
                runner, lambda: make_coro(adapter), "Debate card dispatch failed"))

        return dispatch, source
    except Exception:
        logger.debug("Debate live card unavailable", exc_info=True)
        return None, None


def debate(topic: Any = None, rounds: Any = None, parent_agent: Any = None) -> str:
    """Run a Two-Brain Debate on *topic* and return transcript + verdict."""
    topic_text = str(topic or "").strip()
    if not topic_text:
        return tool_error("debate needs a topic: pass topic=<what to debate>.")
    from gateway.debate import (
        DebateRoute, DebateSettings, DebateState, debate_settings,
        render_debate_html, render_debate_text, resolve_judge_route,
        run_debate, unset_message,
    )
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    settings = debate_settings(home)
    if rounds is not None:
        try:
            settings = DebateSettings(
                for_route=settings.for_route, against_route=settings.against_route,
                judge_route=settings.judge_route,
                rounds=max(1, min(10, int(rounds))), timeout=settings.timeout)
        except (TypeError, ValueError):
            return tool_error("rounds must be a whole number.")
    if not settings.ready:
        # Ask, and point at the screen — never invent fighting models.
        return tool_error(unset_message(settings), status="unavailable")

    judge = resolve_judge_route(home, settings)
    if not settings.judge_route.configured:
        provider = str(getattr(parent_agent, "provider", "") or "").strip().lower()
        model = str(getattr(parent_agent, "model", "") or "").strip()
        if provider and provider != "auto" and model:
            judge = DebateRoute(provider=provider, model=model)

    dispatch, source = _telegram_card()
    message_id: Optional[str] = None
    if dispatch is not None:
        initial = DebateState(topic=topic_text, settings=settings, judge_route=judge)
        try:
            message_id = dispatch(lambda adapter: adapter.send_command_card(
                source=source, html=render_debate_html(initial)))
        except Exception:
            logger.debug("Debate card send failed", exc_info=True)
            message_id = None
        if not (isinstance(message_id, str) and message_id.isdigit()):
            message_id = None

    async def _on_update(state) -> None:
        if dispatch is None or not message_id:
            return
        html = render_debate_html(state)

        async def _edit(adapter):
            return await adapter.edit_command_card(
                source=source, message_id=message_id, html=html)

        # on_update runs inside the debate coroutine (tool worker thread);
        # hop to the gateway loop through the same dispatch as the send.
        import asyncio

        await asyncio.to_thread(dispatch, _edit)

    from model_tools import _run_async

    try:
        state = _run_async(run_debate(
            topic_text, settings, home=home, on_update=_on_update,
            judge_route=judge))
    except Exception as exc:
        logger.exception("Debate tool run failed")
        return tool_error(f"debate failed: {type(exc).__name__}: {exc}",
                          status="unavailable")
    return tool_result({
        "status": state.status,
        "topic": state.topic,
        "for": settings.for_route.label(),
        "against": settings.against_route.label(),
        "judge": judge.label() if judge.configured else "Main model",
        "verdict": state.verdict,
        "saved_path": state.saved_path,
        "live_card": bool(message_id),
        "transcript": render_debate_text(state),
    })


DEBATE_SCHEMA = {
    "name": "debate",
    "description": (
        "Run a Two-Brain Debate between the pinned For and Against models. "
        "The pinned models (chosen by the user in Settings → Debate (Beta), "
        "provider first then model) argue the topic over alternating rounds "
        "and a judge gives the "
        "verdict. Use it when the user asks for a debate, two models arguing, "
        "or a for/against examination of a decision. The fighters see only "
        "the topic and previous rounds — no memory, tools, or web search. On "
        "Telegram a live card in this chat is edited after every speech. If "
        "the fighting models are not set, the tool says so: tell the user to "
        "open Settings → Debate (Beta) and use Modify For / Modify Against. "
        "Returns the verdict, the saved transcript path, and the transcript."
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["topic"],
        "properties": {
            "topic": {
                "type": "string",
                "description": "The exact topic or decision to debate, in one clear sentence.",
            },
            "rounds": {
                "type": "integer",
                "description": "Exchanges to run (For then Against each). Omit for the configured default.",
            },
        },
    },
}

registry.register(
    name="debate",
    toolset="debate",
    schema=DEBATE_SCHEMA,
    handler=lambda args, **kw: debate(
        topic=args.get("topic"), rounds=args.get("rounds"),
        parent_agent=kw.get("parent_agent")),
    emoji="⚖️",
    search_hint="debate two models argue for against verdict judge",
)
