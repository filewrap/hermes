"""``web-designer`` tools — the agent-facing surface of the add-on.

Six tools, all load-on-demand: they live in the ``web-designer``
toolset (never in ``_HERMES_CORE_TOOLS``) and are named in the default
defer list, so ordinary turns never see them at all. The skill
(``skills/web-design/SKILL.md``) loads them when a web-design run starts.

Each handler returns a JSON string and returns ``tool_error`` on
refusal — handlers never raise. The machine worker owns
``gateway.web_designer.load_gate``, ``checkpoints``, ``judgers`` and
``machine``; this file only calls their public functions, through
:func:`_call_public`, which passes only the kwargs each function
accepts. While those modules do not exist yet the tools fail closed
with a plain error naming the missing module.
"""
from __future__ import annotations

import importlib
import inspect
import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

from tools.registry import registry, tool_error

logger = logging.getLogger(__name__)

WEB_DESIGNER_TOOLS = (
    "web_designer_start", "web_designer_status", "web_designer_approve",
    "web_designer_stop", "web_designer_judge", "web_designer_rehearse", "web_designer_submit",
)
_JUDGERS = ("visual", "a11y", "performance", "content", "responsive")
_DECISIONS = ("approve", "approve_with_changes", "reject", "pick")
_TERMINAL_STATUSES = ("done", "stopped", "failed")
# Only a direct Python call can omit the caller. The registry always passes
# its trusted context explicitly; model args cannot supply it.
_INTERNAL_CALL = object()


class _Unavailable(Exception):
    """A machine-worker module (or public function) is not there yet."""


