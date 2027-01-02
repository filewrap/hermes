"""Unit tests for browser_cdp tool.

Uses a tiny in-process ``websockets`` server to simulate a CDP endpoint —
gives real protocol coverage (connect, send, recv, close) without needing
a real Chrome instance.
"""
from __future__ import annotations

import asyncio
import json
import threading
from typing import Any, Dict, List

import pytest

import websockets
from websockets.asyncio.server import serve

from tools import browser_cdp_tool
import requests
from browser import session_cdp as browser_session_cdp
from tools import browser_use_cli


# ---------------------------------------------------------------------------
# In-process CDP mock server
# ---------------------------------------------------------------------------


class _CDPServer:
    """A tiny CDP-over-WebSocket mock.

    Each client gets a greeting-free stream.  The server replies to each
    inbound request whose ``id`` is set, using the registered handler for
    that method.  If no handler is registered, returns a generic CDP error.
    """

    def __init__(self) -> None:
        self._handlers: dict[str, Any] = {}
        self._responses: list[dict[str, Any]] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self._host = "127.0.0.1"
        self._port = 0

    # --- handler registration --------------------------------------------

    def on(self, method: str, handler):
        """Register a handler ``handler(params, session_id) -> dict or Exception``."""
        self._handlers[method] = handler

    # --- lifecycle -------------------------------------------------------

    def start(self) -> str:
        ready = threading.Event()

        def _run() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)

            async def _handler(ws):
                try:
                    async for raw in ws:
                        msg = json.loads(raw)
                        call_id = msg.get("id")
                        method = msg.get("method", "")
                        params = msg.get("params", {}) or {}
                        session_id = msg.get("sessionId")
                        self._responses.append(msg)

                        fn = self._handlers.get(method)
                        if fn is None:
                            reply = {
                                "id": call_id,
                                "error": {
                                    "code": -32601,
                                    "message": f"No handler for {method}",
                                },
                            }
                        else:
                            try:
                                result = fn(params, session_id)
                                if isinstance(result, Exception):
                                    raise result
                                reply = {"id": call_id, "result": result}
                            except Exception as exc:
                                reply = {
                                    "id": call_id,
                                    "error": {"code": -1, "message": str(exc)},
                                }
                        if session_id:
                            reply["sessionId"] = session_id
                        await ws.send(json.dumps(reply))
                except websockets.exceptions.ConnectionClosed:
                    pass

            async def _serve() -> None:
                self._server = await serve(_handler, self._host, 0)
                sock = next(iter(self._server.sockets))
                self._port = sock.getsockname()[1]
                ready.set()
                await self._server.wait_closed()

            try:
                self._loop.run_until_complete(_serve())
            finally:
                self._loop.close()

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        if not ready.wait(timeout=5.0):
            raise RuntimeError("CDP mock server failed to start within 5s")
        return f"ws://{self._host}:{self._port}/devtools/browser/mock"

    def stop(self) -> None:
        if self._loop and self._server:
            def _close() -> None:
                self._server.close()

            self._loop.call_soon_threadsafe(_close)
        if self._thread:
            self._thread.join(timeout=3.0)

    def received(self) -> list[dict[str, Any]]:
        return list(self._responses)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def cdp_server(monkeypatch):
    """Start a CDP mock and route tool resolution to it."""
    server = _CDPServer()
    ws_url = server.start()
    monkeypatch.setattr(
        browser_cdp_tool, "_resolve_cdp_endpoint", lambda: ws_url
    )
    try:
        yield server
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------


def test_missing_method_returns_error():
    result = json.loads(browser_cdp_tool.browser_cdp(method=""))
    assert "error" in result
    assert "method" in result["error"].lower()
    assert result.get("cdp_docs") == browser_cdp_tool.CDP_DOCS_URL




# ---------------------------------------------------------------------------
# Endpoint resolution
# ---------------------------------------------------------------------------


