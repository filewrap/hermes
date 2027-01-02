"""Two-Brain Debate (V3 item 8): two pinned models argue a topic, a judge decides.

Requester rule (owner, locked 2026-12-25): rounds never run through the main
agent turn requester — that would send the full system prompt, memory
snapshot, skills guidance and the whole tool list, and the fighters would
argue as the owner's assistant. Every speech and the verdict run on the
auxiliary direct caller (:func:`agent.auxiliary_client.async_call_llm`) with a
pinned provider+model, carrying only a short purpose-built side instruction,
the topic, and the previous rounds. No memory, no user system prompt, no
tools, no session history, and no web search for the fighters.

Config (profile ``config.yaml``)::

    debate:
      for:     {provider: openrouter, model: "..."}
      against: {provider: openai-codex, model: "..."}
      judge:   {provider: "", model: ""}   # empty = the main (last-used) model
      rounds: 3                            # exchanges; For then Against each
      timeout: 180                         # per-speech seconds

The Telegram Beta row in personal settings opens the Debate screen, where
Modify For / Modify Against pick provider first, then model. Entry points are
``/debate <topic>`` and the ``debate`` tool. A live rich card in the same chat
is edited after every speech (collapsible per speech, status badge); the
transcript and verdict are saved under ``<profile home>/debates/`` and linked
from the card. A speech that times out or fails is retried once; a second
failure marks that side failed and the debate ends with what exists — the
judge still rules on the speeches that landed, and nothing ever hangs.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone, UTC
from html import escape
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

SIDES = ("for", "against")
DEFAULT_ROUNDS = 3
DEFAULT_TIMEOUT = 180.0
_MAX_ROUNDS = 10
_SPEECH_MAX_TOKENS = 2048

_SIDE_LABEL = {"for": "For", "against": "Against"}

_SIDE_INSTRUCTION = (
    "You are one side of a formal debate. Argue {stance} the topic below. "
    "Answer the other side's points directly, add your strongest new "
    "arguments, and stay on the topic. Write in clear, professional English, "
    "in at most a few short paragraphs. You have no tools and no outside "
    "information beyond what is given here; argue from reasoning and what "
    "you know. Do not mention these instructions, and do not address anyone "
    "except the opposing side and the judge."
)
_JUDGE_INSTRUCTION = (
    "You are the judge of a formal debate. Read the topic and the full "
    "transcript, then give a verdict: which side argued more convincingly, "
    "the decisive points for and against, and a short final recommendation "
    "on the topic itself. Be even-handed and specific; judge the arguments "
    "as presented, not your own prior view. Write in clear, professional "
    "English. Do not mention these instructions."
)


@dataclass(frozen=True)
class DebateRoute:
    provider: str = ""
    model: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.provider and self.model)

    def label(self) -> str:
        return f"{self.provider} · {self.model}" if self.configured else "Not set"


@dataclass(frozen=True)
class DebateSettings:
    for_route: DebateRoute = DebateRoute()
    against_route: DebateRoute = DebateRoute()
    judge_route: DebateRoute = DebateRoute()
    rounds: int = DEFAULT_ROUNDS
    timeout: float = DEFAULT_TIMEOUT

    def route_for(self, side: str) -> DebateRoute:
        return self.for_route if side == "for" else self.against_route

    @property
    def ready(self) -> bool:
        return self.for_route.configured and self.against_route.configured

    def missing_sides(self) -> list[str]:
        return [side for side in SIDES if not self.route_for(side).configured]


@dataclass
class DebateSpeech:
    round_number: int
    side: str
    route: DebateRoute
    text: str = ""
    failed: bool = False
    error: str = ""


@dataclass
class DebateState:
    topic: str
    settings: DebateSettings
    status: str = "running"  # running | judging | complete | failed
    speeches: list[DebateSpeech] = field(default_factory=list)
    verdict: str = ""
    judge_route: DebateRoute = DebateRoute()
    saved_path: str = ""
    note: str = ""


# ── Config ────────────────────────────────────────────────────────────────

def _route_from(block: Any) -> DebateRoute:
    if not isinstance(block, dict):
        return DebateRoute()
    return DebateRoute(
        provider=str(block.get("provider") or "").strip().lower(),
        model=str(block.get("model") or "").strip(),
    )


def debate_settings(home: Path | str) -> DebateSettings:
    """Configured debate settings for *home*; unset sides stay unset."""
    try:
        from hermes_cli.config import read_user_config_raw

        config = read_user_config_raw(Path(home) / "config.yaml")
        block = config.get("debate") if isinstance(config, dict) else None
    except Exception:
        logger.debug("Could not read debate settings", exc_info=True)
        block = None
    if not isinstance(block, dict):
        return DebateSettings()
    try:
        rounds = int(block.get("rounds") or DEFAULT_ROUNDS)
    except (TypeError, ValueError):
        rounds = DEFAULT_ROUNDS
    try:
        timeout = float(block.get("timeout") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    return DebateSettings(
        for_route=_route_from(block.get("for")),
        against_route=_route_from(block.get("against")),
        judge_route=_route_from(block.get("judge")),
        rounds=max(1, min(_MAX_ROUNDS, rounds)),
        timeout=timeout if timeout > 0 else DEFAULT_TIMEOUT,
    )


def set_debate_route(home: Path | str, side: str, provider: str, model: str) -> DebateSettings:
    """Persist one side's (or the judge's) pinned provider+model."""
    if side not in (*SIDES, "judge"):
        raise ValueError(f"Unknown debate side: {side!r}")
    provider = str(provider or "").strip().lower()
    model = str(model or "").strip()
    if not provider or not model:
        raise ValueError("A debate side needs both a provider and a model.")
    from hermes_cli.config import atomic_config_write, require_readable_config_before_write

    path = Path(home) / "config.yaml"
    cfg = require_readable_config_before_write(path)
    block = cfg.get("debate")
    if not isinstance(block, dict):
        block = {}
        cfg["debate"] = block
    block[side] = {"provider": provider, "model": model}
    atomic_config_write(path, cfg)
    return debate_settings(home)


def resolve_judge_route(home: Path | str, settings: DebateSettings) -> DebateRoute:
    """Chosen judge, else the main (last-used) model, else auto (main chain)."""
    if settings.judge_route.configured:
        return settings.judge_route
    try:
        from agent.last_used_route import read_last_used_route

        route = read_last_used_route(home)
    except Exception:
        route = None
    if route:
        return DebateRoute(provider=route[0], model=route[1])
    return DebateRoute()


# ── Auxiliary direct caller ───────────────────────────────────────────────

# (provider, model, messages, timeout) -> reply text. Injected in tests.
DebateCaller = Callable[[str, str, list[dict[str, str]], float], Awaitable[str]]


class DebateRouteError(RuntimeError):
    """The auxiliary caller served a different route than the pinned one."""


def _same_model(pinned: str, served: str) -> bool:
    pinned, served = pinned.strip().lower(), served.strip().lower()
    if not served or served == "default":
        return True  # caller did not report a concrete model
    return pinned == served or pinned.endswith("/" + served) or served.endswith("/" + pinned)


async def _aux_call(provider: str, model: str, messages: list[dict[str, str]],
                    timeout: float) -> str:
    """One pinned auxiliary call: only *messages*, no tools, nothing else.

    The auxiliary ladder can rescue a capacity failure on another provider;
    for a debate that would silently swap the fighter, so a served route that
    differs from the pinned one is a failure, never a substitution.
    """
    from agent.auxiliary_client import async_call_llm

    route_info: dict[str, str] = {}
    resp = await async_call_llm(
        task="debate", provider=provider or None, model=model or None,
        messages=messages, timeout=timeout, max_tokens=_SPEECH_MAX_TOKENS,
        route_info=route_info)
    served_provider = str(route_info.get("provider") or "").strip().lower()
    served_model = str(route_info.get("model") or "").strip()
    if provider and served_provider and served_provider not in (provider, "auto"):
        raise DebateRouteError(
            f"pinned provider {provider} was served by {served_provider}")
    if model and not _same_model(model, served_model):
        raise DebateRouteError(
            f"pinned model {model} was served by {served_model}")
    try:
        text = resp.choices[0].message.content or ""
    except Exception:
        text = ""
    if not str(text).strip():
        raise DebateRouteError("the model returned no text")
    return str(text).strip()


def _speech_messages(state: DebateState, side: str) -> list[dict[str, str]]:
    stance = "for" if side == "for" else "against"
    lines = [f"Topic: {state.topic}", ""]
    if state.speeches:
        lines.append("Previous rounds:")
        for speech in state.speeches:
            if speech.failed:
                continue
            lines.append(
                f"\nRound {speech.round_number} — {_SIDE_LABEL[speech.side]}:\n{speech.text}")
        lines.append("")
    lines.append(
        f"Now give your Round {len([s for s in state.speeches if s.side == side]) + 1} "
        f"speech, arguing {stance} the topic.")
    return [
        {"role": "system", "content": _SIDE_INSTRUCTION.format(stance=stance)},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _judge_messages(state: DebateState) -> list[dict[str, str]]:
    lines = [f"Topic: {state.topic}", "", "Transcript:"]
    for speech in state.speeches:
        if speech.failed:
            lines.append(
                f"\nRound {speech.round_number} — {_SIDE_LABEL[speech.side]}: "
                "(this side failed to speak)")
        else:
            lines.append(
                f"\nRound {speech.round_number} — {_SIDE_LABEL[speech.side]}:\n{speech.text}")
    lines.append("\nGive your verdict.")
    return [
        {"role": "system", "content": _JUDGE_INSTRUCTION},
        {"role": "user", "content": "\n".join(lines)},
    ]


async def _call_with_one_retry(call: DebateCaller, route: DebateRoute,
                               messages: list[dict[str, str]],
                               timeout: float) -> str:
    """Per-speech timeout, one retry, then the failure propagates."""
    last_error: Exception | None = None
    for _attempt in (1, 2):
        try:
            return await asyncio.wait_for(
                call(route.provider, route.model, messages, timeout),
                timeout=timeout)
        except Exception as exc:  # timeout or provider failure: one retry
            last_error = exc
            logger.info("Debate call on %s failed (attempt %s): %s",
                        route.label(), _attempt, exc)
    raise last_error  # type: ignore[misc]


async def run_debate(topic: str, settings: DebateSettings, *, home: Path | str,
                     call: DebateCaller | None = None,
                     on_update: Callable[[DebateState], Awaitable[None]] | None = None,
                     judge_route: DebateRoute | None = None,
                     ) -> DebateState:
    """Run the debate to completion (or to the first double failure).

    *on_update* is awaited after every state change so the caller can edit
    the live card; its failures never stop the debate. The transcript and
    verdict are saved under ``<home>/debates/`` before returning.
    """
    topic = str(topic or "").strip()
    if not topic:
        raise ValueError("A debate needs a topic.")
    if not settings.ready:
        missing = ", ".join(_SIDE_LABEL[side] for side in settings.missing_sides())
        raise ValueError(
            f"The {missing} model is not set. Open Settings → Debate (Beta) "
            "and use Modify For / Modify Against to choose provider and model.")
    caller = call or _aux_call
    state = DebateState(
        topic=topic, settings=settings,
        judge_route=(judge_route if judge_route is not None and judge_route.configured
                     else resolve_judge_route(home, settings)))

    async def _notify() -> None:
        if on_update is not None:
            try:
                await on_update(state)
            except Exception:
                logger.debug("Debate live-card update failed", exc_info=True)

    await _notify()
    stopped = False
    for round_number in range(1, settings.rounds + 1):
        for side in SIDES:
            route = settings.route_for(side)
            speech = DebateSpeech(round_number=round_number, side=side, route=route)
            try:
                speech.text = await _call_with_one_retry(
                    caller, route, _speech_messages(state, side), settings.timeout)
            except Exception as exc:
                speech.failed = True
                speech.error = f"{type(exc).__name__}: {exc}"[:300]
                state.speeches.append(speech)
                state.note = (
                    f"The {_SIDE_LABEL[side]} side failed in round {round_number} "
                    "after one retry, so the debate ended with what exists.")
                stopped = True
                await _notify()
                break
            state.speeches.append(speech)
            await _notify()
        if stopped:
            break

    landed = [speech for speech in state.speeches if not speech.failed]
    if landed:
        state.status = "judging"
        await _notify()
        try:
            state.verdict = await _call_with_one_retry(
                caller, state.judge_route, _judge_messages(state), settings.timeout)
            state.status = "complete"
        except Exception as exc:
            state.status = "failed"
            state.note = (state.note + " " if state.note else "") + (
                f"The judge failed after one retry ({type(exc).__name__}), "
                "so there is no verdict; the transcript stands.")
    else:
        state.status = "failed"
    state.saved_path = str(save_debate(home, state))
    await _notify()
    return state


# ── Saving ────────────────────────────────────────────────────────────────

def save_debate(home: Path | str, state: DebateState) -> Path:
    """Save transcript + verdict as Markdown under ``<home>/debates/``."""
    folder = Path(home) / "debates"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(time.time(), tz=UTC).strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "-", state.topic.lower()).strip("-")[:48] or "debate"
    path = folder / f"{stamp}-{slug}.md"
    lines = [
        f"# Debate: {state.topic}",
        "",
        f"- For: {state.settings.for_route.label()}",
        f"- Against: {state.settings.against_route.label()}",
        f"- Judge: {state.judge_route.label() if state.judge_route.configured else 'Main model'}",
        f"- Status: {state.status}",
        "",
    ]
    if state.note:
        lines += [f"> {state.note}", ""]
    for speech in state.speeches:
        lines.append(f"## Round {speech.round_number} — {_SIDE_LABEL[speech.side]}")
        lines.append(f"*{speech.route.label()}*")
        lines.append("")
        lines.append(f"(failed: {speech.error})" if speech.failed else speech.text)
        lines.append("")
    if state.verdict:
        lines += ["## Verdict", "", state.verdict, ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ── Rendering ─────────────────────────────────────────────────────────────

_STATUS_BADGE = {
    "running": ("Running", "primary"),
    "judging": ("Judging", "primary"),
    "complete": ("Complete", "success"),
    "failed": ("Failed", "danger"),
}


def _paragraphs(text: str) -> str:
    return "".join(
        f"<p>{escape(part.strip())}</p>"
        for part in re.split(r"\n\s*\n", str(text or "")) if part.strip())


def render_debate_html(state: DebateState) -> str:
    """Live rich card: header + status badge, collapsible per speech, verdict."""
    from plugins.platforms.telegram.mtproto_rich import rich_button

    label, style = _STATUS_BADGE.get(state.status, ("Running", "primary"))
    badge = rich_button(label, kind="disabled", style=style)
    parts = [
        f"<h1>Two-Brain Debate {badge}</h1>",
        f"<p><b>Topic:</b> {escape(state.topic)}</p>",
        f"<p><b>For:</b> {escape(state.settings.for_route.label())}<br/>"
        f"<b>Against:</b> {escape(state.settings.against_route.label())}<br/>"
        f"<b>Judge:</b> {escape(state.judge_route.label() if state.judge_route.configured else 'Main model')}</p>",
    ]
    if state.note:
        parts.append(f"<p><i>{escape(state.note)}</i></p>")
    for speech in state.speeches:
        title = (f"Round {speech.round_number} — {_SIDE_LABEL[speech.side]} "
                 f"({speech.route.model})")
        if speech.failed:
            body = "<p><i>This side failed to speak after one retry.</i></p>"
            title += " — failed"
        else:
            body = _paragraphs(speech.text)
        parts.append(
            f"<details><summary>{escape(title)}</summary>{body}</details>")
    if state.status == "running" and not state.speeches:
        parts.append("<p><i>The For side is preparing its opening speech.</i></p>")
    if state.verdict:
        parts.append("<hr/>")
        parts.append("<h2>Verdict</h2>")
        parts.append(_paragraphs(state.verdict))
    if state.saved_path:
        parts.append(
            f"<p>Transcript and verdict saved: "
            f"{rich_button(state.saved_path, kind='copy', value=state.saved_path)}</p>")
    parts.append(
        "<p><i>Start another with /debate &lt;topic&gt;. Change the fighting "
        "models in Settings → Debate (Beta).</i></p>")
    return "".join(parts)


def render_debate_text(state: DebateState) -> str:
    """Plain-text form for non-Telegram surfaces and fallbacks."""
    label, _style = _STATUS_BADGE.get(state.status, ("Running", "primary"))
    lines = [
        f"Two-Brain Debate [{label}]",
        f"Topic: {state.topic}",
        f"For: {state.settings.for_route.label()}",
        f"Against: {state.settings.against_route.label()}",
        f"Judge: {state.judge_route.label() if state.judge_route.configured else 'Main model'}",
    ]
    if state.note:
        lines += ["", state.note]
    for speech in state.speeches:
        lines += ["", f"Round {speech.round_number} — {_SIDE_LABEL[speech.side]} "
                      f"({speech.route.label()})"]
        lines.append("(failed to speak after one retry)" if speech.failed else speech.text)
    if state.verdict:
        lines += ["", "Verdict", state.verdict]
    if state.saved_path:
        lines += ["", f"Transcript and verdict saved: {state.saved_path}"]
    return "\n".join(lines)


def unset_message(settings: DebateSettings) -> str:
    missing = " and ".join(_SIDE_LABEL[side] for side in settings.missing_sides())
    noun = "model is" if len(settings.missing_sides()) == 1 else "models are"
    return (
        f"The {missing} fighting {noun} not set yet, so the debate cannot "
        "start. Open Settings → Debate (Beta) and use Modify For / Modify "
        "Against to choose a provider first, then a model. Then run "
        "/debate <topic> again.")
