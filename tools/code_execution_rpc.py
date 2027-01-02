"""Host-side RPC servers for execute_code sandboxes.

Two transports share one request pipeline (token check → allow-list → call
budget → dispatch under output silence → log): ``_rpc_server_loop`` serves the
local UDS/TCP socket, ``_rpc_poll_loop`` polls a remote filesystem for request
files via ``env.execute()``.
"""

import base64
import functools
import json
import logging
import secrets
import shlex
import socket
import threading
import time

from agent.memory_provider import spawn_context_thread
from agent.redaction.cut import CONTEXT_CHARS, hidden_head, hidden_strings
from agent.session_worktrees import note_nested_tool_call
from agent.thread_scoped_output import thread_scoped_silence
from tools.builtin.files.tracking import programmatic_file_read
from tools.context import outside_script_stop
from tools.registry import tool_error

# Logger name kept as the origin module's so existing log expectations hold.
logger = logging.getLogger("tools.code_execution_tool")

# One request line on the socket transport. The token sits inside the line, so the line is buffered
# before its sender is known: it may not grow without limit. Far above any real call; a write_file
# body is the large case.
MAX_RPC_REQUEST_BYTES = 64 * 1024 * 1024

# How much of a failed call's error the execute_code result shows.
_ERROR_CHARS = 300

# Terminal parameters that must not be used from ephemeral sandbox scripts.
_TERMINAL_BLOCKED_PARAMS = {"background", "pty", "notify", "notify_on_complete", "watch_patterns", "heartbeat", "persist_on_release"}


def dispatch_sandbox_call(tool_name: str, tool_args: dict, task_id: str, **identity) -> str:
    """Run one tool call a sandbox script made, then record it like the same call made directly."""
    # health: allow PLC0415 -- tools.calls triggers discovery of code_execution_tool, which imports this module.
    from tools import calls as tool_calls

    with programmatic_file_read():
        result = tool_calls.handle_function_call(tool_name, tool_args, task_id=task_id, **identity)
    note_nested_tool_call(tool_name, tool_args, task_id, result)
    return result


def _default_dispatch(task_id, session_id=None, turn_id=None, conversation_id=None):
    def dispatch(tool_name, tool_args):
        return dispatch_sandbox_call(tool_name, tool_args, task_id, session_id=session_id,
                                     turn_id=turn_id, conversation_id=conversation_id)
    return dispatch


def _private_dirs_cmd(root: str, *subdirs: str) -> str:
    """Shell command creating *root* (and optional *subdirs* under it) owner-only
    on a shared host. ``umask 077`` makes intermediates and leaves private at
    creation (no mkdir-then-chmod window where a co-tenant could open a dir fd);
    ``chmod`` then repairs any named dir that already existed with permissive
    modes."""
    mkdir = " ".join(shlex.quote(d) for d in (subdirs or (root,)))
    chmod = " ".join(shlex.quote(d) for d in (root, *subdirs))
    return f"umask 077 && mkdir -p {mkdir} && chmod 700 {chmod}"


def _execute_checked(env, cmd: str, what: str, *, timeout: int, **kwargs) -> dict:
    """Run *cmd* from ``/`` and raise ``RuntimeError`` on a non-zero exit.

    Used where a silent failure would ship secrets or code into a missing,
    half-written, or still-permissive remote path. The error carries the
    command output only, never the payload."""
    result = env.execute(cmd, cwd="/", timeout=timeout, **kwargs)
    if result.get("returncode", 1) != 0:
        raise RuntimeError(f"{what} failed: {result.get('output')!r}")
    return result


