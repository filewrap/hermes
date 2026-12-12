"""Live voice tool: Hermes joins/leaves a Telegram group voice chat.

Tools first, commands second: when the owner says "join the VC and talk
to us", Hermes calls this tool itself. /live and /live stop are the
manual equivalents. Gemini Live is only ears and mouth inside the
call; joining, leaving, memory and decisions stay in Hermes.
"""
from __future__ import annotations

import inspect
import json
import re
import secrets
import time
from datetime import datetime, timedelta
import logging
from typing import Any

from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session_context import get_session_env
from plugins.platforms.telegram.live_voice import LiveVoiceError, get_manager
from tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

LIVE_VOICE_SCHEMA = {
    "name": "live_voice",
    "description": (
        "Join, leave, or check this chat's Telegram voice chat (VC). "
        "You CAN join the VC: whenever the user asks "
        "you to come to the voice chat and talk — in any language, e.g. "
        "'join the VC', 'VC pe aake baat kar', 'voice chat mein aao' — call "
        "action=join immediately; never reply that you have no VC access or "
        "can only text. Joining starts the live voice pipeline: you hear "
        "and speak in the call. If asked to leave and come back / rejoin "
        "('leave karke dubara aa'), use action=rejoin ONCE — never "
        "sequence leave, status, join yourself. Use action=leave to stop "
        "and leave the call. Use action=status to check whether live voice "
        "is active or what blocks it. Use action=call only in a private DM "
        "with the owner, to call them directly for a live voice "
        "conversation. Use action=schedule with operation=add and when "
        "(for example 'in 30m', 'tomorrow 18:30', or an ISO datetime) to "
        "plan a join, operation=list to list plans, or operation=cancel "
        "with schedule_id to remove one. Once in the call, the vc_* tools "
        "control it (participants, mute, invite, title, end, ...)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["join", "leave", "rejoin", "status", "call", "schedule"],
                "description": "join the VC, leave it, leave+rejoin in one call, report status, call the owner in DM, or schedule a join.",
            },
            "operation": {
                "type": "string",
                "enum": ["add", "list", "cancel"],
                "description": "For action=schedule: add, list, or cancel a scheduled join.",
            },
            "when": {
                "type": "string",
                "description": "For schedule add: 'in 30m', 'in 2h', 'tomorrow 18:30', '18:30', or ISO datetime; append daily/weekly to repeat.",
            },
            "chat_id": {
                "type": "string",
                "description": "For schedule add: target chat id; defaults to this chat.",
            },
            "schedule_id": {
                "type": "string",
                "description": "For schedule cancel: the id from operation=list.",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}


def _vc_tool_schemas() -> list[dict[str, Any]]:
    """Text-side vc_* schemas, mirrored from the in-call declarations.

    One declaration list (prompt.VC_TOOL_DECLARATIONS) feeds both Gemini
    in the call and Hermes in text, so the two surfaces cannot drift.
    """
    from plugins.platforms.telegram.live_voice.prompt import (  # health: allow PLC0415 -- keep tool import light
        VC_TOOL_DECLARATIONS,
    )
    schemas = []
    for decl in VC_TOOL_DECLARATIONS:
        params = dict(decl["parameters"])
        params["additionalProperties"] = False
        schemas.append({
            "name": decl["name"],
            "description": (
                f"{decl['description']} Acts on this chat's active "
                "Telegram voice chat (VC) through the live voice session; "
                "if you are not in the call yet, join first with "
                "live_voice action=join."),
            "parameters": params,
        })
    return schemas


VC_TOOL_SCHEMAS = _vc_tool_schemas()


def _session_chat_actor() -> tuple[str, str] | str:
    """(chat_id, user_id) for this Telegram session, or a tool error."""
    if (get_session_env("HERMES_SESSION_PLATFORM", "") or "").strip().lower() != Platform.TELEGRAM.value:
        return tool_error("Live voice is available only inside a Telegram conversation.")
    chat_id = (get_session_env("HERMES_SESSION_CHAT_ID", "") or "").strip()
    user_id = (get_session_env("HERMES_SESSION_USER_ID", "") or "").strip()
    if not chat_id.lstrip("-").isdecimal() or not user_id.isdecimal():
        return tool_error("The current Telegram chat and human actor are required; no action was taken.")
    return chat_id, user_id


def _dispatch_live(make_coro: Any) -> Any:
    """Run *make_coro(runner, adapter)* on the gateway loop."""
    from model_tools import _run_async  # health: allow PLC0415 -- imports registry; top import cycles
    from tools.send_message_senders import _live_adapter  # health: allow PLC0415 -- same cycle
    from tools.send_message_tool import _dispatch_on_gateway_loop  # health: allow PLC0415 -- same cycle
    runner, adapter = _live_adapter(Platform.TELEGRAM)
    if runner is None or adapter is None:
        return {"error": "The connected Telegram bot is unavailable; no action was taken."}
    return _run_async(_dispatch_on_gateway_loop(
        runner, lambda: make_coro(runner, adapter),
        "Live voice dispatch failed",
    ))


def live_voice(args: dict[str, Any], **_kwargs: Any) -> str:
    """Dispatch join/leave/status on the gateway loop, like telegram_client."""
    session = _session_chat_actor()
    if isinstance(session, str):
        return session
    chat_id, user_id = session
    action = str(args.get("action") or "").strip()
    if action not in ("join", "leave", "rejoin", "status", "call", "schedule"):
        return tool_error("action must be one of join, leave, rejoin, status, call, schedule.")
    try:
        result = _dispatch_live(lambda runner, adapter: run_live_voice_action(
            runner, adapter, chat_id, user_id, action, schedule_args=args,
            compact_status=True))
        if isinstance(result, dict) and result.get("error"):
            return tool_error(str(result["error"]))
        return json.dumps(result, ensure_ascii=False, default=str)
    except Exception as exc:  # health: allow BLE001 -- plain tool error, no internals
        logger.warning("Live voice tool failed (%s)", type(exc).__name__)
        return tool_error(f"Live voice failed: {type(exc).__name__}")


def make_vc_tool_handler(name: str) -> Any:
    """Handler for one vc_* tool: same manager/session as Live itself."""
    def handler(args: dict[str, Any], **_kwargs: Any) -> str:
        session = _session_chat_actor()
        if isinstance(session, str):
            return session
        chat_id, user_id = session
        try:
            result = _dispatch_live(lambda _runner, _adapter: get_manager().execute_vc_tool(
                name, dict(args or {}),
                actor_id=int(user_id), chat_id=int(chat_id)))
            if isinstance(result, dict) and result.get("error"):
                return tool_error(str(result["error"]))
            return json.dumps({"ok": True, "result": str(result)},
                              ensure_ascii=False)
        except Exception as exc:  # health: allow BLE001 -- plain tool error, no internals
            logger.warning("VC tool %s failed (%s)", name, type(exc).__name__)
            return tool_error(f"VC tool failed: {type(exc).__name__}")
    return handler


DM_CHAT_TYPES = frozenset({"dm", "private", "direct"})


def is_live_owner(adapter: Any, user_id: Any, source: Any = None) -> bool:
    """Owner check via the adapter; fail closed when it cannot answer."""
    checker = getattr(adapter, "_is_owner_user", None)
    if not callable(checker):
        return False
    try:
        return bool(checker(user_id, source))
    except Exception:  # health: allow BLE001 -- owner gate fails closed
        logger.debug("live voice owner check failed", exc_info=True)
        return False


def private_call_available() -> bool:
    """True when the manager exposes the private-call entry point."""
    return callable(getattr(get_manager(), "call_private", None))


async def run_live_voice_action(runner: Any, adapter: Any, chat_id: str,
                                user_id: str, action: str,
                                stage_notices: dict[str, Any] | None = None,
                                schedule_args: dict[str, Any] | None = None,
                                compact_status: bool = False,
                                ) -> dict[str, Any]:
    """Shared by the tool and the /live command. Runs on the gateway loop.

    *stage_notices* maps stage names (joined/left/loss/transcript) to
    Notice callbacks; the /live command passes its status card editors
    there. The card edits only on join, left, and error/loss:
    speaking/heard are never card or group-chat notices (in-call pane
    only, inside the manager).
    """
    manager = get_manager()
    try:
        if action in ("status", "test"):
            probe = getattr(manager, "probe_status", None)
            if not callable(probe):
                return {"error": "Live voice readiness check is unavailable."}
            result = probe()
            if inspect.isawaitable(result):
                result = await result
            enriched = _enrich_status(dict(result or {}))
            if compact_status:
                enriched = _compact_status(enriched)
            return {"ok": True, **enriched}
        if action == "schedule":
            return await schedule_action(
                manager, schedule_args or {}, chat_id=chat_id)
        if action == "leave":
            # Caller reports the stop itself (card/model reply); the
            # stored on_left notice would duplicate it (2026-12-11).
            return await manager.leave(reason="stopped by Hermes", notify=False)
        if action == "rejoin":
            # One tool call for leave+come-back: model sequencing
            # leave -> status -> join took ~100s live (2026-12-11).
            await manager.leave(reason="rejoining", notify=False)
        source = _session_source(runner, adapter, chat_id, user_id)

        async def notice(text: str) -> None:
            try:
                await adapter.send(chat_id, text)
            except Exception:  # health: allow BLE001 -- notice is best-effort
                logger.debug("live voice notice failed", exc_info=True)

        stages = stage_notices or {}
        callbacks = {
            "on_loss": stages.get("loss", notice),
            "on_speaking": None,
            # No plain joined/left notices by default: the card (slash)
            # or the model's own reply (tool) already says it; the
            # callback notice duplicated both (live 2026-12-11).
            "on_joined": stages.get("joined"),
            "on_heard": None,
            "on_left": stages.get("left"),
            "on_transcript": stages.get("transcript", notice),
        }
        if action == "call":
            return await _run_private_call(
                manager, runner, adapter, source, user_id, callbacks)
        return await manager.join(
            chat_id=int(chat_id),
            chat_title=str(getattr(source, "chat_name", "") or ""),
            owner_name=str(getattr(source, "user_name", "") or ""),
            ask_hermes=_make_ask_hermes(runner, source),
            **callbacks,
        )
    except LiveVoiceError as exc:
        return {"error": str(exc)}
    except Exception as exc:  # health: allow BLE001 -- card gets a plain reason
        # A join failure must render on the live card, never bubble to
        # the generic gateway error (live 2026-12-08: Gemini quota
        # 1011 on the token transport did exactly that).
        logger.warning("live voice action %s failed", action, exc_info=True)
        if "1011" in str(exc) or "quota" in str(exc).lower():
            return {"error": "Gemini quota exceeded. Live voice could "
                             "not connect; try again later."}
        return {"error": f"Live voice could not start ({type(exc).__name__}). "
                         "Details are in the gateway log."}


_COMPACT_STATUS_KEYS = (
    "state", "chat_title", "participants", "ready", "blocked_reason",
    "transport", "last_transport", "model", "voice", "quota_state",
    "session_authorized", "last_join_error",
)


def _compact_status(result: dict[str, Any]) -> dict[str, Any]:
    """Tool-facing status: only what the model needs to answer.

    The full status (behaviour, schedules, persona, toggles) is for the
    /live settings card; handing it to the model made it regurgitate the
    whole config JSON into chat (live 2026-12-11).
    """
    return {k: result[k] for k in _COMPACT_STATUS_KEYS if k in result}


def _enrich_status(result: dict[str, Any]) -> dict[str, Any]:
    """Fill model/voice/transport/persona from config when the manager
    status does not carry them; absent stays absent (plain unknown)."""
    try:
        from plugins.platforms.telegram.live_voice import manager as _mgr  # health: allow PLC0415 -- avoid import cycle at tool load
        cfg = _mgr._config() if hasattr(_mgr, "_config") else {}
    except Exception:  # health: allow BLE001 -- status still reports
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    if not result.get("model"):
        try:
            from plugins.platforms.telegram.live_voice.gemini_live import resolve_model  # health: allow PLC0415 -- lazy live-voice import
            result["model"] = resolve_model(str(cfg.get("model") or ""))
        except Exception:  # health: allow BLE001 -- plain unknown in status
            logger.debug("live status enrich failed", exc_info=True)
    if not result.get("voice"):
        try:
            from plugins.platforms.telegram.live_voice.prompt import resolve_voice  # health: allow PLC0415 -- lazy live-voice import
            result["voice"] = resolve_voice(str(cfg.get("voice") or ""))
        except Exception:  # health: allow BLE001 -- plain unknown in status
            logger.debug("live status enrich failed", exc_info=True)
    if not result.get("transport"):
        # Configured transport is what the NEXT join uses; last_transport
        # stays separate so a settings switch is visible immediately
        # instead of being masked by the previous session (2026-12-11).
        explicit = str(cfg.get("transport") or "").strip()
        result["transport"] = explicit or (
            "ephemeral_token" if result.get("token_url_present") else "api_key")
    if not result.get("persona"):
        result["persona"] = str(cfg.get("persona") or "default")
    return result


def parse_schedule_when(text: str, *, now: float | None = None) -> tuple[float, str]:
    """Parse a schedule time to (epoch seconds, repeat). Plain errors."""
    raw = " ".join(str(text or "").split())
    repeat = ""
    for word in ("daily", "weekly"):
        if re.search(rf"\b{word}\b", raw, re.IGNORECASE):
            repeat = word
            raw = re.sub(rf"\b{word}\b", "", raw, flags=re.IGNORECASE).strip()
    moment = time.time() if now is None else float(now)
    rel = re.fullmatch(
        r"in\s+(\d+(?:\.\d+)?)\s*(m|min|mins|minutes|h|hr|hrs|hours|d|days?)",
        raw, re.IGNORECASE)
    if rel:
        amount = float(rel.group(1))
        unit = rel.group(2).lower()
        factor = 60 if unit.startswith("m") else 3600 if unit.startswith("h") else 86400
        if amount <= 0:
            raise ValueError("Schedule time must be in the future.")
        return moment + amount * factor, repeat
    local = datetime.fromtimestamp(moment).astimezone()
    day_offset = None
    lowered = raw.lower()
    for word, offset in (("today", 0), ("tomorrow", 1)):
        if lowered.startswith(word):
            day_offset = offset
            raw = raw[len(word):].strip()
            break
    parsed = None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(raw, fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        clock = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
        if clock:
            base = local + timedelta(days=day_offset or 0)
            parsed = base.replace(hour=int(clock.group(1)),
                                  minute=int(clock.group(2)),
                                  second=0, microsecond=0)
            if day_offset is None and parsed.timestamp() <= moment:
                parsed += timedelta(days=1)
    if parsed is None:
        raise ValueError(
            "Could not read that time. Use 'in 30m', 'tomorrow 18:30', "
            "'18:30', or '2026-12-09 18:30'.")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=local.tzinfo)
    if parsed.timestamp() <= moment:
        raise ValueError("Schedule time must be in the future.")
    return parsed.timestamp(), repeat


def format_schedule(entry: dict[str, Any]) -> str:
    try:
        when = datetime.fromtimestamp(float(entry.get("at"))).astimezone()
        when_text = when.strftime("%Y-%m-%d %H:%M %Z")
    except (TypeError, ValueError, OSError):
        when_text = "unknown time"
    chat = entry.get("chat_title") or entry.get("chat_id") or "unknown chat"
    repeat = f" · {entry['repeat']}" if entry.get("repeat") else ""
    enabled = "" if entry.get("enabled", True) else " · done"
    return f"{entry.get('id', '?')} · {when_text} · chat {chat}{repeat}{enabled}"


def _schedules_config(manager: Any) -> tuple[Any, list[dict[str, Any]]]:
    from pathlib import Path  # health: allow PLC0415 -- lazy config import, tool load stays light
    from hermes_cli.config import read_user_config_raw  # health: allow PLC0415 -- lazy config import, tool load stays light
    from plugins.platforms.telegram.live_voice.manager import global_home  # health: allow PLC0415 -- lazy config import, tool load stays light
    home = None
    resolver = getattr(manager, "_resolve_home", None)
    if callable(resolver):
        try:
            home = resolver()
        except Exception:  # health: allow BLE001 -- global home fallback
            logger.debug("live schedule home resolve failed", exc_info=True)
            home = None
    path = global_home(Path(home) if home else None) / "config.yaml"
    cfg = read_user_config_raw(path)
    section = cfg.get("voice_live") if isinstance(cfg, dict) else None
    raw = section.get("schedules") if isinstance(section, dict) else None
    return path, [dict(item) for item in raw or [] if isinstance(item, dict)]


def _save_schedules_config(path: Any, schedules: list[dict[str, Any]]) -> None:
    from hermes_cli.config import atomic_config_write, require_readable_config_before_write  # health: allow PLC0415 -- lazy config import, tool load stays light
    cfg = require_readable_config_before_write(path)
    section = cfg.get("voice_live")
    if not isinstance(section, dict):
        section = {}
        cfg["voice_live"] = section
    section["schedules"] = schedules
    atomic_config_write(path, cfg)


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


async def schedule_action(manager: Any, args: dict[str, Any], *,
                          chat_id: str = "", chat_title: str = "") -> dict[str, Any]:
    """Add/list/cancel a scheduled join via the manager when it has the
    methods, else directly in global voice_live.schedules config."""
    operation = str(args.get("operation") or "add").strip().lower()
    if operation not in ("add", "list", "cancel"):
        return {"error": "Schedule operation must be add, list, or cancel."}
    try:
        if operation == "list":
            lister = getattr(manager, "list_schedules", None)
            if callable(lister):
                entries = await _maybe_await(lister())
            else:
                _path, entries = _schedules_config(manager)
            entries = [dict(e) for e in entries or [] if isinstance(e, dict)]
            return {"ok": True, "schedules": entries,
                    "lines": [format_schedule(e) for e in entries]}
        if operation == "cancel":
            schedule_id = str(args.get("schedule_id") or args.get("id") or "").strip()
            if not schedule_id:
                return {"error": "Give the schedule id to cancel: "
                                 "/live schedule cancel <id>."}
            canceller = getattr(manager, "cancel_schedule", None)
            if callable(canceller):
                removed = await _maybe_await(canceller(schedule_id))
            else:
                path, entries = _schedules_config(manager)
                kept = [e for e in entries if str(e.get("id")) != schedule_id]
                removed = len(kept) != len(entries)
                if removed:
                    _save_schedules_config(path, kept)
            if not removed:
                return {"error": f"No schedule with id {schedule_id}."}
            return {"ok": True, "cancelled": schedule_id}
        # add
        when_text = str(args.get("when") or "").strip()
        if not when_text:
            return {"error": "Give a time: /live schedule in 30m, or "
                             "/live schedule tomorrow 18:30."}
        at, repeat = parse_schedule_when(when_text)
        target = str(args.get("chat_id") or chat_id or "").strip()
        if not re.fullmatch(r"-?\d+", target):
            return {"error": "Schedule chat must be a numeric chat id."}
        adder = getattr(manager, "add_schedule", None)
        if callable(adder):
            try:
                entry = await _maybe_await(adder(
                    int(target), at, chat_title=chat_title, repeat=repeat))
            except TypeError:
                entry = await _maybe_await(adder(int(target), at))
        else:
            path, entries = _schedules_config(manager)
            entry = {"id": secrets.token_hex(4), "chat_id": int(target),
                     "chat_title": chat_title, "at": float(at),
                     "repeat": repeat, "enabled": True}
            entries.append(entry)
            _save_schedules_config(path, entries)
        entry = dict(entry) if isinstance(entry, dict) else {}
        return {"ok": True, "schedule": entry,
                "line": format_schedule(entry) if entry else ""}
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception as exc:  # health: allow BLE001 -- plain error only
        logger.debug("live voice schedule failed", exc_info=True)
        return {"error": f"Schedule failed: {type(exc).__name__}."}


async def _run_private_call(manager: Any, runner: Any, adapter: Any,
                            source: Any, user_id: str,
                            callbacks: dict[str, Any]) -> dict[str, Any]:
    """Private DM call: owner only, delegated to the manager if present."""
    chat_type = str(getattr(source, "chat_type", "") or "").lower()
    if chat_type not in DM_CHAT_TYPES:
        return {"error": "Private live-voice calls start from a DM with "
                         "me, not from a group."}
    if not is_live_owner(adapter, user_id, source):
        return {"error": "Only the owner can start a private live-voice call."}
    call_private = getattr(manager, "call_private", None)
    if not callable(call_private):
        return {"error": "Private live-voice calls are not available yet.",
                "unavailable": True}
    candidates = {
        "owner_name": str(getattr(source, "user_name", "") or ""),
        "chat_title": "",
        "ask_hermes": _make_ask_hermes(runner, source),
        **callbacks,
    }
    # The private-call entry is another slice's surface: pass only the
    # keyword arguments its signature actually accepts.
    try:
        params = inspect.signature(call_private).parameters
    except (TypeError, ValueError):
        params = {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        kwargs = candidates
    else:
        kwargs = {k: v for k, v in candidates.items() if k in params}
    result = call_private(int(user_id), **kwargs)
    if inspect.isawaitable(result):
        result = await result
    return result if isinstance(result, dict) else {"ok": True}


def _session_source(runner: Any, adapter: Any, chat_id: str, user_id: str) -> Any:
    cached = getattr(runner, "_get_cached_session_source", None)
    session_key = get_session_env("HERMES_SESSION_KEY", "") or ""
    source = cached(session_key) if callable(cached) and session_key else None
    if source is not None:
        return source
    return adapter.build_source(
        chat_id,
        chat_type=get_session_env("HERMES_SESSION_CHAT_TYPE", "") or "group",
        user_id=user_id,
        thread_id=get_session_env("HERMES_SESSION_THREAD_ID", "") or None,
    )


def _make_ask_hermes(runner: Any, source: Any):
    """ask_hermes = one normal Hermes turn in the same session as text."""
    async def ask_hermes(request: str, speaker: str) -> str:
        who = f"{speaker} (speaking in the voice chat)" if speaker else "The speaker in the voice chat"
        event = MessageEvent(
            text=(f"[Live voice] {who} asks: {request}\n"
                  "Answer for speaking aloud: short, plain, no markdown. "
                  "Long detail may follow in text."),
            message_type=MessageType.TEXT,
            source=source,
            internal=True,
            allow_gateway_control=False,
            metadata={"live_voice": True},
        )
        # Serialized by the manager's ask lock; _handle_message is the single
        # inbound entry (auth, session claim, agent turn) and returns the
        # response text instead of sending it, so the voice can speak it.
        response = await runner._handle_message(event)
        return response or ""
    return ask_hermes


# telegram_vc is a Telegram-platform toolset (tools/toolsets.py): direct
# in Telegram sessions, never deferred behind tool_search — deferral is
# what made the model claim it had no VC access (2026-12-10).
registry.register(name="live_voice", toolset="telegram_vc",
                  schema=LIVE_VOICE_SCHEMA, handler=live_voice)
for _schema in VC_TOOL_SCHEMAS:
    registry.register(name=_schema["name"], toolset="telegram_vc",
                      schema=_schema,
                      handler=make_vc_tool_handler(_schema["name"]))
