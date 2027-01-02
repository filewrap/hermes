"""A short-lived development preview. The same server and browser pages span edits."""

from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from queue import Empty, Queue
from secrets import token_hex
from threading import Lock, Thread
from time import monotonic

from . import rehearsal as re


class _PublicFiles:
    """HTTP readers see a complete old or new map, never a partially published build."""
    def __init__(self):
        self._lock = Lock()
        self._files = {}

    def publish(self, files):
        with self._lock:
            self._files = dict(files)

    def get(self, name):
        with self._lock:
            return self._files.get(name)


_sessions = {}
_lock = Lock()


class _Session:
    # This is an idle browser lease, not a time/step limit on Designer work.
    idle_seconds = 300

    def __init__(self, key, current):
        self.key = key
        self.current = current
        self.id = token_hex(16)
        self.jobs = Queue()

    def active(self):
        r = self.current()
        return r is not None and "build" in r.completed_stages

    def run(self):
        """Keep the sync Playwright objects on one owning thread across tool calls."""
        pending = None
        last_use = monotonic()
        try:
            with ExitStack() as stack:
                surfaces = {}
                current_build = entry = None
                while True:
                    try:
                        pending = self.jobs.get(timeout=1)
                    except Empty:
                        if not self.active() or monotonic() - last_use >= self.idle_seconds:
                            break
                        continue
                    phase, name, steps, future = pending
                    if phase == "close_dev":
                        stack.close()
                        future.set_result({"run_id": self.key[1], "dev_session": self.id, "status": "closed"})
                        break
                    r = self.current()
                    re._still_active(self.active)
                    assets, new_entry, build_id = re.public_build(r)
                    if phase == "start_dev":
                        from playwright.sync_api import sync_playwright
                        public = _PublicFiles()
                        public.publish(assets)
                        origin = stack.enter_context(re.preview_server(public))
                        pw = stack.enter_context(sync_playwright())
                        browser = pw.chromium.launch(**re.launch_options())
                        stack.callback(browser.close)
                        surfaces = {w: stack.enter_context(re._surface(browser, origin, w)) for w in re.WIDTHS}
                    else:
                        if not surfaces or new_entry != entry:
                            raise re.Unavailable("Entry changed; start a new preview instead of claiming a reload.")
                        public.publish(assets)
                    previous = current_build
                    entry, current_build = new_entry, build_id
                    views = [re._inspect(s, origin, entry, w, steps, self.active, reload=phase=="reload_dev")
                             for w, s in surfaces.items()]
                    re._still_active(self.active)
                    if re.public_build(self.current())[2] != build_id:
                        raise re.Unavailable("Build changed during inspection; this rehearsal cannot verify it.")
                    receipt = {"run_id": self.key[1], "journey": name, "steps": steps,
                               "status": "passed" if all(v["status"]=="passed" for v in views) else "failed",
                               "viewports": views, "visual_critique": "unchecked", "dev_session": self.id,
                               "build_id": build_id, "previous_build_id": previous, "phase": phase}
                    future.set_result(receipt)
                    pending = None
                    last_use = monotonic()
        except Exception as exc:
            if pending is not None and not pending[-1].done():
                why = str(exc) if isinstance(exc, re.Unavailable) else type(exc).__name__
                pending[-1].set_exception(re.Unavailable("Live preview unavailable: " + why))
        finally:
            with _lock:
                if _sessions.get(self.key) is self:
                    del _sessions[self.key]
                while not self.jobs.empty():
                    job = self.jobs.get_nowait()
                    job[-1].set_exception(re.Unavailable("Live preview ended."))


def run(current, phase, session_id, name, steps):
    if phase not in {"start_dev", "reload_dev", "close_dev"}:
        raise ValueError("Unsupported rehearsal phase.")
    if phase != "close_dev":
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Name the visitor journey.")
        steps = re.validate_journey(steps)
    record = current()
    if record is None:
        raise re.Unavailable("Active run required.")
    key = (str(Path(record.home).resolve()), record.run_id)
    future = Future()
    with _lock:
        actor = _sessions.get(key)
        if phase == "start_dev":
            if actor:
                raise re.Unavailable("A live preview is already open for this run.")
            actor = _Session(key, current)
            _sessions[key] = actor
            actor.jobs.put((phase, name, steps, future))
            Thread(target=actor.run, daemon=True, name="hermes-designer-dev").start()
        else:
            if actor is None or actor.id != session_id:
                raise re.Unavailable("Live preview session not found; start a new preview.")
            actor.jobs.put((phase, name, steps, future))
    return future.result()