def _remote_write(env, remote_path: str, content: str, *, atomic: bool = False,
                  timeout: int = 30, check: bool = False):
    """Write *content* owner-only to *remote_path*; returns the execute() result
    (``check=True`` raises on failure via _execute_checked).

    The base64 payload always travels as ``stdin_data``: pipe-mode backends
    (ssh, docker, local: the real shared-host ones) deliver it on
    real stdin, so it never enters argv where a co-tenant can read it via
    ``/proc/*/cmdline``; ``BaseEnvironment.execute`` embeds it as a heredoc
    for heredoc-mode backends (modal, daytona, vercel), and managed_modal
    forwards it as ``stdinData``, the same contract ``_write_to_sandbox``
    relies on."""
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
    target = shlex.quote(remote_path)
    write = (f"base64 -d > {target}.tmp && mv -f {target}.tmp {target}"
             if atomic else f"base64 -d > {target}")
    cmd = f"umask 077 && {write}"
    if check:
        return _execute_checked(env, cmd, f"remote file ship for {remote_path!r}",
                                timeout=timeout, stdin_data=encoded)
    return env.execute(cmd, cwd="/", timeout=timeout, stdin_data=encoded)


def _rpc_token_ok(request: object, rpc_token: str) -> bool:
    """Constant-time token check; an empty server token fails closed. Compared as bytes:
    compare_digest raises TypeError on a non-ASCII str, and the token is script-supplied JSON.
    Never raises: the request is whatever JSON the sender wrote, so one that is not an object, or
    whose token is not text, is refused without being printed (``str()`` of deep nesting raises),
    and a token no UTF-8 text encodes (a lone surrogate) is compared in escaped form."""
    token = request.get("token") if isinstance(request, dict) else None
    return bool(rpc_token) and isinstance(token, str) and secrets.compare_digest(
        token.encode("utf-8", "backslashreplace"), rpc_token.encode()
    )


class RpcLog(list):
    """Dispatch receipts only. Keep the first over-budget refusal separately per cell."""

    limit_error: dict[str, str] | None = None
    in_flight: str | None = None  # dispatched, not yet answered: its effects may already exist


def _handle_rpc_request(request: dict, *, allowed_tools: frozenset, tool_call_counter: list,
                        max_tool_calls: int, dispatch, tool_call_log: list, call_start: float,
                        where: str, counter_lock=None) -> str:
    """Enforce allow-list + budget, then dispatch one authenticated request. Only a dispatched
    call consumes budget and is logged; refusals made here are free, one made by the dispatch
    counts as a failed call. ``counter_lock`` (when given) serializes the check-and-reserve so
    concurrent clients — a cell's nested interpreter calling back while the cell holds its own
    connection — cannot both slip past the budget check. The lock covers the reserve only:
    dispatch runs outside it, so a nested call issued inside a running tool call (terminal()
    running a python that calls terminal()) is served, not deadlocked behind the outer dispatch."""
    tool_name = request.get("tool", "")
    tool_args = request.get("args", {})
    if tool_name not in allowed_tools:
        return tool_error(f"Tool '{tool_name}' is not available in execute_code. "
                          f"Available: {', '.join(sorted(allowed_tools))}")
    def _reserve() -> str | None:
        if tool_call_counter[0] >= max_tool_calls:
            message = (f"Tool call limit reached ({max_tool_calls}). "
                       "No more tool calls allowed in this execution.")
            if isinstance(tool_call_log, RpcLog) and tool_call_log.limit_error is None:
                tool_call_log.limit_error = {"tool": tool_name, "error": message}
            return tool_error(message)
        tool_call_counter[0] += 1
        return None

    if counter_lock is not None:
        with counter_lock:
            refusal = _reserve()
    else:
        refusal = _reserve()
    if refusal is not None:
        return refusal
    if tool_name == "terminal" and isinstance(tool_args, dict):
        for param in _TERMINAL_BLOCKED_PARAMS:
            tool_args.pop(param, None)
    # Silence handler status prints so they don't leak into the CLI spinner.
    if isinstance(tool_call_log, RpcLog):
        tool_call_log.in_flight = tool_name
    try:
        with thread_scoped_silence():
            result = dispatch(tool_name, tool_args)
    except Exception as exc:
        logger.error("Tool call failed in %s: %s", where, exc, exc_info=True)
        result = tool_error(str(exc))
    # No args_preview: raw args in the log leaked secrets (upstream). No counter bump here:
    # the fork reserves the budget slot before dispatch (_reserve above), so counting again
    # would charge every call twice.
    entry = {"tool": tool_name, "duration": round(time.monotonic() - call_start, 2)}
    error = _result_error(result)
    if error:
        entry["error"] = error
    tool_call_log.append(entry)
    if isinstance(tool_call_log, RpcLog):
        tool_call_log.in_flight = None  # after counting: a racing reader may see both, never neither
    return result


