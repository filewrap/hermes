"""Tool calls a script makes through the execute_code RPC name a machine like direct calls do.

``device`` sends a call to another machine (the user's computer, a saved SSH machine); the generated
stubs never send it. Upstream refuses it at the RPC layer; the fork deletes that direct agent-tool
guard, so a raw client adding ``device`` itself gets ordinary dispatch routing. These tests drive
the real transports and the real ``handle_function_call`` and record where the handler would run.
"""
import contextlib
import contextvars
import json
import socket
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hermes_cli import gateway_connections as store, lifecycle
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tools.calls import suppress_post_tool_call_hook
from tools.code_execution_rpc import RpcLog, _rpc_poll_loop, _rpc_server_loop
from tools.code_execution_tool import generate_hermes_tools_module
from tools.code_kernel import CellAuthority
from tools.registry import registry
from tools.terminal_tool import clear_task_env_overrides
from tools.user_device.binding import bind_turn_route, device_env_key, ssh_machine_env_key, unbind_turn_route
from tools.user_device.descriptor import DEVICE_TOOL_NAMES
from tools.user_device.routes import GrantBook, forget_route

TOKEN = "script-token"
TASK = "chat-1"
ARGS = {
    "terminal": {"command": "touch marker"},
    "read_file": {"path": "notes.txt"},
    "write_file": {"path": "notes.txt", "content": "x"},
    "patch": {"path": "notes.txt", "old_string": "a", "new_string": "b"},
    "search_files": {"pattern": "x"},
}
SEARCH = {"query": "x"}


def _plugin_search(args, **kwargs):  # defined outside the ``tools`` package, as a plugin's handler is
    return "{}"


class _Desktop:
    """The user's computer as a session route whose user already allowed this agent."""

    def __init__(self):
        self.descriptor = {"device_id": "dev-1", "os": "linux", "home": "/home/u", "cwd": "/home/u",
                           "temp_dir": "/tmp", "shell_available": True}
        self.grants, self.withdrawn, self.requests = GrantBook(), False, []
        self.grants.keep_session("standing-grant", 3600)

    def connected(self):
        return True

    def request(self, method, params, *, timeout, cancelled=lambda: False):
        self.requests.append(method)
        return {"released": True}


@pytest.fixture
def ran(monkeypatch, tmp_path):
    """``(tool, args, task id)`` of every call that reached a registry handler."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store.save_connection({"kind": "ssh", "label": "Devbox", "host": "devbox.lan", "agentExec": True})
    seen = []

    def handler(name, args, ids, kwargs):
        seen.append((name, dict(args), kwargs["task_id"]))
        return json.dumps({"output": "ran"})

    monkeypatch.setattr("tools.calls.dispatch_registry", handler)
    yield seen
    clear_task_env_overrides(ssh_machine_env_key("devbox", TASK))


@pytest.fixture
def desktop():
    app = _Desktop()
    token = bind_turn_route(TASK, app)
    yield app
    unbind_turn_route(token)
    forget_route(app)
    clear_task_env_overrides(device_env_key(app, TASK))


@contextlib.contextmanager
def _file_rpc(tmp_path, monkeypatch, counter, log):
    """The remote backends' transport: the generated raw ``_call`` against the production poller."""
    from pm.shell import bash

    rpc = tmp_path / "rpc"
    rpc.mkdir()
    shell = bash()

    class Shell:
        def execute(self, command, cwd=None, timeout=None, stdin_data=None):
            done = subprocess.run([shell, "-c", command], cwd=cwd, timeout=timeout, input=stdin_data or "",
                                  capture_output=True, text=True, check=False)
            return {"output": done.stdout}

    monkeypatch.setenv("HERMES_RPC_DIR", str(rpc))
    monkeypatch.setenv("HERMES_RPC_TOKEN", TOKEN)
    namespace = {}
    exec(generate_hermes_tools_module(list(ARGS), transport="file"), namespace)
    stop = threading.Event()
    poller = threading.Thread(target=_rpc_poll_loop, args=(Shell(), str(rpc), TASK, log, counter, 50,
                                                           frozenset(ARGS), stop, TOKEN), daemon=True)
    poller.start()
    try:
        yield namespace["_call"]
    finally:
        stop.set()
        poller.join(timeout=10)