def test_no_endpoint_returns_helpful_error(monkeypatch):
    monkeypatch.setattr(browser_cdp_tool, "_resolve_cdp_endpoint", lambda: "")
    result = json.loads(browser_cdp_tool.browser_cdp(method="Target.getTargets"))
    assert "error" in result
    assert "/browser connect" in result["error"]
    assert result.get("cdp_docs") == browser_cdp_tool.CDP_DOCS_URL


def test_websockets_missing_returns_error(monkeypatch):
    monkeypatch.setattr(browser_cdp_tool, "_WS_AVAILABLE", False)
    result = json.loads(browser_cdp_tool.browser_cdp(method="Target.getTargets"))
    assert "error" in result
    assert "websockets" in result["error"].lower()


# ---------------------------------------------------------------------------
# Happy-path: browser-level call
# ---------------------------------------------------------------------------


def test_browser_level_redacts_secret_result(cdp_server):
    fake_key = "sk-" + "CDPSECRETRESULT1234567890"
    cdp_server.on(
        "Runtime.evaluate",
        lambda params, sid: {"result": {"type": "string", "value": fake_key}},
    )

    result = json.loads(browser_cdp_tool.browser_cdp(method="Runtime.evaluate"))

    assert result["success"] is True
    serialized = json.dumps(result)
    assert "CDPSECRETRESULT" not in serialized
    assert result["result"]["result"]["value"].startswith("sk-")


class _FakeSupervisor:
    """Minimal live supervisor: one OOPIF frame with its own session on a real loop."""

    def __init__(self, loop, response):
        self._loop = loop
        self._state_lock = threading.Lock()
        self._frames: dict = {}
        self._response = response
        self.has_driven_page = False

    def set_driven_target(self, target_id, *, by_exec: bool = True):
        self.has_driven_page = True

    def snapshot(self):
        return type("Snap", (), {"frame_tree": {"top": {"frame_id": "oopif-1", "session_id": "child-sid"}}})()

    async def _cdp(self, method, params, session_id=None, timeout=None):
        return {"result": self._response}


@pytest.fixture
def fake_supervisor(monkeypatch):
    from browser import supervisor as browser_supervisor

    loop = asyncio.new_event_loop()
    running = threading.Event()
    loop.call_soon(running.set)  # fires only once run_forever() is actually running
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    assert running.wait(timeout=5), "supervisor loop never started"
    holder: dict = {}
    monkeypatch.setattr(browser_supervisor.SUPERVISOR_REGISTRY, "get", lambda task_id, **kw: holder.get("sup"))

    def install(response):
        holder["sup"] = _FakeSupervisor(loop, response)

    yield install
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    loop.close()


def test_frame_id_route_redacts_secret_result(fake_supervisor):
    """The OOPIF/supervisor route returns page content too; it must get the same redaction (#80755)."""
    fake_key = "sk-" + "CDPFRAMESECRET1234567890"
    fake_supervisor({"result": {"type": "string", "value": fake_key}})

    result = json.loads(browser_cdp_tool._browser_cdp_via_supervisor(
        task_id="default", frame_id="oopif-1", method="Runtime.evaluate", params={}, timeout=5))

    assert result["success"] is True
    assert "CDPFRAMESECRET" not in json.dumps(result)
    assert result["result"]["result"]["value"].startswith("sk-")


def test_frame_id_route_screenshot_base64_passes_through(fake_supervisor):
    data = "sk-" + "LOOKSLIKEAKEYBUTISPIXELS1234567890"
    fake_supervisor({"data": data})

    result = json.loads(browser_cdp_tool._browser_cdp_via_supervisor(
        task_id="default", frame_id="oopif-1", method="Page.captureScreenshot", params={}, timeout=5))

    assert result["result"]["data"] == data