def _result_error(result):
    """The ``error`` of a JSON-object tool result, else ``""``. Not hidden yet, see ``_shown_error``."""
    if not isinstance(result, str) or not result.startswith("{") or '"error"' not in result:
        return ""
    try:
        body = json.loads(result)
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    # A text keeps what ``hidden_head`` reads past the limit, no more: the log lives as long as its kernel.
    return error[:_ERROR_CHARS + CONTEXT_CHARS] if isinstance(error, str) else error or ""


def _shown_error(error) -> str:
    """*error* hidden like the script's own output: ``tool_errors`` stands beside it in the same result."""
    from agent.redact import redact_code_output  # health: allow PLC0415 -- not loaded with this module
    text = str(hidden_strings(error, _ERROR_CHARS, redact_code_output) if isinstance(error, (dict, list)) else error)
    # Never empty: the call did fail, also when its error is one long secret.
    return hidden_head(text, _ERROR_CHARS, redact_code_output) or "(error text hidden: it is a secret)"


def tool_errors_since(tool_call_log: list, start: int = 0) -> list:
    """Failed in-script tool calls since *start*, for the execute_code result: a script that
    ignores a helper's ``{"error": ...}`` return would otherwise report plain success while
    the write/patch it relied on never happened.

    Secrets are hidden here and not when a call is logged: this runs in the cell's own context, while a
    session kernel's serving thread has none and would follow the launch profile's settings."""
    limit_error = tool_call_log.limit_error if isinstance(tool_call_log, RpcLog) else None
    failed = [e for e in tool_call_log[start:] if e.get("error")][:4 if limit_error else 5]
    errors = [{"tool": e["tool"], "error": _shown_error(e["error"])} for e in failed]
    return errors + [limit_error] if limit_error else errors


def answered_tool_calls(tool_call_log: list, start: int = 0) -> int:
    """Answered calls since *start*: a log receipt is appended only once a dispatched call
    returns. The budget counter cannot answer this — it reserves before dispatch (so concurrent
    nested clients cannot both slip past the budget), hence also counts the in-flight call."""
    return max(0, len(tool_call_log) - start)


def in_flight_fields(tool_call_log: list) -> dict[str, str]:
    """Name the call a killed cell left unanswered; ``tool_calls_made`` counts answered calls only."""
    tool = getattr(tool_call_log, "in_flight", None)
    if not tool:
        return {}
    return {"tool_in_flight": tool, "tool_in_flight_note": (
        f"A {tool} call had not returned when this cell ended. It may have taken effect and may still be "
        "running; check its effects before repeating it.")}


# Per-connection recv timeout inside _rpc_server_loop: short so a teardown
# (stop_event) is honored promptly; the idle budget below preserves the
# 300s drop-an-idle-client behaviour the kernel's reconnect logic relies on.
_RPC_CONN_RECV_TIMEOUT = 1.0
_RPC_CONN_IDLE_TIMEOUT = 300