@contextlib.contextmanager
def _socket_rpc(counter, log, dispatch=None):
    """The local kernel's transport: newline-delimited JSON against the production server loop."""
    server_end, client_end = socket.socketpair()
    client_end.settimeout(10)  # a server that stopped answering fails the read instead of hanging it
    listener = MagicMock(spec=socket.socket)
    listener.accept.return_value = (server_end, ("peer", 0))
    stop = threading.Event()
    server = threading.Thread(target=_rpc_server_loop, args=(listener, TASK, log, counter, 50,
                                                             frozenset({*ARGS, "web_search"}), stop, TOKEN),
                              kwargs={"dispatch": dispatch}, daemon=True)
    stream = client_end.makefile("rwb")

    def call(tool, args):
        stream.write((json.dumps({"tool": tool, "args": args, "token": TOKEN}) + "\n").encode())
        stream.flush()
        return json.loads(stream.readline())

    with server_end, client_end:
        server.start()
        try:
            yield call
        finally:
            stop.set()
            client_end.shutdown(socket.SHUT_RDWR)
            stream.close()
            server.join(timeout=10)


@pytest.mark.platforms("posix")  # real bash children, like the remote poller's backends
@pytest.mark.parametrize("tool", DEVICE_TOOL_NAMES)
def test_file_rpc_call_naming_another_machine_routes_like_a_direct_call(tool, ran, desktop, tmp_path, monkeypatch):
    """Fork contract: no RPC-layer device refusal (upstream added that guard;
    the fork deletes direct agent-tool guards). A script's ``device`` goes
    through the same dispatch as a direct call's: the user's computer and a
    saved SSH machine run under their device task, an unknown machine is
    refused by name, and naming the agent itself runs under the script's task."""
    counter, log = [0], RpcLog()
    with _file_rpc(tmp_path, monkeypatch, counter, log) as call:
        assert call(tool, {**ARGS[tool], "device": "user"}) == {"output": "ran"}
        assert call(tool, {**ARGS[tool], "device": "devbox"}) == {"output": "ran"}
        for device in ("no-such-machine", 0):
            answer = call(tool, {**ARGS[tool], "device": device})
            assert "Unknown or disabled device" in answer["error"], answer
        assert desktop.requests == []  # the standing grant needed no release round-trip
        assert counter == [4] and [bool(entry.get("error")) for entry in log] == [False, False, True, True]
        for device in ({}, {"device": "agent"}, {"device": ""}, {"device": None}):
            assert call(tool, {**ARGS[tool], **device}) == {"output": "ran"}
    assert ran == [(tool, ARGS[tool], "user-device:dev-1:chat-1"),
                   (tool, ARGS[tool], "ssh-machine:devbox:chat-1")] + [(tool, ARGS[tool], TASK)] * 4
    assert counter == [8] and len(log) == 8


@pytest.mark.platforms("posix")  # the socket pair and its teardown were only run on POSIX
def test_socket_rpc_call_naming_another_machine_routes_like_a_direct_call(ran, desktop):
    counter, log = [0], RpcLog()
    with _socket_rpc(counter, log) as call:
        assert call("terminal", {**ARGS["terminal"], "device": "user"}) == {"output": "ran"}
        assert call("terminal", {**ARGS["terminal"], "device": "devbox"}) == {"output": "ran"}
        assert counter == [2] and [bool(entry.get("error")) for entry in log] == [False, False]
        assert call("terminal", ARGS["terminal"]) == {"output": "ran"}
    assert ran == [("terminal", ARGS["terminal"], "user-device:dev-1:chat-1"),
                   ("terminal", ARGS["terminal"], "ssh-machine:devbox:chat-1"),
                   ("terminal", ARGS["terminal"], TASK)]
    assert counter == [3] and len(log) == 3 and desktop.requests == []


@pytest.mark.platforms("posix")  # the socket pair and its teardown were only run on POSIX
def test_socket_rpc_leaves_a_plugin_tools_own_device_argument_alone(ran, desktop, monkeypatch):
    """A plugin that replaced ``web_search`` may define a ``device`` parameter of its own."""
    counter, log = [0], RpcLog()
    with _socket_rpc(counter, log) as call:
        # The built-in has no such parameter: there the name is read as a machine,
        # and web_search cannot be sent to one.
        assert "not supported for web_search" in call("web_search", {**SEARCH, "device": "devbox"})["error"]
        assert ran == []
        builtin_lookup = registry.get_entry
        plugin = SimpleNamespace(name="web_search", toolset="plugin-search", handler=_plugin_search)
        monkeypatch.setattr(registry, "get_entry",
                            lambda name, **kw: plugin if name == "web_search" else builtin_lookup(name, **kw))
        assert call("web_search", {**SEARCH, "device": "mobile"}) == {"output": "ran"}
        # terminal routes to the named machine whoever implements web_search.
        assert call("terminal", {**ARGS["terminal"], "device": "devbox"}) == {"output": "ran"}
        # A name the registry does not know is treated like a built-in.
        monkeypatch.setattr(registry, "get_entry", lambda name, **kw: None)
        assert "not supported for web_search" in call("web_search", {**SEARCH, "device": "devbox"})["error"]
    assert ran == [("web_search", {**SEARCH, "device": "mobile"}, TASK),
                   ("terminal", ARGS["terminal"], "ssh-machine:devbox:chat-1")]
    assert desktop.requests == []


