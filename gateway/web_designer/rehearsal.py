"""Run-owned Designer preview rehearsals. No remote target, shell or script input.

Only explicitly listed, built public assets are served, read-only from an
immutable snapshot. The temporary server is loopback-only. An isolated browser
acts on the local page. Receipts describe behavior, never certify visual taste.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import secrets
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

WIDTHS = (375, 768, 1440)
PUBLIC_SUFFIXES = {".html", ".css", ".js", ".mjs", ".json", ".svg", ".png",
                   ".jpg", ".jpeg", ".webp", ".gif", ".woff", ".woff2", ".ico"}
ACTIONS = {"scroll_to", "click", "tab", "expect_visible", "expect_focus"}
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
       "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'none'; worker-src 'none'; frame-src 'none'; "
       "object-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'")


class Unavailable(Exception):
    """A genuine rehearsal couldn't be performed. Never means pass."""


def public_build(record):
    """Resolve the public build manifest, not arbitrary project files/dirs."""
    build = record.stage_data.get("build") or {}
    files = build.get("preview_assets")
    if not isinstance(files, list) or not files:
        raise Unavailable("Build stage must declare preview_assets: built public files only.")
    root = Path(record.project_dir)
    if not root.is_dir() or root.resolve() != root.absolute():
        raise Unavailable("Run project directory unavailable.")
    entry = build.get("preview_entry", "index.html")
    assets = {}
    for item in files:
        if not isinstance(item, str):
            raise Unavailable("Public build manifest must contain relative filenames.")
        rel = PurePosixPath(item)
        if (rel.is_absolute() or not rel.parts or any(p.startswith(".") for p in rel.parts)
                or rel.suffix.lower() not in PUBLIC_SUFFIXES or str(rel) != item
                or "\\" in item or any(c in item for c in "?#%")):
            raise Unavailable("Invalid path in public build manifest.")
        path = root.joinpath(*rel.parts)
        if path.resolve() != path.absolute() or not path.is_file():
            raise Unavailable("Public build artifact missing or outside run.")
        assets[item] = path.read_bytes()
    if entry not in assets or not str(entry).endswith(".html"):
        raise Unavailable("Public HTML entry is absent from build manifest.")
    # Independent of order, and unambiguous across path/content boundaries.
    proof = [(k, hashlib.sha256(v).hexdigest()) for k, v in sorted(assets.items())]
    digest = hashlib.sha256(json.dumps([entry, proof]).encode()).hexdigest()
    return assets, entry, digest


@contextmanager
def preview_server(assets):
    """Serve immutable build bytes only, no directories, POSTs, proxies or shell."""
    token = secrets.token_urlsafe(24)
    prefix = "/" + token + "/"

    class ReadOnlyPreview(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") != self.server.preview_host:
                self.send_error(404)
                return
            name = unquote(urlsplit(self.path).path)
            content = assets.get(name[len(prefix):]) if name.startswith(prefix) else None
            if content is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(name)[0] or "application/octet-stream")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), ReadOnlyPreview) as server:
        server.preview_host = f"127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://{server.preview_host}{prefix}"
        finally:
            server.shutdown()
            thread.join()


def validate_journey(steps):
    if not isinstance(steps, list) or not steps:
        raise ValueError("Supply the steps of a named visitor journey.")
    normalized = []
    for step in steps:
        if not isinstance(step, dict) or set(step) - {"action", "test_id"}:
            raise ValueError("Each rehearsal step is action + a local data-testid.")
        action = step.get("action")
        if action not in ACTIONS:
            raise ValueError("Unsupported rehearsal action.")
        target = step.get("test_id", "")
        if not isinstance(target, str) or ((action != "tab") != bool(target)):
            raise ValueError("Provide a test_id for each targeted action, none for Tab.")
        normalized.append({"action": action, "test_id": target})
    if not any(s["action"].startswith("expect_") for s in normalized):
        raise ValueError("A journey must assert an observable result.")
    return normalized


def _still_active(active):
    if not active():
        raise Unavailable("Run no longer active; rehearsal stopped.")


@contextmanager
def _surface(browser, base, width):
    ctx = browser.new_context(viewport={"width": width, "height": 800},
                              accept_downloads=False, service_workers="block")
    issues, console = [], []
    try:
        # Playwright can intercept only requests owned by this fresh context.
        # No saved cookies, third-party resources, forms, workers or websockets.
        def gate(route):
            request = route.request
            if request.method == "GET" and request.url.startswith(base):
                return route.continue_()
            return route.abort()
        ctx.route("**/*", gate)
        ctx.route_web_socket("**/*", lambda route: route.close())
        page = ctx.new_page()
        ctx.on("page", lambda child: child.close())
        page.on("pageerror", lambda exc: console.append("uncaught JavaScript error"))
        page.on("console", lambda msg: console.append("browser console error") if msg.type == "error" else None)
        page.on("response", lambda response: issues.append(f"HTTP {response.status} for a build resource")
                if response.status >= 400 else None)
        page.on("download", lambda download: download.cancel())
        yield page, issues, console
    finally:
        ctx.close()