def _rpc_server_loop(server_sock: socket.socket, task_id: str, tool_call_log: list,
                     tool_call_counter: list, max_tool_calls: int, allowed_tools: frozenset,
                     stop_event: threading.Event, rpc_token: str, dispatch=None):
    """Accept clients and serve newline-delimited JSON requests until teardown.
    ``tool_call_counter`` is a mutable ``[int]``. ``dispatch`` overrides how an allowed,
    budgeted call runs: per-call sandboxes use the default (the thread carries the cell's
    context); session kernels rebind each call to the CURRENT cell's authority.

    One thread per connection: the session kernel holds its connection open for the
    cell's life, and a second interpreter legitimately shares that cell's authority —
    a cell's terminal() running a python that calls hermes_tools back. Serving one
    connection inline starved the second client in the listen backlog until the
    first idled out (a nested terminal() call hung to its timeout while the outer
    one was still running). Requests dispatch concurrently but share one budget
    lock (see _handle_rpc_request), so the call limit still holds exactly.
    """
    if dispatch is None:
        dispatch = _default_dispatch(task_id)
    counter_lock = threading.Lock()

    def _serve(conn):
        try:
            conn.settimeout(_RPC_CONN_RECV_TIMEOUT)
            buf = b""
            idle_since = time.monotonic()
            while not stop_event.is_set():
                try:
                    chunk = conn.recv(65536)
                except TimeoutError:
                    if time.monotonic() - idle_since > _RPC_CONN_IDLE_TIMEOUT:
                        break
                    continue
                if not chunk:
                    break
                idle_since = time.monotonic()
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    call_start = time.monotonic()
                    try:
                        request = json.loads(line.decode())
                    except (ValueError, RecursionError) as exc:  # also a number too long to convert, nesting too deep
                        resp = tool_error(f"Invalid RPC request: {exc}")
                    else:
                        resp = _handle_rpc_request(
                            request, allowed_tools=allowed_tools, tool_call_counter=tool_call_counter,
                            max_tool_calls=max_tool_calls, dispatch=dispatch, tool_call_log=tool_call_log,
                            call_start=call_start, where="sandbox", counter_lock=counter_lock,
                        ) if _rpc_token_ok(request, rpc_token) else tool_error("Unauthorized RPC request")
                    # Tool results may contain surrogateescaped filesystem text.
                    # JSON can represent lone surrogates as \\uXXXX escapes;
                    # escaping them at the byte boundary keeps this persistent
                    # RPC server alive without discarding the returned value.
                    conn.sendall((resp + "\n").encode("utf-8", errors="backslashreplace"))
                if len(buf) > MAX_RPC_REQUEST_BYTES:
                    # What is left has no newline yet: answer and hang up instead of buffering on.
                    conn.sendall((tool_error("RPC request too large") + "\n").encode())
                    break
        except TimeoutError:
            logger.debug("RPC listener socket timeout")
        except OSError as e:
            logger.debug("RPC listener socket error: %s", e, exc_info=True)
        finally:
            try:
                conn.close()
            except OSError as e:
                logger.debug("RPC conn close error: %s", e)

    try:
        server_sock.settimeout(0.05)
        while not stop_event.is_set():
            try:
                conn, _ = server_sock.accept()
            except TimeoutError:
                continue
            spawn_context_thread(_serve, name="code-execution-rpc-conn", args=(conn,), daemon=True).start()
    except OSError as e:
        logger.debug("RPC listener socket error: %s", e, exc_info=True)


def _send_reply(env, path: str, tool_result: str) -> str:
    """Write one reply for the waiting script. A backend that cannot take a multi-megabyte result
    gets a short error instead: with no reply file the script waits out its whole RPC timeout. Returns
    that error, or an empty string."""
    try:
        failed = _remote_write(env, path, tool_result, atomic=True, timeout=60).get("returncode", 0) != 0
    except Exception:
        logger.warning("execute_code: sending a %d-character result raised", len(tool_result), exc_info=True)
        failed = True
    if not failed:
        return ""
    logger.warning("execute_code: a %d-character result could not be sent to the sandbox", len(tool_result))
    error = (f"The call ran, but its {len(tool_result):,}-character result could not be sent back to this script. "
             "Do not repeat a call that changes something. Write large output to a file in the sandbox and read it there.")
    _remote_write(env, path, tool_error(error), atomic=True, timeout=30)
    return error