def _ok(**payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _call_public(module_name: str, names: tuple[str, ...],
                 kwargs: dict[str, Any]) -> Any:
    """Call the first public function in ``names`` on ``module_name``.

    Only the kwargs the function accepts are passed, so a machine-worker
    function with a narrower signature still works. Raises
    :class:`_Unavailable` when the module or every named function is
    missing — the caller turns that into a ``tool_error``.
    """
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise _Unavailable(f"{module_name} is not available yet") from exc
    for name in names:
        fn = getattr(module, name, None)
        if not callable(fn):
            continue
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return fn(**kwargs)
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return fn(**kwargs)
        accepted = {key: value for key, value in kwargs.items() if key in params}
        return fn(**accepted)
    raise _Unavailable(
        f"{module_name} has no public function among {', '.join(names)}")


def _home() -> str:
    """The routing process home: runs live under the active profile home."""
    # Looked up at call time, like autonomous_done_tool, so tests can
    # patch the hermes_constants seam.
    from hermes_constants import get_routing_process_hermes_home

    return str(get_routing_process_hermes_home())


def _agent_ids(parent_agent: Any) -> tuple[str, str, str]:
    """Use the per-turn actor rather than a cached agent's route-user fields."""
    if parent_agent is None or parent_agent is _INTERNAL_CALL:
        return "", "", ""
    try:
        from gateway.session_context import bound_session_env
    except ImportError:
        bound_session_env = None
    private_key = getattr(parent_agent, "_gateway_session_key", None)
    public_key = getattr(parent_agent, "gateway_session_key", None)
    if bound_session_env is not None:
        current_key = bound_session_env("HERMES_SESSION_KEY")
        if current_key:
            if (private_key or public_key) and str(private_key or public_key) != current_key:
                return "", "", ""
            # Do not substitute the session route user if an actual gateway
            # turn has no unambiguous actor (including mixed-user input).
            return (current_key, bound_session_env("HERMES_SESSION_ACTOR_ID"),
                    bound_session_env("HERMES_SESSION_CHAT_ID"))
    if private_key:
        # A cached gateway agent in an unbound task is not caller provenance.
        return "", "", ""
    # Compatibility for admitted host adapters that put explicit identity
    # on their supplied turn object rather than using the gateway bindings.
    return (str(public_key or getattr(parent_agent, "session_id", "") or ""),
            str(getattr(parent_agent, "user_id", "") or
                getattr(parent_agent, "telegram_user_id", "") or ""),
            str(getattr(parent_agent, "chat_id", "") or ""))


def _load_run(home: str, run_id: str) -> Any:
    """The run record, or None when it does not exist."""
    from gateway.web_designer import store

    try:
        return store.load_run(home, run_id)
    except Exception:  # health: allow BLE001 -- an unreadable store reads as "no such run"
        logger.debug("web-designer could not load run %s", run_id, exc_info=True)
        return None


def _owned_run(home: str, run_id: str, parent_agent: Any) -> Any:
    """Access only the admitted conversation's run, or a direct offline call."""
    if not re.fullmatch(r"[a-f0-9]{16}", run_id):
        return None
    caller = None
    if parent_agent is not _INTERNAL_CALL:
        caller = _agent_ids(parent_agent)
        if not all(caller):
            return None
    profile = Path(home).resolve()
    run_root = profile / "web-designer" / run_id
    if run_root.resolve() != run_root or (run_root / "state.json").is_symlink():
        return None
    record = _load_run(home, run_id)
    if (record is None or record.run_id != run_id or Path(record.home).resolve() != profile
            or (caller is not None and (record.thread_id, record.user_id, record.chat_id) != caller)):
        return None
    return record


def _normalize_gate_result(result: Any) -> dict[str, Any]:
    """A load-gate answer as ``{"allowed": bool, "run_id": str|None,
    "reason": str, "redirect": str|None}``, whatever shape the gate returns.

    The real shape is ``load_gate.decide_load``'s: ``{"load": bool,
    "reason": str, "redirect": str|None, "run": RunRecord|None}``.
    """
    if result is None:
        return {"allowed": False, "run_id": None,
                "reason": "Load gate declined the request.", "redirect": None}
    if isinstance(result, bool):
        return {"allowed": result, "run_id": None,
                "reason": "" if result else "Load gate declined the request.",
                "redirect": None}
    if isinstance(result, (list, tuple)):
        allowed = bool(result[0]) if result else False
        reason = str(result[1]) if len(result) > 1 and result[1] else ""
        run_id = str(result[2]) if len(result) > 2 and result[2] else None
        return {"allowed": allowed, "run_id": run_id, "reason": reason,
                "redirect": None}
    if isinstance(result, dict):
        if "load" in result:
            run = result.get("run")
            run_id = getattr(run, "run_id", None) if run is not None else None
            return {
                "allowed": bool(result["load"]),
                "run_id": str(run_id) if run_id else None,
                "reason": str(result.get("reason") or ""),
                "redirect": result.get("redirect"),
            }
        allowed = result.get("allowed")
        if allowed is None:
            allowed = result.get("ok", result.get("run_id") is not None)
        return {
            "allowed": bool(allowed),
            "run_id": str(result["run_id"]) if result.get("run_id") else None,
            "reason": str(result.get("reason") or result.get("message") or ""),
            "redirect": result.get("redirect"),
        }
    run_id = getattr(result, "run_id", None)
    if run_id:
        return {"allowed": True, "run_id": str(run_id), "reason": "",
                "redirect": None}
    return {"allowed": False, "run_id": None,
            "reason": "Load gate returned an unusable answer.",
            "redirect": None}


def _verdict_summary(record: Any) -> list[dict[str, Any]]:
    """One summary dict per recorded judger verdict, if any."""
    stage_data = getattr(record, "stage_data", {}) or {}
    verdicts = stage_data.get("verdicts") if isinstance(stage_data, dict) else None
    out = []
    for verdict in verdicts or []:
        if isinstance(verdict, dict):
            out.append({
                "judger": verdict.get("judger"),
                "passed": bool(verdict.get("passed", False)),
                "findings": len(verdict.get("findings") or []),
                "unchecked": list(verdict.get("unchecked") or []),
                "unjudged": bool(verdict.get("unjudged", False)),
            })
        else:
            out.append({
                "judger": getattr(verdict, "judger", None),
                "passed": bool(getattr(verdict, "passed", False)),
                "findings": len(getattr(verdict, "findings", []) or []),
                "unchecked": list(getattr(verdict, "unchecked", []) or []),
                "unjudged": bool(getattr(verdict, "unjudged", False)),
            })
    return out


def web_designer_start(request_text: Optional[str] = None, *,
                       parent_agent: Any = None) -> str:
    """Run the load gate for a website/webapp request and report the run."""
    try:
        if not isinstance(request_text, str) or not request_text.strip():
            return tool_error("web_designer_start needs the request text.")
        home = _home()
        thread_id, user_id, chat_id = _agent_ids(parent_agent)
        try:
            result = _call_public(
                "gateway.web_designer.load_gate",
                ("decide_load", "evaluate", "evaluate_load_gate", "check",
                 "load_gate"),
                {"text": request_text, "request_text": request_text,
                 "request": request_text,
                 # A live turn exists only for an admitted user: the
                 # gateway admits before the turn starts. A bare call
                 # (no agent) is not admitted and fails closed.
                 "admitted": all((thread_id, user_id, chat_id)),
                 "home": home, "thread_id": thread_id,
                 "user_id": user_id, "chat_id": chat_id})
        except _Unavailable as exc:
            return tool_error(
                f"{exc}; the web-designer machine is not installed yet.")
        gate = _normalize_gate_result(result)
        if not gate["allowed"]:
            payload = {"status": "declined",
                       "reason": gate["reason"] or "Not a website or webapp request."}
            if gate.get("redirect"):
                payload["redirect"] = gate["redirect"]
            return _ok(**payload)
        run_id = gate["run_id"]
        if not run_id:
            # The gate approved without creating the run: create it here
            # (born idle, then running once the gate has passed).
            from gateway.web_designer import store

            record = store.create_run(
                home=home, thread_id=thread_id, user_id=user_id, chat_id=chat_id)
            store.start_run(record)
            run_id = record.run_id
        return _ok(status="started", run_id=run_id)
    except Exception:  # health: allow BLE001 -- a tool handler never raises; the error is the answer
        logger.debug("web_designer_start failed", exc_info=True)
        return tool_error("web_designer_start failed; try again.")


def web_designer_submit(run_id, stage, data=None, *, parent_agent=None):
    """Advance the caller's existing run; model arguments can never grant consent."""
    from gateway.web_designer import machine

    if not isinstance(run_id, str) or parent_agent is None:
        return tool_error("An existing design run and bound caller are required.")
    record = _owned_run(_home(), run_id, parent_agent)
    if record is None:
        return tool_error("The active design run for this conversation was not found.")
    def status():
        result = dict(run_id=run_id, stage=record.stage, status=record.status)
        if record.status == "awaiting_checkpoint":
            result["human_review_command"] = f"/design_review {run_id}"
        return _ok(**result)
    if record.status == "awaiting_checkpoint":
        return status()
    try:
        if not isinstance(stage, str) or (data is not None and not isinstance(data, dict)):
            return tool_error("A stage name and an optional data object are required.")
        if stage == "tokens" and data:
            # Never grant a new model-facing tool arbitrary file read access.
            token_ref = data.get("tokens_path")
            if not isinstance(token_ref, str):
                return tool_error("A project-local tokens file is required.")
            root = Path(record.project_dir)
            f = root / token_ref
            if (root.resolve() != root.absolute() or not f.is_file()
                    or f.resolve() != f.absolute() or not f.resolve().is_relative_to(root)):
                return tool_error("Use a real file inside this run's project.")
            data = dict(data, tokens_path=str(f))
        if stage.startswith("judge_") and record.status == "running" and record.stage == stage:
            # The registered judger produces the verdict, not model-written JSON.
            which = {"judge_perf": "performance"}.get(stage, stage.removeprefix("judge_"))
            result = json.loads(web_designer_judge(run_id, which, parent_agent=parent_agent))
            if "error" in result:
                return tool_error(result["error"])
            data = {"verdict": result}
        machine.advance(record, stage, data=data)
        return status()
    except (TypeError, ValueError, RuntimeError, OSError, machine.MachineError) as exc:
        return tool_error(f"Stage not accepted: {exc}")


def web_designer_status(run_id: Optional[str] = None, *,
                        parent_agent: Any = _INTERNAL_CALL) -> str:
    """Run status, stage, measured usage, and last judger verdicts."""
    try:
        if not isinstance(run_id, str) or not run_id:
            return tool_error("web_designer_status needs a run_id.")
        record = _owned_run(_home(), run_id, parent_agent)
        if record is None:
            return tool_error("No web-designer run available to this caller.")
        from gateway.web_designer.skills import skills_for_stage
        from gateway.web_designer.tool_registry import (
            live_checker_available, registry_summary, tools_with_checkers,
        )
        from gateway.web_designer.types import STAGE_ORDER

        tools = registry_summary()
        tools["available_live"] = [
            t["name"] for t in tools_with_checkers()
            if live_checker_available(t["name"])]
        return _ok(
            status=record.status, run_id=record.run_id,
            stage=record.stage,
            stage_number=STAGE_ORDER.get(record.stage, 0),
            total_stages=len(STAGE_ORDER),
            skills=list(skills_for_stage(record.stage)),
            tokens={"input": record.input_tokens, "output": record.output_tokens,
                    "total": record.total_tokens},
            cost_usd=record.cost_usd, tool_calls=record.tool_calls,
            iterations=record.iterations,
            verdicts=_verdict_summary(record),
            tools=tools)
    except Exception:  # health: allow BLE001 -- a tool handler never raises; the error is the answer
        logger.debug("web_designer_status failed", exc_info=True)
        return tool_error("web_designer_status failed; try again.")


def web_designer_approve(
    run_id: Optional[str] = None, gate: Optional[str] = None,
    decision: Optional[str] = None, *,
    note: Optional[str] = None, choice: Optional[int] = None,
    parent_agent: Any = None,
) -> str:
    """Design checkpoints require a user action on the current review card.

    Model tool arguments are not an authenticated decision for a specific
    pending revision. This compatibility endpoint cannot change run state.
    """
    return tool_error("Use the current design review card to approve or request revision.")


def _agent_by(parent_agent: Any) -> str:
    """Who stopped the run, for the audit log."""
    _, user_id, _ = _agent_ids(parent_agent)
    return user_id or "kill switch"


def web_designer_stop(run_id: Optional[str] = None, *,
                      parent_agent: Any = _INTERNAL_CALL) -> str:
    """Kill switch: halt the run immediately."""
    try:
        if not isinstance(run_id, str) or not run_id:
            return tool_error("web_designer_stop needs a run_id.")
        record = _owned_run(_home(), run_id, parent_agent)
        if record is None:
            return tool_error("No web-designer run available to this caller.")
        if record.status in _TERMINAL_STATUSES:
            return _ok(status=record.status, run_id=run_id,
                       note="Run already ended.")
        try:
            _call_public(
                "gateway.web_designer.machine",
                ("stop_run", "halt_run", "halt", "stop"),
                {"record": record, "run": record, "run_id": run_id,
                 "reason": "kill switch",
                 "by": _agent_by(parent_agent)})
        except _Unavailable:
            # No machine module yet: the store transition is the same halt
            # (running / awaiting_checkpoint / needs_input / paused -> stopped).
            from gateway.web_designer import store

            try:
                store.stop_latest(record, by=_agent_by(parent_agent))
            except ValueError as exc:
                return tool_error(f"web_designer_stop refused: {exc}")
        fresh = _owned_run(_home(), run_id, parent_agent) or record
        return _ok(status=fresh.status, run_id=run_id)
    except Exception:  # health: allow BLE001 -- a tool handler never raises; the error is the answer
        logger.debug("web_designer_stop failed", exc_info=True)
        return tool_error("web_designer_stop failed; try again.")


def web_designer_judge(run_id: Optional[str] = None,
                       judger: Optional[str] = None, *,
                       parent_agent: Any = _INTERNAL_CALL) -> str:
    """Run one judger over the run's project dir and return its verdict.

    Each judger lives in its own module —
    ``gateway.web_designer.judgers.<judger>.judge(project_dir, *, tokens,
    screenshots, live_metrics, brief, content_draft, layout, axe_results,
    baselines)`` — and returns a ``Verdict``. The optional inputs come
    from the run record when the run has them (brief, copy draft,
    preview screenshots and layout boxes, a Lighthouse run, an axe run,
    baseline screenshots, tokens file); anything missing stays None and
    the judger lists those rules as unchecked instead of guessing.
    """
    try:
        if not isinstance(run_id, str) or not run_id:
            return tool_error("web_designer_judge needs a run_id.")
        if judger not in _JUDGERS:
            return tool_error(
                f"web_designer_judge judger must be one of "
                f"{', '.join(_JUDGERS)}.")
        record = _owned_run(_home(), run_id, parent_agent)
        if record is None:
            return tool_error("No web-designer run available to this caller.")
        inputs = _judge_inputs(record)
        try:
            result = _call_public(
                f"gateway.web_designer.judgers.{judger}",
                ("judge", "run_judger", "run"),
                inputs)
        except _Unavailable as exc:
            return tool_error(
                f"{exc}; the web-designer machine is not installed yet.")
        if hasattr(result, "to_dict"):
            verdict = result.to_dict()
        elif isinstance(result, dict):
            verdict = dict(result)
        else:
            return tool_error(
                "web_designer_judge got an unusable verdict from the judger.")
        if judger in {"visual", "responsive"} and inputs["screenshots"] is None:
            verdict.setdefault("measured", {})["screenshot_evidence"] = "unavailable"
        verdict.setdefault("run_id", run_id)
        return json.dumps(verdict, ensure_ascii=False)
    except Exception:  # health: allow BLE001 -- a tool handler never raises; the error is the answer
        logger.debug("web_designer_judge failed", exc_info=True)
        return tool_error("web_designer_judge failed; try again.")


def web_designer_rehearse(run_id: str, journey: str | None = None, steps: list | None = None, *,
                          replay_regression_id: str | None = None,
                          phase: str = "once", dev_session: str | None = None,
                          parent_agent: Any = None) -> str:
    """Exercise a declared visitor journey only in the admitted caller's run."""
    import re
    from gateway.web_designer import regressions, rehearsal, store

    thread, user, chat = _agent_ids(parent_agent)
    if not thread or not user or not chat or not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{16}", run_id):
        return tool_error("Active design run and bound caller required.")
    home = _home()
    def current():
        r = _load_run(home, run_id)
        if (r is None or (r.run_id, r.thread_id, r.user_id, r.chat_id) != (run_id, thread, user, chat)
                or Path(r.home).resolve() != Path(home).resolve() or r.status != "running"):
            return None
        return r
    record = current()
    if record is None or "build" not in record.completed_stages:
        return tool_error("Active, completed build belonging to the current caller required.")
    try:
        if replay_regression_id is not None:
            if phase != "once" or dev_session is not None or journey is not None or steps is not None:
                return tool_error("Replay uses the stored journey in a fresh browser; send its regression ID only.")
            journey, steps = regressions.replay(regressions.cases(record), replay_regression_id)
        if phase == "once":
            receipt = rehearsal.rehearse(record, journey, steps, active=lambda: current() is not None)
        else:
            from gateway.web_designer import rehearsal_dev
            try:
                receipt = rehearsal_dev.run(current, phase, dev_session, journey, steps)
            except rehearsal.Unavailable as exc:
                receipt = {"run_id": run_id, "status": "unavailable", "reason": str(exc),
                           "viewports": [], "visual_critique": "unchecked"}
        # A failed dev sweep can reveal an issue, but closing it requires a clean
        # browser context independent of the previous development session.
        learnable = phase == "once" or receipt.get("status") == "failed"
        measured = regressions.observation(record, receipt) if learnable and current() is not None else None
        store.append_audit(record, "designer_rehearsal", {**receipt, "regression_observation": measured})
        receipt["recorded_regressions"] = regressions.summary(regressions.cases(record))
        return json.dumps(receipt, ensure_ascii=False)
    except (ValueError, OSError, TypeError):
        return tool_error("Rehearsal inputs or evidence storage unavailable.")


def _evidence_path(value: Any, base: Path, root: Path) -> Path | None:
    """Resolve local evidence within this run before any file is opened."""
    if (not isinstance(value, str) or not value.strip()
            or value.startswith("//") or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", value)):
        return None
    try:
        path = (base / value).resolve()
        return path if path.is_relative_to(root) else None
    except (OSError, RuntimeError, ValueError):
        return None


def _screenshot_paths(screenshots: Any, project: Path, root: Path) -> list[str] | None:
    """Normalize viewport maps and legacy lists into run-owned local files."""
    if isinstance(screenshots, dict):
        entries = [screenshots.get(str(width), screenshots.get(width))
                   for width in (1440, 768, 375)]
    elif isinstance(screenshots, list):
        entries = screenshots
    else:
        return None
    result = []
    for entry in entries:
        path = _evidence_path(entry, project, root)
        # Keep contained missing filenames for the judge's unreadable evidence
        # diagnostic; do not pass directories or non-regular local resources.
        if path is None or (path.exists() and not path.is_file()):
            return None
        result.append(str(path))
    return result if result and len(set(result)) == len(result) else None


def _judge_inputs(record: Any) -> dict[str, Any]:
    """Optional judger inputs from the run record (None when absent)."""
    stage_data = record.stage_data if isinstance(record.stage_data, dict) else {}
    root = Path(record.home).resolve() / "web-designer" / record.run_id
    project = root / "project"
    if root.resolve() != root or project.resolve() != project:
        raise ValueError("Designer project directory is not run-owned.")
    tokens = None
    token_path = _evidence_path(getattr(record, "tokens_path", None), project, root)
    if token_path is not None and not token_path.is_file():
        # Run-root relative token files are also supported (e.g. tokens.json).
        token_path = _evidence_path(record.tokens_path, root, root)
    if token_path is not None and token_path.is_file():
        try:
            from gateway.web_designer.tokens import load_tokens

            tokens = load_tokens(token_path)
        except Exception:  # health: allow BLE001 -- no tokens file means the token rules go unchecked
            logger.debug("web_designer_judge could not load tokens", exc_info=True)
    preview = stage_data.get("preview")
    screenshots = _screenshot_paths(
        preview.get("screenshots"), project, root,
    ) if isinstance(preview, dict) else None
    # Optional inputs the coordinator stores during the run: layout
    # boxes from the live browser (preview stage), a Lighthouse run
    # (live_metrics), an axe run (axe_results), and the directory of
    # baseline screenshots for the visual diff. Anything missing stays
    # None and the judger lists those rules as unchecked instead of
    # guessing. The judgers accept the same kwargs, so one dict feeds
    # all five through _call_public's per-function filter.
    layout = preview.get("layout") if isinstance(preview, dict) else None
    baseline_dir = _evidence_path(preview.get("baselines"), project, root) if isinstance(preview, dict) else None
    baselines = str(baseline_dir) if baseline_dir is not None and baseline_dir.is_dir() else None
    return {
        "project_dir": str(project), "tokens": tokens,
        "screenshots": screenshots, "live_metrics": stage_data.get("live_metrics"),
        "brief": dict(record.brief or {}),
        "content_draft": stage_data.get("copy"),
        "layout": layout, "axe_results": stage_data.get("axe_results"),
        "baselines": baselines,
    }


def _always_available() -> bool:
    """The tool is always reachable — availability is the session's
    toolset, never this probe (see tools/AGENTS.md). Handlers gate
    each call themselves."""
    return True


def _handler(name: str):
    """The registry handler for one tool: args plus the live parent agent."""
    handlers = {
        "web_designer_submit": lambda args, kw: web_designer_submit(
            args.get("run_id"), args.get("stage"), args.get("data"),
            parent_agent=kw.get("parent_agent")),
        "web_designer_rehearse": lambda args, kw: web_designer_rehearse(
            args.get("run_id"), args.get("journey"), args.get("steps"),
            phase=args.get("phase", "once"), dev_session=args.get("dev_session"),
            replay_regression_id=args.get("replay_regression_id"),
            parent_agent=kw.get("parent_agent")),
        "web_designer_start": lambda args, kw: web_designer_start(
            args.get("request_text"), parent_agent=kw.get("parent_agent")),
        "web_designer_status": lambda args, kw: web_designer_status(
            args.get("run_id"), parent_agent=kw.get("parent_agent")),
        "web_designer_approve": lambda args, kw: web_designer_approve(
            args.get("run_id"), args.get("gate"), args.get("decision"),
            note=args.get("note"), choice=args.get("choice"),
            parent_agent=kw.get("parent_agent")),
        "web_designer_stop": lambda args, kw: web_designer_stop(
            args.get("run_id"), parent_agent=kw.get("parent_agent")),
        "web_designer_judge": lambda args, kw: web_designer_judge(
            args.get("run_id"), args.get("judger"), parent_agent=kw.get("parent_agent")),
    }
    return lambda args, **kw: handlers[name](args, kw)


_SCHEMAS = {
    "web_designer_submit": {
        "name": "web_designer_submit",
        "description": "Submit the next stage of this conversation's design run. Review decisions are user-only. Declare preview_assets and preview_entry in build to preview and approve exact output.",
        "parameters": {"type": "object", "properties": {
            "run_id": {"type": "string"}, "stage": {"type": "string"},
            "data": {"type": "object"}}, "required": ["run_id", "stage"]},
    },
    "web_designer_rehearse": {
        "name": "web_designer_rehearse",
        "description": ("Rehearse a named local visitor journey on the current run's "
                        "compiled public build, compare failures and replay after fixes. "
                        "Pass replay_regression_id on its own to run the recorded checks on "
                        "the current build in a clean browser context. "
                        "Reports functional results, not visual approval."),
        "parameters": {
            "type": "object", "additionalProperties": False,
            "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string"}, "journey": {"type": "string"},
                "replay_regression_id": {"type": "string"},
                "phase": {"type": "string", "enum": ["once", "start_dev", "reload_dev", "close_dev"]},
                "dev_session": {"type": "string", "description": "Session returned by start_dev; supply on reload or close."},
                "steps": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["action"], "properties": {
                        "action": {"type": "string", "enum": [
                            "scroll_to", "click", "tab", "expect_visible", "expect_focus"]},
                        "test_id": {"type": "string"},
                    }}},
            },
        },
    },
    "web_designer_start": {
        "name": "web_designer_start",
        "description": (
            "Start a web-design run and report whether the load gate accepted it. "
            "Returns the run id."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "request_text": {
                    "type": "string",
                    "description": "The user's request, in their own words.",
                },
            },
            "required": ["request_text"],
        },
    },
    "web_designer_status": {
        "name": "web_designer_status",
        "description": (
            "Report a web-design run: status, stage, measured usage and judger verdicts."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "The run id from web_designer_start.",
                },
            },
            "required": ["run_id"],
        },
    },
    "web_designer_approve": {
        "name": "web_designer_approve",
        "description": (
            "Explain how to confirm on the current human review card. "
            "This model-facing tool cannot approve a checkpoint."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "The run id from web_designer_start.",
                },
                "gate": {
                    "type": "string",
                    "enum": ["brief", "wireframe", "direction", "preview"],
                    "description": "Which checkpoint gate this decides.",
                },
                "decision": {
                    "type": "string",
                    "enum": ["approve", "approve_with_changes", "reject", "pick"],
                    "description": (
                        "\"approve\", \"approve_with_changes\", or \"reject\" for a gate; "
                        "\"pick\" with choice for a direction or option gate."
                    ),
                },
                "note": {
                    "type": "string",
                    "description": (
                        "The listed changes for approve_with_changes (required), "
                        "or the reason for a reject."
                    ),
                },
                "choice": {
                    "type": "integer",
                    "description": "Option index for a pick decision.",
                },
            },
            "required": ["run_id", "gate", "decision"],
        },
    },
    "web_designer_stop": {
        "name": "web_designer_stop",
        "description": (
            "Kill switch: halt a web-design run immediately. The run stops "
            "where it is and keeps its checkpointed state."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "The run id from web_designer_start.",
                },
            },
            "required": ["run_id"],
        },
    },
    "web_designer_judge": {
        "name": "web_designer_judge",
        "description": (
            "Run one judger over a web-design run's project. "
            "Returns its verdict: pass or fail, findings, and rules it could not check."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "The run id from web_designer_start.",
                },
                "judger": {
                    "type": "string",
                    "enum": ["visual", "a11y", "performance", "content", "responsive"],
                    "description": "Which of the five judgers to run.",
                },
            },
            "required": ["run_id", "judger"],
        },
    },
}

for _name in WEB_DESIGNER_TOOLS:
    registry.register(
        name=_name,
        toolset="web-designer",
        schema=_SCHEMAS[_name],
        handler=_handler(_name),
        check_fn=_always_available)