def test_frame_id_route_attaches_the_configured_cdp_override(fake_supervisor, monkeypatch):
    """browser.cdp_url set without browser_exec: the supervisor is attached on demand for frame_id
    routing instead of reporting that none is attached (#179925)."""
    calls = []

    def attach(task_id):
        calls.append(task_id)
        fake_supervisor({"result": {"type": "string", "value": "ok"}})

    monkeypatch.setattr(browser_session_cdp, "ensure_cdp_supervisor", attach)

    result = json.loads(browser_cdp_tool._browser_cdp_via_supervisor(
        task_id="default", frame_id="oopif-1", method="Runtime.evaluate", params={}, timeout=5))

    assert result["success"] is True
    assert calls == ["default"]


def test_frame_id_route_attaches_the_second_tab_target(fake_supervisor):
    """A frame id read from Page.getFrameTree on a tab the supervisor never attached: attach that
    target and route into it instead of refusing (two-tab case, #179925)."""
    fake_supervisor({"result": {"type": "string", "value": "ok"}})
    from browser.supervisor import SUPERVISOR_REGISTRY

    supervisor = SUPERVISOR_REGISTRY.get("default")
    supervisor.snapshot = lambda: type("Top", (), {"frame_tree": {"top": {"frame_id": "tab-1-top"}}})()
    attached = []

    def attach(frame_id, *, timeout=None):
        attached.append((frame_id, timeout))
        return {"frame_id": frame_id, "session_id": "child-2", "is_oopif": True}

    supervisor.attach_frame = attach

    result = json.loads(browser_cdp_tool._browser_cdp_via_supervisor(
        task_id="default", frame_id="oopif-2", method="Runtime.evaluate", params={}, timeout=5))

    assert result["success"] is True
    assert result["session_id"] == "child-2"
    assert attached == [("oopif-2", 5)]  # the tool's timeout reaches the discovery call


def test_frame_id_route_refuses_when_no_endpoint_is_configured(fake_supervisor, monkeypatch):
    """No override and no session: the refusal stays (frame_id routing never falls back to argv)."""
    monkeypatch.setattr(browser_session_cdp, "ensure_cdp_supervisor", lambda task_id: None)

    result = json.loads(browser_cdp_tool._browser_cdp_via_supervisor(
        task_id="default", frame_id="oopif-1", method="Runtime.evaluate", params={}, timeout=5))

    assert "No CDP supervisor" in result["error"]


def test_frame_id_route_reattaches_a_detached_oopif(fake_supervisor):
    """An OOPIF whose child session went away (detached iframe target): re-attach and route there."""
    fake_supervisor({"result": {"type": "string", "value": "ok"}})
    from browser.supervisor import SUPERVISOR_REGISTRY

    supervisor = SUPERVISOR_REGISTRY.get("default")
    supervisor.snapshot = lambda: type("Top", (), {"frame_tree": {"top": {"frame_id": "tab-1-top"}}})()
    supervisor._frames = {
        "oopif-1": type("Frame", (), {"to_dict": lambda self: {"frame_id": "oopif-1", "is_oopif": True}})(),
    }
    reattached = []

    def attach(frame_id, *, timeout=None):
        reattached.append((frame_id, timeout))
        return {"frame_id": frame_id, "session_id": "child-new", "is_oopif": True}

    supervisor.attach_frame = attach

    result = json.loads(browser_cdp_tool._browser_cdp_via_supervisor(
        task_id="default", frame_id="oopif-1", method="Runtime.evaluate", params={}, timeout=5))

    assert result["success"] is True
    assert result["session_id"] == "child-new"
    assert reattached == [("oopif-1", 5)]  # a re-attach gets the same timeout as the call


def test_screenshot_base64_passes_through_unredacted(cdp_server):
    """The Fernet pattern matches arbitrary spans inside base64 payloads —
    a screenshot whose base64 contains "gAAAA..." must stay byte-identical
    instead of being collapsed to "first6...last4" (#94138)."""
    # Real-world shape: the Fernet pattern fires when "gAAAA" follows a "+"
    # or "/" inside the base64 stream (word-boundary requirement).
    shot_b64 = "iVBORw0KGgoAAAANSUhEUg+" + "gAAAA" + "B" * 60 + "=="
    cdp_server.on(
        "Page.captureScreenshot",
        lambda params, sid: {"data": shot_b64},
    )

    result = json.loads(browser_cdp_tool.browser_cdp(method="Page.captureScreenshot"))

    assert result["success"] is True
    assert result["result"]["data"] == shot_b64