def _inspect(surface, base, entry, width, steps, active, *, reload=False):
    page, issues, console = surface
    issues.clear()
    console.clear()
    events = []
    _still_active(active)
    if reload:
        if page.url != base + entry:
            raise Unavailable("The page changed; a same-page reload cannot be claimed.")
        res = page.reload(wait_until="load")
    else:
        res = page.goto(base + entry, wait_until="load")
    if res is None or not res.ok:
        raise Unavailable("Preview did not return a successful document response.")
    for idx, step in enumerate(steps):
        _still_active(active)
        action, test_id = step["action"], step["test_id"]
        if not page.url.startswith(base):
            raise Unavailable("Preview left its run-owned origin.")
        loc = page.get_by_test_id(test_id) if test_id else None
        try:
            if action == "scroll_to":
                loc.scroll_into_view_if_needed()
            elif action == "click":
                loc.click()
            elif action == "tab":
                page.keyboard.press("Tab")
            elif action == "expect_visible":
                loc.wait_for(state="visible")
            elif action == "expect_focus":
                if not loc.evaluate("(element) => element === document.activeElement"):
                    raise ValueError("focus mismatch")
        except Exception as exc:
            events.append({**step, "index": idx, "result": "failed", "error": type(exc).__name__})
            issues.append(f"Step {idx + 1}: {action} failed")
            break
        events.append({**step, "index": idx, "result": "passed", "scroll_y": page.evaluate("window.scrollY")})
    # Fixed code only, no model-supplied JS or selectors.
    metrics = page.evaluate("""() => ({
        viewport: document.documentElement.clientWidth,
        content_width: document.documentElement.scrollWidth,
        headings: document.querySelectorAll('h1,h2,h3').length,
        scroll_y: window.scrollY,
        title: document.title,
        navigation_type: performance.getEntriesByType("navigation")[0]?.type || null,
        focus: document.activeElement?.getAttribute('data-testid') || null
    })""")
    if metrics["content_width"] > metrics["viewport"] + 1:
        issues.append("horizontal overflow")
    accessibility = page.locator("body").aria_snapshot()
    return {"width": width, "accessibility": accessibility, "status": "failed" if issues or console else "passed",
            "steps": events, "metrics": metrics, "findings": issues + console}


def _sweep(browser, base, entry, width, steps, active):
    with _surface(browser, base, width) as surface:
        return _inspect(surface, base, entry, width, steps, active)


def launch_options():
    # Administrator-provisioned binary, never a tool input or run setting.
    binary = os.environ.get("HERMES_DESIGNER_CHROMIUM_EXECUTABLE")
    if binary and not Path(binary).is_absolute():
        raise Unavailable("Renderer executable must use an administrator-configured absolute path.")
    return {"chromium_sandbox": True, **({"executable_path": binary} if binary else {})}


def rehearse(record, name, steps, *, active):
    """Run normal local-browser actions; unavailable renderer leaves draft evidence."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Name the visitor journey.")
    steps = validate_journey(steps)
    receipt = {"run_id": record.run_id, "journey": name, "steps": steps,
               "visual_critique": "unchecked", "status": "unavailable", "viewports": []}
    try:
        _still_active(active)
        assets, entry, build_id = public_build(record)
        receipt["build_id"] = build_id
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw, preview_server(assets) as base:
            # Never disable Chromium's process sandbox, use CDP credentials or
            # attach to an existing user's browser.
            browser = pw.chromium.launch(**launch_options())
            try:
                for width in WIDTHS:
                    receipt["viewports"].append(_sweep(browser, base, entry, width, steps, active))
            finally:
                browser.close()
        _still_active(active)
        if public_build(record)[2] != build_id:
            raise Unavailable("Public build changed during rehearsal; replay the current build.")
        receipt["status"] = "passed" if all(v["status"] == "passed" for v in receipt["viewports"]) else "failed"
    except Unavailable as exc:
        receipt["reason"] = str(exc)
    except (ImportError, OSError, RuntimeError) as exc:
        receipt["reason"] = "Local preview could not run: " + type(exc).__name__
    except Exception as exc:  # Playwright browser unavailable/closed, etc.
        receipt["reason"] = "Browser rehearsal unavailable: " + type(exc).__name__
    return receipt


def current_pass_receipt(record, journey=None):
    """Trusted, current receipt for functional stage gates, never visual sign-off.

    Read our own audit sidecar, not agent-submitted stage data. Never fall back
    to an older pass after a new failure, blocked sweep, edit, or stale digest.
    Closed is browser teardown, not another measurement.
    """
    from . import store
    try:
        digest = public_build(record)[2]
        for receipt in reversed(store.read_audit(record)):
            if receipt.get("event") != "designer_rehearsal" or receipt.get("run_id") != record.run_id:
                continue
            if receipt.get("status") == "closed":
                continue
            if journey is not None and receipt.get("journey") not in {None, journey}:
                continue
            if (receipt.get("status") != "passed" or receipt.get("build_id") != digest
                    or not isinstance(receipt.get("journey"), str) or not receipt["journey"].strip()):
                return None
            steps = validate_journey(receipt["steps"])
            views = receipt["viewports"]
            if not isinstance(views, list) or [v["width"] for v in views] != list(WIDTHS):
                return None
            for view in views:
                metrics = view["metrics"]
                if (view["status"] != "passed" or view["findings"] or not view["accessibility"]
                        or metrics["viewport"] != view["width"]
                        or metrics["navigation_type"] not in {"navigate", "reload"}
                        or len(view["steps"]) != len(steps)):
                    return None
                for action, expected in zip(view["steps"], steps):
                    if (action["result"] != "passed" or action["action"] != expected["action"]
                            or action["test_id"] != expected["test_id"]):
                        return None
            return receipt
    except (Unavailable, OSError, AttributeError, KeyError, TypeError, ValueError):
        return None
    return None