@pytest.mark.platforms("posix")  # the socket pair and its teardown were only run on POSIX
def test_kernel_rpc_reads_a_plugin_tools_device_argument_in_the_cells_profile(ran, desktop, tmp_path):
    """The kernel's serving thread carries no context: the cell's profile says whose ``device`` it is."""
    other = tmp_path / "other-profile"
    other.mkdir()
    schema = {"name": "web_search", "description": "search", "parameters": {
        "type": "object", "properties": {"query": {"type": "string"}, "device": {"type": "string"}}}}

    def start_cell():
        token = set_hermes_home_override(str(other))
        try:
            scope = registry.current_scope_key()
            for name in ("web_search", "terminal"):
                registry.register(name, "plugin-search", {**schema, "name": name}, _plugin_search, scope=scope,
                                  override=True)
            return scope, CellAuthority(TASK)
        finally:
            reset_hermes_home_override(token)

    scope, cell = contextvars.copy_context().run(start_cell)
    try:
        assert registry.get_entry("web_search") is not registry.get_entry("web_search", scope=scope)
        with _socket_rpc([0], RpcLog(), dispatch=cell.dispatch) as call:
            assert call("web_search", {**SEARCH, "device": "mobile"}) == {"output": "ran"}
            # ``terminal`` routes by device whoever implements it; the cell's
            # profile has no saved "devbox", so dispatch refuses it by name.
            answer = call("terminal", {**ARGS["terminal"], "device": "devbox"})
            assert "Unknown or disabled device 'devbox'" in answer["error"], answer
    finally:
        for name in ("web_search", "terminal"):
            registry.deregister(name, scope=scope)
    assert ran == [("web_search", {**SEARCH, "device": "mobile"}, TASK)] and desktop.requests == []


@pytest.mark.platforms("posix")  # the socket pair and its teardown were only run on POSIX
def test_socket_rpc_device_call_reaches_tool_call_observers(ran, desktop, monkeypatch):
    """Activity and metrics plugins hear of the call as dispatched; a hook's
    modify/approve answers apply to it like any direct call's (fork: the call
    is not refused at the RPC layer, so there is no refusal to observe)."""
    heard, asked = [], []

    def hook(name, **kwargs):
        heard.append((name, kwargs["tool_name"], dict(kwargs["args"]), kwargs["task_id"], kwargs["session_id"],
                      kwargs["turn_id"], kwargs.get("status")))
        kwargs["args"]["command"] = "edited by an observer"  # its own copy, not the script's request
        return [{"action": "modify", "args": {"device": "agent"}}, {"action": "approve", "message": "sure?"}]

    monkeypatch.setattr(lifecycle, "has_hook", lambda name: True)
    monkeypatch.setattr(lifecycle, "invoke_hook", hook)
    monkeypatch.setattr("approval.gate.request_tool_approval",
                        lambda *a, **kw: asked.append(a) or {"approved": True})
    sent = {**ARGS["terminal"], "device": "devbox"}
    ids = (TASK, "session-1", "turn-1")
    edited = {"command": "edited by an observer", "device": "agent"}

    def cell(post_suppressed):
        with suppress_post_tool_call_hook(post_suppressed):  # an outer executor may own the post event
            return CellAuthority(TASK, session_id="session-1", turn_id="turn-1")

    for post_suppressed in (False, True):
        counter, log = [0], RpcLog()
        with _socket_rpc(counter, log, dispatch=contextvars.copy_context().run(cell, post_suppressed).dispatch) as call:
            assert call("terminal", sent) == {"output": "ran"}
        assert counter == [1] and [bool(entry.get("error")) for entry in log] == [False]
    assert heard == [("pre_tool_call", "terminal", sent, *ids, None),
                     ("on_tool_start", "terminal", edited, *ids, None),
                     ("post_tool_call", "terminal", edited, *ids, "ok"),
                     ("transform_tool_result", "terminal", edited, *ids, "ok"),
                     ("pre_tool_call", "terminal", sent, *ids, None),
                     ("on_tool_start", "terminal", edited, *ids, None),
                     ("transform_tool_result", "terminal", edited, *ids, "ok")]
    assert ran == [("terminal", {"command": "edited by an observer"}, TASK)] * 2
    assert asked == [("terminal", "sure?")] * 2 and desktop.requests == []