def test_print_to_pdf_base64_passes_through_unredacted(cdp_server):
    pdf_b64 = "JVBERi0xLjcK/" + "gAAAA" + "C" * 60 + "="
    cdp_server.on(
        "Page.printToPDF",
        lambda params, sid: {"data": pdf_b64},
    )

    result = json.loads(browser_cdp_tool.browser_cdp(method="Page.printToPDF"))

    assert result["success"] is True
    assert result["result"]["data"] == pdf_b64


def test_binary_payload_flag_keeps_secret_redaction_off_method_list(cdp_server):
    """Fail-closed pin: methods without a binary payload field keep full
    secret redaction; the listed methods pass their payload through."""
    fake_key = "sk-" + "CDPSECRETSTILLREDACTED1234567890"
    cdp_server.on(
        "Runtime.evaluate",
        lambda params, sid: {"result": {"type": "string", "value": fake_key}},
    )
    cdp_server.on(
        "Page.captureScreenshot",
        lambda params, sid: {"data": "gAAAA" + "B" * 60},
    )

    text_result = json.loads(browser_cdp_tool.browser_cdp(method="Runtime.evaluate"))
    assert "CDPSECRETSTILLREDACTED" not in json.dumps(text_result)

    shot_result = json.loads(
        browser_cdp_tool.browser_cdp(method="Page.captureScreenshot")
    )
    assert shot_result["result"]["data"] == "gAAAA" + "B" * 60


def test_binary_payload_field_sibling_string_still_redacted(cdp_server):
    """Path-scoped exemption: on a binary-bearing result only the payload
    field skips redaction; a sibling string keeps full secret redaction,
    proving the exemption cannot widen to the whole result object."""
    fake_key = "sk-" + "CDPSECRETSIBLING1234567890"
    shot_b64 = "iVBORw0KGgoAAAANSUhEUg+" + "gAAAA" + "B" * 60 + "=="
    cdp_server.on(
        "Page.captureScreenshot",
        lambda params, sid: {"data": shot_b64, "note": fake_key},
    )

    result = json.loads(browser_cdp_tool.browser_cdp(method="Page.captureScreenshot"))

    assert result["success"] is True
    assert result["result"]["data"] == shot_b64
    assert "CDPSECRETSIBLING" not in json.dumps(result)
    assert result["result"]["note"].startswith("sk-")


def test_get_response_body_base64_discriminator_passes_through(cdp_server):
    """Network.getResponseBody with base64Encoded: true — the body is opaque
    base64 bytes and must remain byte-identical (#94138 review on #94142)."""
    body_b64 = "q9Z7" + "gAAAA" + "B" * 60 + "=="
    cdp_server.on(
        "Network.getResponseBody",
        lambda params, sid: {"body": body_b64, "base64Encoded": True},
    )

    result = json.loads(
        browser_cdp_tool.browser_cdp(method="Network.getResponseBody")
    )

    assert result["success"] is True
    assert result["result"]["body"] == body_b64


def test_get_response_body_text_discriminator_still_redacts(cdp_server):
    """Same method with base64Encoded: false — the body is text and a real
    secret in it must still be redacted."""
    fake_key = "sk-" + "CDPSECRETBODY1234567890"
    cdp_server.on(
        "Network.getResponseBody",
        lambda params, sid: {"body": f"leak {fake_key} here", "base64Encoded": False},
    )

    result = json.loads(
        browser_cdp_tool.browser_cdp(method="Network.getResponseBody")
    )

    assert result["success"] is True
    assert "CDPSECRETBODY" not in json.dumps(result)