def _rpc_poll_loop(env, rpc_dir: str, task_id: str, tool_call_log: list, tool_call_counter: list,
                   max_tool_calls: int, allowed_tools: frozenset, stop_event: threading.Event,
                   rpc_token: str, session_id=None, turn_id=None, conversation_id=None):
    """Poll the remote filesystem for request files and answer them. Background thread; each
    ``env.execute()`` is an independent process, so this is safe alongside the script-execution
    thread. Malformed or unauthorized requests are removed without a response. A stop of the script reaches
    the dispatched calls only: an interrupted bridge command would lose a reply or leave its request to run again."""
    dispatch = _default_dispatch(task_id, session_id, turn_id, conversation_id)
    run = functools.partial(outside_script_stop, env.execute)
    poll_interval = 0.1
    counter_lock = threading.Lock()
    quoted_rpc_dir = shlex.quote(rpc_dir)
    while not stop_event.is_set():
        try:
            ls_result = run(f"ls -1 {quoted_rpc_dir}/req_* 2>/dev/null || true", cwd="/", timeout=10)
            output = ls_result.get("output", "").strip()
            if not output:
                stop_event.wait(poll_interval)
                continue
            req_files = sorted(f for f in (line.strip() for line in output.split("\n"))
                               if f and not f.endswith(".tmp") and "/req_" in f)
            for req_file in req_files:
                if stop_event.is_set():
                    break
                call_start = time.monotonic()
                quoted_req_file = shlex.quote(req_file)
                read_result = run(f"cat {quoted_req_file}", cwd="/", timeout=10)
                try:
                    request = json.loads(read_result.get("output", ""))
                except (ValueError, RecursionError):
                    logger.debug("Malformed RPC request in %s", req_file)
                    run(f"rm -f {quoted_req_file}", cwd="/", timeout=5)
                    continue
                if not _rpc_token_ok(request, rpc_token):
                    logger.debug("Unauthorized RPC request in %s", req_file)
                    run(f"rm -f {quoted_req_file}", cwd="/", timeout=5)
                    continue
                seq = request.get("seq", 0)
                if not isinstance(seq, int):
                    # A non-int seq cannot form the res_NNNNNN name the caller
                    # polls; formatting it after dispatch would raise, leave the
                    # request in place, and replay the tool call every cycle.
                    logger.debug("RPC request with malformed seq in %s", req_file)
                    run(f"rm -f {quoted_req_file}", cwd="/", timeout=5)
                    continue
                logged = len(tool_call_log)
                tool_result = _handle_rpc_request(
                    request, allowed_tools=allowed_tools, tool_call_counter=tool_call_counter,
                    max_tool_calls=max_tool_calls, dispatch=dispatch, tool_call_log=tool_call_log,
                    call_start=call_start, where="remote sandbox", counter_lock=counter_lock,
                )
                # Atomic (tmp + rename) and owner-only; results carry tool output
                # on a shared-host backend.
                # Lone surrogates (surrogateescaped text) become JSON \\uXXXX
                # escapes; a strict encode would leave the request in place and
                # replay the tool call every poll cycle.
                tool_result = tool_result.encode("utf-8", "backslashreplace").decode("utf-8")
                try:
                    undelivered = outside_script_stop(_send_reply, env, f"{rpc_dir}/res_{seq:06d}", tool_result)
                    if undelivered and len(tool_call_log) > logged:  # the script may ignore it; the agent must not
                        tool_call_log[-1].setdefault("error", undelivered)
                finally:  # the call has run: a request left behind would run it again
                    run(f"rm -f {quoted_req_file}", cwd="/", timeout=5)
        except Exception as e:
            if not stop_event.is_set():
                logger.debug("RPC poll error: %s", e, exc_info=True)
        if not stop_event.is_set():
            stop_event.wait(poll_interval)