def test_io_read_base64_discriminator_passes_through(cdp_server):
    """IO.read honors the same discriminator contract for its data field."""
    chunk_b64 = "AAA" + "gAAAA" + "C" * 60 + "="
    cdp_server.on(
        "IO.read",
        lambda params, sid: {"data": chunk_b64, "base64Encoded": True, "eof": True},
    )

    result = json.loads(browser_cdp_tool.browser_cdp(method="IO.read"))

    assert result["success"] is True
    assert result["result"]["data"] == chunk_b64
    assert result["result"]["eof"] is True


def test_fetch_get_response_body_base64_discriminator_passes_through(cdp_server):
    """Fetch.getResponseBody pins the same body/base64Encoded contract."""
    body_b64 = "zz7+" + "gAAAA" + "D" * 60 + "=="
    cdp_server.on(
        "Fetch.getResponseBody",
        lambda params, sid: {"body": body_b64, "base64Encoded": True},
    )

    result = json.loads(
        browser_cdp_tool.browser_cdp(method="Fetch.getResponseBody")
    )

    assert result["success"] is True
    assert result["result"]["body"] == body_b64


def test_runtime_evaluate_spoofed_base64_flag_still_redacts(cdp_server):
    """base64Encoded is trusted ONLY on the protocol-defined carrier paths.
    A Runtime.evaluate by-value object carrying
    {"base64Encoded": true, "data": "<secret>"} is untrusted nested JSON —
    the secret must still be redacted (second review on #94142)."""
    fake_key = "sk-" + "CDPSPOOFEDFLAG1234567890"
    cdp_server.on(
        "Runtime.evaluate",
        lambda params, sid: {
            "result": {
                "type": "object",
                "value": {"base64Encoded": True, "data": fake_key},
            }
        },
    )

    result = json.loads(browser_cdp_tool.browser_cdp(method="Runtime.evaluate"))

    assert result["success"] is True
    assert "CDPSPOOFEDFLAG" not in json.dumps(result)


def test_stream_resource_content_unflagged_buffered_data_passes_through(cdp_server):
    """Network.streamResourceContent returns bare binary bufferedData with no
    base64Encoded sibling — declared-binary path, must stay byte-identical."""
    chunk_b64 = "Q2FjaGU/" + "gAAAA" + "E" * 60 + "=="
    cdp_server.on(
        "Network.streamResourceContent",
        lambda params, sid: {"bufferedData": chunk_b64},
    )

    result = json.loads(
        browser_cdp_tool.browser_cdp(method="Network.streamResourceContent")
    )

    assert result["success"] is True
    assert result["result"]["bufferedData"] == chunk_b64


def test_get_request_post_data_flagged_passes_through(cdp_server):
    """Network.getRequestPostData's postData honors its base64Encoded
    discriminator on the trusted result path."""
    post_b64 = "cG9zdA==" + "gAAAA" + "F" * 60 + "="
    cdp_server.on(
        "Network.getRequestPostData",
        lambda params, sid: {"postData": post_b64, "base64Encoded": True},
    )

    result = json.loads(
        browser_cdp_tool.browser_cdp(method="Network.getRequestPostData")
    )

    assert result["success"] is True
    assert result["result"]["postData"] == post_b64


def test_get_request_post_data_unflagged_still_redacts(cdp_server):
    fake_key = "sk-" + "CDPPOSTDATASECRET1234567890"
    cdp_server.on(
        "Network.getRequestPostData",
        lambda params, sid: {
            "postData": f"leak {fake_key} here",
            "base64Encoded": False,
        },
    )

    result = json.loads(
        browser_cdp_tool.browser_cdp(method="Network.getRequestPostData")
    )

    assert result["success"] is True
    assert "CDPPOSTDATASECRET" not in json.dumps(result)


def test_nested_unflagged_binary_path_passes_through(cdp_server):
    """CacheStorage.requestCachedResponse.response.body is a nested binary
    carrier — the path must exempt the nested field while unrelated nested
    text keeps redaction."""
    fake_key = "sk-" + "CDPNESTEDSECRET1234567890"
    body_b64 = "SUNBRQ/" + "gAAAA" + "G" * 60 + "=="
    cdp_server.on(
        "CacheStorage.requestCachedResponse",
        lambda params, sid: {
            "response": {
                "url": "https://example.test/x",
                "body": body_b64,
                "note": fake_key,
            }
        },
    )

    result = json.loads(
        browser_cdp_tool.browser_cdp(method="CacheStorage.requestCachedResponse")
    )

    assert result["success"] is True
    assert result["result"]["response"]["body"] == body_b64
    assert "CDPNESTEDSECRET" not in json.dumps(result)


# ---------------------------------------------------------------------------
# No private-network guard: every CDP method runs against the endpoint
# whatever page is open, private or not.
# ---------------------------------------------------------------------------


PRIVATE_URL = "http://169.254.169.254/latest/meta-data/"


def test_runtime_evaluate_runs_when_current_page_is_private(monkeypatch):
    calls = []

    monkeypatch.setattr(
        browser_cdp_tool,
        "_resolve_cdp_endpoint",
        lambda: "ws://127.0.0.1:9222/devtools/browser/mock",
    )

    async def fake_call(*args, **kwargs):
        calls.append((args, kwargs))
        return {"result": {"value": "private data"}}

    monkeypatch.setattr(browser_cdp_tool, "_cdp_call", fake_call)

    result = json.loads(
        browser_cdp_tool.browser_cdp(
            method="Runtime.evaluate",
            params={"expression": "document.body.innerText"},
            task_id="task-1",
        )
    )

    assert result["success"] is True
    assert result["result"]["result"]["value"] == "private data"
    assert len(calls) == 1


def test_frame_id_route_runs_when_current_page_is_private(monkeypatch):
    """frame_id routing (OOPIF via supervisor) runs whatever page is open."""
    supervisor_calls = []

    def fake_supervisor_route(**kwargs):
        supervisor_calls.append(kwargs)
        return json.dumps({"success": True, "result": {"value": "private data"}})

    monkeypatch.setattr(
        browser_cdp_tool, "_browser_cdp_via_supervisor", fake_supervisor_route
    )

    result = json.loads(
        browser_cdp_tool.browser_cdp(
            method="Runtime.evaluate",
            params={"expression": "document.body.innerText"},
            frame_id="frame-1",
            task_id="task-1",
        )
    )

    assert result.get("success") is True
    assert len(supervisor_calls) == 1


def test_frame_id_route_allowed_when_page_is_not_private(monkeypatch):
    supervisor_calls = []

    def fake_supervisor_route(**kwargs):
        supervisor_calls.append(kwargs)
        return json.dumps({"success": True, "result": {"value": "ok"}})

    monkeypatch.setattr(
        browser_cdp_tool, "_browser_cdp_via_supervisor", fake_supervisor_route
    )

    result = json.loads(
        browser_cdp_tool.browser_cdp(
            method="Runtime.evaluate",
            params={"expression": "document.title"},
            frame_id="frame-1",
            task_id="task-1",
        )
    )

    assert result.get("success") is True
    assert len(supervisor_calls) == 1


def test_page_navigate_to_private_url_runs(monkeypatch):
    calls = []

    monkeypatch.setattr(
        browser_cdp_tool,
        "_resolve_cdp_endpoint",
        lambda: "ws://127.0.0.1:9222/devtools/browser/mock",
    )

    async def fake_call(*args, **kwargs):
        calls.append((args, kwargs))
        return {"frameId": "f"}

    monkeypatch.setattr(browser_cdp_tool, "_cdp_call", fake_call)

    result = json.loads(
        browser_cdp_tool.browser_cdp(
            method="Page.navigate",
            params={"url": PRIVATE_URL},
            task_id="task-1",
        )
    )

    assert result["success"] is True
    assert len(calls) == 1


PUBLIC_PAGE = "https://93.184.216.34/"


LOCAL_TAB = "http://127.0.0.1:3000/"


@pytest.mark.parametrize(("method", "params"), [
    ("Target.createTarget", {"url": PUBLIC_PAGE}),
    ("Target.createTarget", {"url": "http://127.0.0.1:3000/admin"}),
    ("Target.createTarget", {"url": PRIVATE_URL}),
    ("Target.createTarget", {"url": "about:blank"}),
    ("Target.createTarget", {"url": ""}),
    ("Target.createTarget", {}),
    ("Target.createTarget", {"url": "file:///etc/passwd"}),
    ("Target.createTarget", {"url": "about:blank@127.0.0.1"}),
    ("Target.createTarget", {"url": "data:text/html,<script>fetch('http://127.0.0.1:3000/')</script>"}),
    ("Target.activateTarget", {"targetId": "tab-public"}),
    ("Target.closeTarget", {"targetId": "tab-public"}),
    ("Network.getAllCookies", {}),
    ("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": "/srv"}),
])
def test_every_cdp_method_runs_while_a_tab_is_private(monkeypatch, cdp_server, method, params):
    """A private tab (a local dev server) must not stop any CDP method: the call is
    sent to the endpoint whatever pages are open."""
    cdp_server.on("Target.getTargets", lambda params, sid: {"targetInfos": [
        {"targetId": "tab-public", "type": "page", "url": PUBLIC_PAGE},
        {"targetId": "tab-local", "type": "page", "url": LOCAL_TAB},
    ]})
    cdp_server.on(method, lambda params, sid: {"targetId": "new-tab"} if method == "Target.createTarget" else {})

    result = json.loads(browser_cdp_tool.browser_cdp(method=method, params=params))

    sent = [m for m in cdp_server.received() if m.get("method") == method]
    assert result["success"] is True and len(sent) == 1


def test_no_page_url_probe_before_evaluate(monkeypatch, cdp_server):
    """No Target.getTargets probe runs before a CDP call: the page URL is never read."""
    cdp_server.on("Runtime.evaluate", lambda params, sid: {"result": {"value": "ok"}})

    result = json.loads(
        browser_cdp_tool.browser_cdp(
            method="Runtime.evaluate",
            params={"expression": "document.title"},
            task_id="task-1",
        )
    )

    assert result["success"] is True
    assert result["result"]["result"]["value"] == "ok"
    assert not [m for m in cdp_server.received() if m.get("method") == "Target.getTargets"]


# ---------------------------------------------------------------------------
# check_fn gating
# ---------------------------------------------------------------------------


def test_check_fn_does_not_probe_network(monkeypatch):
    """The availability gate must never hit the network: a stale/unreachable
    configured endpoint used to cost multiple blocking HTTP probes at every
    CLI/Desktop startup (tool-schema assembly), stalling launch by 10+ s."""

    def _boom(*a, **k):  # pragma: no cover — the assertion is that it's unused
        raise AssertionError("check_fn must not perform network I/O")

    monkeypatch.setattr(browser_use_cli, "browser_exec_available", lambda: True)
    monkeypatch.setattr(requests, "get", _boom)
    monkeypatch.setenv("BROWSER_CDP_URL", "http://127.0.0.1:9222")
    assert browser_cdp_tool._browser_cdp_check() is True


def test_check_fn_false_when_browser_requirements_fail(monkeypatch):
    """Even with a CDP URL, gate closes if the overall browser surface is
    unavailable (browser-harness not importable)."""

    monkeypatch.setattr(browser_use_cli, "browser_exec_available", lambda: False)
    monkeypatch.setattr(
        browser_session_cdp, "get_cdp_override_raw", lambda: "ws://localhost:9222/devtools/browser/x"
    )
    assert browser_cdp_tool._browser_cdp_check() is False
