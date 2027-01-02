"""Private storage and lifecycle helpers for interactive Telegram deep research."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from gateway.deep_research_sources import source_identity, write_observed_source_ledger

MAX_TURNS = 150
MAX_TURNS_CAP = 500
DEFAULT_MAX_TURNS = 150
REPORT_FORMATS = ("md", "pdf", "docx")
DEFAULT_REPORT_FORMAT = "md"
RESEARCH_DEPTHS = ("standard", "deep", "exhaustive")
DEFAULT_RESEARCH_DEPTH = "deep"
# Depth maps onto a mandatory angle count: every depth runs the 22+ design,
# deeper settings only widen the fan-out. One search-only worker per angle,
# dispatched in sequential joined batches of at most 4 (the existing
# delegation concurrency cap), so no global knob changes.
RESEARCH_ANGLE_TARGETS = {"standard": 22, "deep": 33, "exhaustive": 44}
RESEARCH_WORKER_BATCH = 4
RESEARCH_ANGLE_TYPES = ("plain", "dork", "forum", "news")


def angle_target_for_depth(depth: Any) -> int:
    return RESEARCH_ANGLE_TARGETS.get(
        str(depth or DEFAULT_RESEARCH_DEPTH).strip().lower(),
        RESEARCH_ANGLE_TARGETS[DEFAULT_RESEARCH_DEPTH])


def default_research_plan() -> list[dict[str, str]]:
    """Canonical task plan seeded into a fresh session's todo store.

    The plan is the agent's own task state (via ``TodoStore.restore``), never
    invented progress-card text: the card only renders todo_list results, so
    these tasks appear there once the agent adopts and updates them. Seeding
    guarantees a ledger exists even when the agent would otherwise never call
    ``todo_list`` — the completion gate can then judge real unfinished work
    instead of a missing ledger.
    """
    return [
        {"id": "dr-scope", "content": "Scope the question and record the angle ledger (22+ distinct angles) in research_notes.md before dispatch", "status": "pending"},
        {"id": "dr-search", "content": "Dispatch one search-only worker per angle in sequential batches of at most 4; merge returns deduped by source identity", "status": "pending"},
        {"id": "dr-read-verify", "content": "Read and cross-check source pages; ledger every read URL in research_notes.md", "status": "pending"},
        {"id": "dr-report", "content": "Write the cited report to report.md", "status": "pending"},
        {"id": "dr-verify", "content": "Read back report and notes; verify citations map to read URLs", "status": "pending"},
    ]
_SESSION_ID_RE = re.compile(r"^[a-f0-9]{12}$")
_USER_ID_RE = re.compile(r"^[0-9]{1,24}$")
RESEARCH_PROCESS_ID = uuid.uuid4().hex
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_ALLOWED_STATUS = {"starting", "running", "paused", "completed", "failed", "interrupted", "cancelled"}
_UNSET = object()


def _lock_for(path: Path) -> threading.RLock:
    key = str(path)
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _identity(user_id: str | int) -> str:
    value = str(user_id or "").strip()
    if not _USER_ID_RE.fullmatch(value):
        raise ValueError("Deep-research sessions require a numeric Telegram user ID")
    return value


def _base_dir(profile_home: str | Path, user_id: str | int) -> Path:
    home = Path(profile_home).expanduser().resolve(strict=False)
    base = home / "deep_research_sessions" / _identity(user_id)
    if base.resolve(strict=False) != base and not base.resolve(strict=False).is_relative_to(home):
        raise ValueError("Invalid deep-research storage path")
    return base


def _session_dir(profile_home: str | Path, user_id: str | int, session_id: str) -> Path:
    sid = str(session_id or "").strip().lower()
    if not _SESSION_ID_RE.fullmatch(sid):
        raise ValueError("Invalid deep-research session ID")
    base = _base_dir(profile_home, user_id)
    target = base / sid
    resolved_base = base.resolve(strict=False)
    resolved_target = target.resolve(strict=False)
    if not resolved_target.is_relative_to(resolved_base):
        raise ValueError("Deep-research session path escaped its private directory")
    return target


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".session-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def create_session(
    profile_home: str | Path,
    user_id: str | int,
    query: str,
    *,
    chat_id: str | int,
    chat_type: str,
    thread_id: str | int | None = None,
    custom_instructions: str = "",
    trigger_message_id: str | int | None = None,
    topic_create_random_id: int | None = None,
    max_turns: int | None = None,
    report_format: str | None = None,
    depth: str | None = None,
) -> dict[str, Any]:
    """Create a private session directory and a durable metadata record."""
    query = str(query or "").strip()
    if not query or len(query) > 4000:
        raise ValueError("Research query must contain 1–4,000 characters")
    custom_instructions = str(custom_instructions or "").strip()
    if len(custom_instructions) > 2000:
        raise ValueError("Custom instructions must be 2,000 characters or fewer")
    try:
        max_turns_value = DEFAULT_MAX_TURNS if max_turns is None else int(max_turns)
    except (TypeError, ValueError):
        raise ValueError("Max turns must be a number")
    if not 1 <= max_turns_value <= MAX_TURNS_CAP:
        raise ValueError(f"Max turns must be between 1 and {MAX_TURNS_CAP}")
    report_format_value = str(report_format or DEFAULT_REPORT_FORMAT).strip().lower()
    if report_format_value not in REPORT_FORMATS:
        raise ValueError("Report format must be md, pdf, or docx")
    depth_value = str(depth or DEFAULT_RESEARCH_DEPTH).strip().lower()
    if depth_value not in RESEARCH_DEPTHS:
        raise ValueError("Research depth must be standard, deep, or exhaustive")
    base = _base_dir(profile_home, user_id)
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    for _ in range(5):
        session_id = uuid.uuid4().hex[:12]
        directory = _session_dir(profile_home, user_id, session_id)
        try:
            directory.mkdir(mode=0o700)
            break
        except FileExistsError:
            continue
    else:
        raise RuntimeError("Could not allocate a unique deep-research session directory")
    record: dict[str, Any] = {
        "session_id": session_id,
        "user_id": _identity(user_id),
        "chat_id": str(chat_id),
        "chat_type": str(chat_type or "unknown"),
        "thread_id": str(thread_id) if thread_id is not None else None,
        "trigger_message_id": str(trigger_message_id) if trigger_message_id is not None else None,
        "latest_reply_message_id": None,
        "topic_create_random_id": int(topic_create_random_id or (secrets.randbits(63) or 1)),
        "query": query,
        "custom_instructions": custom_instructions,
        "status": "starting",
        "phase": "starting",
        "failure_class": None,
        "artifact_status": "not_checked",
        "run_process_id": RESEARCH_PROCESS_ID,
        "verified_report_sha256": None,
        "final_response_status": "pending",
        "max_turns": max_turns_value,
        "report_format": report_format_value,
        "depth": depth_value,
        "shell_access": True,
        "compaction_allowed": True,
        "tools_allowed": True,
        "mcps_allowed": True,
        "created_at": _utc_now(),
        "updated_at": _utc_now(),
        "session_dir": str(directory.resolve()),
        "report_file": "report.md",
        "notes_file": "research_notes.md",
        "checkpoint_file": "checkpoint.json",
    }
    try:
        with _lock_for(directory / "session.json"):
            _write_json(directory / "session.json", record)
    except BaseException:
        try:
            (directory / "session.json").unlink(missing_ok=True)
            directory.rmdir()
        except OSError:
            pass
        raise
    return record


def resolve_session_dir(profile_home: str | Path, user_id: str | int, session_id: str) -> Path:
    """Return an existing session directory only when its durable record matches the owner."""
    directory = _session_dir(profile_home, user_id, session_id)
    record_path = directory / "session.json"
    if not record_path.is_file():
        raise FileNotFoundError("Deep-research session does not exist")
    resolved = directory.resolve(strict=True)
    base = _base_dir(profile_home, user_id).resolve(strict=True)
    if not resolved.is_relative_to(base):
        raise ValueError("Deep-research session escaped its private directory")
    record = load_session(profile_home, user_id, session_id)
    if record.get("session_id") != session_id or record.get("user_id") != _identity(user_id):
        raise PermissionError("Deep-research session owner mismatch")
    return resolved


def load_session(profile_home: str | Path, user_id: str | int, session_id: str) -> dict[str, Any]:
    directory = _session_dir(profile_home, user_id, session_id)
    path = directory / "session.json"
    with _lock_for(path):
        record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError("Deep-research session record is invalid")
    if record.get("user_id") != _identity(user_id):
        raise PermissionError("Deep-research session owner mismatch")
    if record.get("session_id") != str(session_id):
        raise ValueError("Deep-research session ID mismatch")
    return record


def update_session(
    profile_home: str | Path,
    user_id: str | int,
    session_id: str,
    **changes: Any,
) -> dict[str, Any]:
    """Update only known lifecycle fields while preserving session ownership."""
    allowed = {
        "status", "thread_id", "trigger_message_id", "latest_reply_message_id",
        "progress_message_id", "phase", "failure_class", "topic_create_random_id",
        "last_error", "completed_at",
        "artifact_status", "final_response_status", "run_process_id", "verified_report_sha256",
        "max_turns", "report_format", "depth", "custom_instructions",
    }
    unknown = set(changes) - allowed
    if unknown:
        raise ValueError("Unsupported deep-research session fields: " + ", ".join(sorted(unknown)))
    for field, length in (("run_process_id", 32), ("verified_report_sha256", 64)):
        if field in changes and changes[field] is not None and (
            not isinstance(changes[field], str) or len(changes[field]) != length
            or not re.fullmatch(r"[0-9a-f]+", changes[field])
        ):
            raise ValueError(f"Invalid deep-research {field}")
    if "status" in changes and changes["status"] not in _ALLOWED_STATUS:
        raise ValueError("Invalid deep-research session status")
    if "max_turns" in changes:
        try:
            changes["max_turns"] = int(changes["max_turns"])
        except (TypeError, ValueError):
            raise ValueError("Max turns must be a number")
        if not 1 <= changes["max_turns"] <= MAX_TURNS_CAP:
            raise ValueError(f"Max turns must be between 1 and {MAX_TURNS_CAP}")
    if "report_format" in changes:
        changes["report_format"] = str(changes["report_format"] or "").strip().lower()
        if changes["report_format"] not in REPORT_FORMATS:
            raise ValueError("Report format must be md, pdf, or docx")
    if "depth" in changes:
        changes["depth"] = str(changes["depth"] or "").strip().lower()
        if changes["depth"] not in RESEARCH_DEPTHS:
            raise ValueError("Research depth must be standard, deep, or exhaustive")
    if "custom_instructions" in changes:
        changes["custom_instructions"] = str(changes["custom_instructions"] or "").strip()[:2000]
    if "artifact_status" in changes and changes["artifact_status"] not in {"not_checked", "ready", "invalid"}:
        raise ValueError("Invalid deep-research artifact status")
    if "final_response_status" in changes and changes["final_response_status"] not in {"pending", "delivered", "failed", "interrupted"}:
        raise ValueError("Invalid deep-research final-response status")
    if "last_error" in changes:
        changes["last_error"] = str(changes["last_error"] or "")[:500]
    for field in ("thread_id", "trigger_message_id", "latest_reply_message_id", "progress_message_id"):
        if field in changes and changes[field] is not None:
            changes[field] = str(changes[field])[:100]
    for field in ("phase", "failure_class"):
        if field in changes and changes[field] is not None:
            changes[field] = str(changes[field])[:160]
    path = _session_dir(profile_home, user_id, session_id) / "session.json"
    with _lock_for(path):
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get("user_id") != _identity(user_id):
            raise PermissionError("Deep-research session owner mismatch")
        record.update(changes)
        record["updated_at"] = _utc_now()
        _write_json(path, record)
    return record


def claim_session_for_resume(
    profile_home: str | Path,
    user_id: str | int,
    session_id: str,
    *,
    accept_artifact_drift: bool = False,
) -> dict[str, Any] | None:
    """Atomically claim one paused/interrupted session before starting resume work.

    ``accept_artifact_drift`` is only for an explicit owner reconcile: the
    on-disk notes/report are newer than their checkpoint snapshots, and the
    owner has reviewed the difference. Identity, topic, task-ledger, and
    evidence discrepancies still block.
    """
    path = _session_dir(profile_home, user_id, session_id) / "session.json"
    with _lock_for(path):
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get("user_id") != _identity(user_id):
            raise PermissionError("Deep-research session owner mismatch")
        if record.get("status") not in {"paused", "interrupted"}:
            return None
        validate_resume_state(profile_home, user_id, session_id, accept_artifact_drift=accept_artifact_drift)
        record["status"] = "starting"
        record["phase"] = "resuming"
        record["final_response_status"] = "pending"
        record["updated_at"] = _utc_now()
        _write_json(path, record)
    update_checkpoint_metadata(profile_home, user_id, session_id)
    return record


def _read_checkpoint_artifact(session_dir: Path, filename: str, *, with_digest: bool = False) -> dict[str, Any]:
    """Read a named artifact only when it is a regular file inside this session."""
    path = session_dir / filename
    try:
        if path.is_symlink():
            return {"file": filename, "content": "", "error": "symbolic links are not checkpointed"}
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(session_dir) or not resolved.is_file():
            return {"file": filename, "content": "", "error": "not a regular session file"}
        if with_digest:
            data = resolved.read_bytes()
            return {"file": filename, "content": data.decode("utf-8", errors="replace"),
                    "sha256": hashlib.sha256(data).hexdigest()}
        return {"file": filename, "content": resolved.read_text(encoding="utf-8", errors="replace")}
    except FileNotFoundError:
        return {"file": filename, "content": ""}
    except Exception as exc:
        return {"file": filename, "content": "", "error": type(exc).__name__}


_TRACKING_QUERY_KEYS = frozenset({"fbclid", "gclid"})


def _url_identity(value: Any) -> tuple[str, str] | None:
    """Canonicalize an HTTP(S) URL for evidence matching, returning URL and host.

    The key identifies the page, not the byte string that named it: a ``www.``
    prefix and tracker query params (``utm_*``, ``fbclid``, ``gclid``) never
    distinguish two citations of the same page. Other query params are kept,
    so pages that differ only by a meaningful query still differ.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None
        host = parsed.hostname.lower().removeprefix("www.")
        netloc = parsed.netloc.lower()
        if "@" in netloc:
            userinfo, hostport = netloc.rsplit("@", 1)
            netloc = userinfo + "@" + hostport.removeprefix("www.")
        else:
            netloc = netloc.removeprefix("www.")
        query = urlencode([
            (key, item) for key, item in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_QUERY_KEYS
        ], doseq=True)
        key = urlunsplit((parsed.scheme.lower(), netloc, parsed.path.rstrip("/") or "/", query, ""))
        return key, host
    except (TypeError, ValueError):
        return None


def _read_url_aliases(evidence: Any, read_url_keys: set[str]) -> dict[str, str]:
    """Requested→final URL pairs for redirect reads, keyed canonically.

    A citation may name either end of a redirect (the URL the agent asked for,
    or the final URL the provider recorded); both resolve to the same read page.
    Only pairs whose target is a recorded read page count.
    """
    stored = evidence.get("read_url_aliases") if isinstance(evidence, dict) else None
    mapping: dict[str, str] = {}
    if isinstance(stored, dict):
        for alias_raw, target_raw in stored.items():
            alias_id = _url_identity(alias_raw)
            target_id = _url_identity(target_raw)
            if alias_id and target_id and target_id[0] in read_url_keys and alias_id[0] != target_id[0]:
                mapping[alias_id[0]] = target_id[0]
    return mapping


_REFERENCE_ROW_BRACKET = re.compile(r"^\s*(?:[-*+]\s+)?\[([0-9]+)\]\s*:?\s*(.*)$")
_REFERENCE_ROW_NUMBERED = re.compile(r"^\s*(?:[-*+]\s+)?([0-9]+)[.)]\s+(.*)$")
_REFERENCE_ROW_LINK = re.compile(r"^\s*(?:[-*+]\s+)?\[[^\]]+\]\(<?https?://", re.I)
_REFERENCE_TITLE = re.compile(r"^(?:references|sources|bibliography):?$", re.I)
_URLS_IN_TEXT = re.compile(r"https?://[^\s<>\[\]\"\x60]+", re.I)
_NUMERIC_CITATION = re.compile(r"(?<!\\)\[([0-9]+(?:[ \t]*(?:[-–,;])[ \t]*[0-9]+)*)\]")
_LABEL_CONTEXT = re.compile(r"\b(?:appendix|appendices|table|figure|fig\.?|equation|eq\.?|section)\s*$", re.I)


def _text_url_keys(text: str) -> set[str]:
    keys = set()
    for match in _URLS_IN_TEXT.finditer(text):
        raw = match[0]
        # Angle-delimited destinations are unambiguous even when ending in punctuation.
        if match.start() == 0 or text[match.start() - 1] != "<":
            raw = raw.rstrip(".,;:!?")
            excess = raw.count(")") - raw.count("(")
            while excess > 0 and raw.endswith(")"):
                raw = raw[:-1]
                excess -= 1
        identity = _url_identity(raw)
        if identity:
            keys.add(identity[0])
    return keys


def _reference_title(line: str) -> bool:
    if line.startswith(("    ", "\t")):
        return False
    title = re.sub(r"^ {0,3}#{1,6}[ \t]+", "", line.rstrip())
    title = re.sub(r"[ \t]+#+$", "", title).strip().removesuffix(":").rstrip()
    if title.startswith(("**", "__")) and title.endswith(title[:2]):
        title = title[2:-2].strip()
    return bool(_REFERENCE_TITLE.fullmatch(title))


def _report_sections(report: str) -> tuple[str, list[str]]:
    """Only real, standalone reference headings count, never prose or fenced code."""
    body: list[str] = []
    sections: list[list[str]] = []
    current = None
    reference_level = 0
    fence = ""
    lines = report.splitlines()
    for index, line in enumerate(lines):
        marker = re.match(r"^ {0,3}(\x60{3,}|~{3,})(.*)$", line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = ""
            continue
        if marker:
            fence = marker[1]
            continue
        heading = re.match(r"^ {0,3}(#{1,6})[ \t]", line)
        next_line = lines[index + 1].strip() if index + 1 < len(lines) else ""
        setext = 1 if re.fullmatch(r"=+", next_line) else 2 if re.fullmatch(r"-+", next_line) else 0
        level = len(heading[1]) if heading else setext if line.strip() else 0
        if _reference_title(line):
            current = []
            reference_level = level or 2
            sections.append(current)
            continue
        if level and level <= reference_level:
            current = None
        # A Markdown code span is an example, not a citation or reference URL.
        line = re.sub(r"(\x60+)(.*?)\1", "", line)
        (body if current is None else current).append(line)
    return "\n".join(body), ["\n".join(section) for section in sections]


def _parse_reference_rows(section: str) -> dict[str, set[str]]:
    """Read explicit and position-numbered Markdown references, including wrapped links."""
    rows: list[tuple[str, str]] = []
    continuing = False
    for line in section.splitlines():
        match = _REFERENCE_ROW_BRACKET.match(line) or _REFERENCE_ROW_NUMBERED.match(line)
        if match:
            rows.append((match[1].lstrip("0") or "0", match[2]))
        elif continuing and line.startswith(("  ", "\t")) and line.strip() and not line.lstrip().startswith(("- ", "* ", "+ ")):
            key, rest = rows[-1]
            rows[-1] = key, rest + "\n" + line.strip()
        elif _REFERENCE_ROW_LINK.match(line):
            rows.append((str(len(rows) + 1), line))
        else:
            continuing = False
            continue
        continuing = True
    result: dict[str, set[str]] = {}
    for key, line in rows:
        result.setdefault(key, set()).update(_text_url_keys(line))
    return result


def _decimal_successor(value: str) -> str:
    prefix = value.rstrip("9")
    suffix = "0" * (len(value) - len(prefix))
    return prefix[:-1] + str(int(prefix[-1]) + 1) + suffix if prefix else "1" + suffix


def _linked_destination(tail: str) -> set[str]:
    """Read one inline-link destination, not following citations or a link title."""
    text = tail[1:].lstrip()
    if text.startswith("<"):
        raw = text[1:text.find(">")] if ">" in text else ""
    else:
        depth = 0
        end = 0
        for char in text:
            if char.isspace() or char == ")" and depth == 0:
                break
            depth += (char == "(") - (char == ")")
            end += 1
        raw = text[:end]
    identity = _url_identity(raw)
    return {identity[0]} if identity else {""}


def _cited_ids(body: str, row_ids: set[str]) -> tuple[set[str], dict[str, set[str]]]:
    def by_number(n):
        return len(n), n

    ids: set[str] = set()
    links: dict[str, set[str]] = {}
    for line in body.splitlines():
        for match in _NUMERIC_CITATION.finditer(line):
            if _LABEL_CONTEXT.search(line[:match.start()]):
                continue
            group: set[str] = set()
            for token in re.split(r"\s*[,;]\s*", match[1]):
                endpoints = [n.lstrip("0") or "0" for n in re.split(r"\s*[-–]\s*", token)]
                if len(endpoints) == 1:
                    group.add(endpoints[0])
                    continue
                # Never allocate in proportion to a written range, only to real rows.
                lo, hi = endpoints
                between = {n for n in row_ids if by_number(lo) <= by_number(n) <= by_number(hi)}
                if lo not in between or hi not in between:
                    group.add(token)
                else:
                    ordered = sorted(between, key=by_number)
                    if any(_decimal_successor(a) != b for a, b in zip(ordered, ordered[1:])):
                        group.add(token)
                group.update(between)
            ids.update(group)
            # A linked citation is also a claim about the link destination, not
            # just its numeric label. It must agree with the observed reference.
            tail = line[match.end():]
            if tail.startswith("("):
                keys = _linked_destination(tail)
                for key in group:
                    links.setdefault(key, set()).update(keys)
    return ids, links


def merge_research_evidence(previous: Any, current: Any) -> dict[str, Any]:
    """Merge measured tool evidence from turns without trusting model-authored counts."""
    previous = previous if isinstance(previous, dict) else {}
    current = current if isinstance(current, dict) else {}
    result_urls: set[str] = set()
    read_urls: set[str] = set()
    for value in (previous.get("result_urls", []), current.get("result_urls", [])):
        for item in value if isinstance(value, list) else ():
            identity = _url_identity(item)
            if identity:
                result_urls.add(identity[0])
    for value in (previous.get("read_urls", []), current.get("read_urls", [])):
        for item in value if isinstance(value, list) else ():
            identity = _url_identity(item)
            if identity:
                read_urls.add(identity[0])
    sources: dict[str, dict[str, str]] = {}
    for snapshot in (previous, current):
        values = snapshot.get("read_sources", [])
        for item in values if isinstance(values, list) else ():
            source = source_identity(item)
            if source and _url_identity(source["url"])[0] in read_urls:
                old = sources.get(source["url"], {})
                if not source["title"]:
                    source["title"] = old.get("title", "")
                sources[source["url"]] = source
    aliases: dict[str, str] = {}
    for snapshot in (previous, current):
        stored = snapshot.get("read_url_aliases")
        if isinstance(stored, dict):
            for alias_raw, target_raw in stored.items():
                alias_id = _url_identity(alias_raw)
                target_id = _url_identity(target_raw)
                if alias_id and target_id and alias_id[0] != target_id[0]:
                    aliases[alias_id[0]] = target_id[0]
    for source in sources.values():
        alias_id = _url_identity(source.get("requested_url")) if source.get("requested_url") else None
        final_id = _url_identity(source["url"])
        if alias_id and final_id and alias_id[0] != final_id[0]:
            aliases[alias_id[0]] = final_id[0]
    # An alias is only evidence for a page that was actually read; a redirect
    # never manufactures a second read page or a second host for gate 1.
    aliases = {alias: target for alias, target in aliases.items() if target in read_urls}
    try:
        # Each call supplies a run-wide snapshot, not a delta; max avoids counting
        # that same snapshot repeatedly as tool results checkpoint the session.
        searches = max(0, int(previous.get("searches", 0)), int(current.get("searches", 0)))
    except (TypeError, ValueError):
        searches = max(0, int(previous.get("searches", 0) or 0))
    return {
        "searches": searches,
        "result_urls": sorted(result_urls),
        "read_urls": sorted(read_urls),
        "read_sources": sorted(sources.values(), key=lambda row: row["url"]),
        "read_url_aliases": dict(sorted(aliases.items())),
    }


@dataclass(frozen=True)
class ResearchReviewIssue:
    code: str
    message: str
    items: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResearchArtifactReview:
    issues: tuple[ResearchReviewIssue, ...]
    report_sha256: str | None = None

    @property
    def ok(self) -> bool:
        return not self.issues


_ANGLE_ROW = re.compile(
    r"^\s*[-*+]\s*(A[0-9]{2,3})\s*\|\s*type:\s*([a-z]+)\s*\|[^|]*\|\s*worker:\s*([a-z-]+)\s*\|"
    r"\s*sources:\s*(.*)$", re.I | re.M)
_DEDUPE_LINE = re.compile(
    r"Dedupe:\s*returned\s+([0-9]+),\s*duplicates removed\s+([0-9]+),\s*unique\s+([0-9]+)", re.I)


def _angle_ledger_issues(notes: str, report: str, depth: str, issue) -> None:
    """22+ gate: angles recorded, one worker each, deduped merge, honest shortfall.

    The ledger lives in research_notes.md, one row per angle:
    ``- A01 | type: plain|dork|forum|news | angle: ... | worker:
    completed|replaced|failed-declared | sources: <urls>`` plus a
    ``Dedupe: returned N, duplicates removed M, unique K`` line whose counts
    must match the canonical source identities across rows (registry
    repeat-free: a source returned by several angles counts once).
    """
    target = angle_target_for_depth(depth)
    rows: dict[str, tuple[str, str, str]] = {}
    for match in _ANGLE_ROW.finditer(notes):
        rows.setdefault(match.group(1).upper(),
                        (match.group(2).lower(), match.group(3).lower(), match.group(4)))
    shortfall = bool(re.search(r"shortfall declared", notes, re.I))
    if len(rows) < target and not shortfall:
        issue("insufficient_angles",
              f"Angle ledger records {len(rows)} distinct angle(s); {depth} depth requires "
              f"{target} angles recorded before dispatch, or an honest shortfall declaration "
              "for a topic that supports fewer.")
    if shortfall and "shortfall" not in report.lower():
        issue("shortfall_not_in_report",
              "A shortfall is declared in the notes but not stated in report.md.")
    types = {row[0] for row in rows.values()}
    missing_types = [t for t in ("dork", "forum", "news") if t not in types]
    if rows and missing_types:
        issue("missing_angle_types",
              "Angle ledger has no angle of type: " + ", ".join(missing_types)
              + " (dork angles use site:/inurl:/intitle:/filetype: operators).",
              missing_types)
    failed = [aid for aid, row in rows.items()
              if row[1] not in {"completed", "replaced", "failed-declared"}]
    if failed:
        issue("worker_failure_undeclared",
              "Angle worker(s) neither completed, replaced, nor declared failed: "
              + ", ".join(sorted(failed)), failed)
    returned: list[str] = []
    for _type, _worker, sources in rows.values():
        for raw in _URLS_IN_TEXT.findall(sources):
            identity = _url_identity(raw.rstrip(".,;:!?"))
            if identity:
                returned.append(identity[0])
    unique = set(returned)
    dedupe = _DEDUPE_LINE.search(notes)
    if rows and not dedupe:
        issue("missing_dedupe",
              "No dedupe line recorded; merge worker returns deduped by source identity "
              "and record 'Dedupe: returned N, duplicates removed M, unique K'.")
    elif dedupe:
        claimed = tuple(int(dedupe.group(i)) for i in (1, 2, 3))
        actual = (len(returned), len(returned) - len(unique), len(unique))
        if claimed != actual:
            issue("dedupe_mismatch",
                  f"Dedupe line claims returned/duplicates/unique {claimed} but the angle "
                  f"ledger sources give {actual}.")


def _session_depth(directory: Path) -> str | None:
    try:
        record = json.loads((directory / "session.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    depth = str(record.get("depth") or "").strip().lower() if isinstance(record, dict) else ""
    return depth if depth in RESEARCH_DEPTHS else None


def review_research_artifacts(session_dir: str | Path, evidence: Any,
                              depth: str | None = None) -> ResearchArtifactReview:
    """Check citations against tool-observed reads, without claiming the sources prove the text.

    Collect independent repairs in order. Skip downstream symptoms when their
    prerequisite is absent. Only the exact successfully reviewed bytes get a digest.
    """
    directory = Path(session_dir).resolve(strict=True)
    artifact = _read_checkpoint_artifact(directory, "report.md", with_digest=True)
    report = artifact.get("content", "")
    notes = _read_checkpoint_artifact(directory, "research_notes.md").get("content", "")
    issues: list[ResearchReviewIssue] = []

    def issue(code: str, message: str, items=()) -> None:
        issues.append(ResearchReviewIssue(code, message, tuple(sorted(set(items)))))

    evidence = evidence if isinstance(evidence, dict) else {}
    raw_reads = evidence.get("read_urls", [])
    read = dict(
        identity for raw in (raw_reads if isinstance(raw_reads, (list, set, tuple)) else ())
        if (identity := _url_identity(raw)) is not None
    )
    aliases = _read_url_aliases(evidence, set(read))
    hosts = set(read.values())
    # A real session (depth on its record, or passed by the caller) is judged
    # by the 22+ angle gate; the old two-source floor is not a passing
    # standard there. Bare artifact dirs without a session keep the legacy
    # citation-only gate.
    gated_depth = (str(depth).strip().lower() if depth else None) or _session_depth(directory)
    if gated_depth not in RESEARCH_DEPTHS:
        gated_depth = None
    if gated_depth is None and (len(read) < 2 or len(hosts) < 2):
        issue("insufficient_reads", "Fewer than two successfully read source pages from independent websites are recorded "
              f"(recorded: {len(read)} page(s) from {len(hosts)} website(s)).")
    if not notes.strip():
        issue("missing_ledger", "The private source ledger is missing; document the successfully read pages in research_notes.md.")
    else:
        noted = {aliases.get(url, url) for url in _text_url_keys(notes)}
        missing = set(read) - noted
        if missing:
            issue("unrecorded_reads", "The private source ledger does not document the source pages actually read.", missing)
    if not report.strip():
        issue("missing_report", "A non-empty cited report has not been written.")
        return ResearchArtifactReview(tuple(issues))

    body, sections = _report_sections(report)
    if not sections:
        issue("missing_references", "The report has no References or Sources section.")
        return ResearchArtifactReview(tuple(issues))
    prose = "\n".join(line for line in body.splitlines()
                     if not re.match(r"^ {0,3}#{1,6}[ \t]", line))
    if not any(ch.isalpha() for ch in _NUMERIC_CITATION.sub("", prose)):
        issue("missing_findings", "The report has citations but no written findings outside its headings and source list.")
    rows: dict[str, set[str]] = {}
    for section in sections:
        for key, urls in _parse_reference_rows(section).items():
            rows.setdefault(key, set()).update(urls)
    cited, links = _cited_ids(body, set(rows))
    missing_rows = cited - rows.keys()
    if missing_rows:
        issue("missing_reference_rows", "A numbered citation has no matching reference row; correct the citation or add its source.", missing_rows)
    valid_rows = set()
    cited_pages = set()
    unread = set()
    for key in cited.intersection(rows):
        pages = {aliases.get(url, url) for url in rows[key]}
        linked = {aliases.get(url, url) for url in links.get(key, ())}
        if not pages or not pages.issubset(read) or not linked.issubset(pages):
            unread.add(key)
        else:
            valid_rows.add(key)
            cited_pages.update(pages)
    if unread:
        issue("unread_reference", "The report cites a source without a matching successfully read page; "
              "verify every URL on the listed reference rows.", unread)
    if gated_depth is not None:
        _angle_ledger_issues(notes, report, gated_depth, issue)
        if not valid_rows and not (unread or missing_rows):
            issue("insufficient_citations",
                  "The report cites no successfully read page; the parent must re-read "
                  "every cited source itself — worker summaries are not read evidence.")
    elif (len(valid_rows) < 2 or len({read[url] for url in cited_pages}) < 2) and not (unread or missing_rows):
        issue("insufficient_independent_citations",
              "The report does not cite at least two independently hosted pages that were successfully read.")
    return ResearchArtifactReview(tuple(issues), None if issues else artifact["sha256"])


def validate_research_artifacts(session_dir: str | Path, evidence: Any) -> tuple[bool, str]:
    """Backward-compatible gate for checkpoint and existing gateway callers."""
    review = review_research_artifacts(session_dir, evidence)
    return review.ok, review.issues[0].message if review.issues else ""


def save_checkpoint(
    profile_home: str | Path,
    user_id: str | int,
    session_id: str,
    *,
    todos: Any = _UNSET,
    todo_revision: int | None = None,
    phase: str | None = None,
    status: str | None = None,
    last_error: str | None = None,
    latest_reply_message_id: str | int | None = None,
    research_evidence: Any = _UNSET,
    tool_history: Any = _UNSET,
) -> dict[str, Any]:
    """Atomically checkpoint actual todos and the current private notes/report files."""
    directory = resolve_session_dir(profile_home, user_id, session_id)
    session = load_session(profile_home, user_id, session_id)
    path = directory / "checkpoint.json"
    try:
        with _lock_for(path):
            previous = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            if path.is_file() and (not isinstance(previous, dict) or previous.get("session_id") != str(session_id)):
                raise ValueError("Deep-research checkpoint is invalid; refusing to replace saved state")
            # Only the todo store can establish which measured snapshot is newer.
            # Late callbacks may still contribute useful evidence/network outcomes.
            old_todos = previous.get("todos", [])
            old_revision = previous.get("todo_revision")
            if type(old_revision) is not int or old_revision <= 0:
                old_revision = None
            if todo_revision is not None and (type(todo_revision) is not int or todo_revision <= 0):
                raise ValueError("Deep-research todo_revision must be a positive integer")
            current_revision = old_revision
            current_todos = old_todos
            if todos is not _UNSET:
                if old_revision is None or (todo_revision is not None and todo_revision > old_revision):
                    current_todos = todos
                    current_revision = todo_revision
            if not isinstance(current_todos, list):
                current_todos = []
            current_evidence = (previous.get("research_evidence", {}) if research_evidence is _UNSET
                                else merge_research_evidence(previous.get("research_evidence"), research_evidence))
            if research_evidence is not _UNSET:
                # Only observed tool metadata generates entries, never search hits,
                # report citations, or an unvalidated read-only resume checkpoint.
                write_observed_source_ledger(directory, current_evidence.get("read_sources", []))
            record = {
                "session_id": str(session_id),
                "status": status or session.get("status") or previous.get("status", "running"),
                "phase": str(phase or previous.get("phase") or "research")[:160],
                "todos": current_todos,
                **({"todo_revision": current_revision} if current_revision is not None else {}),
                "research_evidence": current_evidence if isinstance(current_evidence, dict) else {},
                "tool_history": (previous.get("tool_history", []) if tool_history is _UNSET else tool_history),
                "query": session.get("query"),
                "user_id": session.get("user_id"),
                "source_ledger": _read_checkpoint_artifact(directory, "research_notes.md"),
                "partial_report": _read_checkpoint_artifact(directory, "report.md"),
                "last_error": str(last_error if last_error is not None else previous.get("last_error", ""))[:500],
                "session_dir": str(directory.resolve()),
                "chat_id": str(session.get("chat_id") or ""),
                "chat_type": str(session.get("chat_type") or "unknown"),
                "thread_id": session.get("thread_id"),
                "trigger_message_id": session.get("trigger_message_id"),
                "latest_reply_message_id": (str(latest_reply_message_id)
                                            if latest_reply_message_id is not None
                                            else session.get("latest_reply_message_id")),
                "progress_message_id": session.get("progress_message_id"),
                "failure_class": session.get("failure_class"),
                "artifact_status": session.get("artifact_status", "not_checked"),
                "final_response_status": session.get("final_response_status", "pending"),
                "updated_at": _utc_now(),
            }
            _write_json(path, record)
    except Exception:
        raise
    changes: dict[str, Any] = {"phase": record["phase"]}
    if status is not None:
        changes["status"] = status
    if last_error is not None:
        changes["last_error"] = last_error
    if latest_reply_message_id is not None:
        changes["latest_reply_message_id"] = str(latest_reply_message_id)
    update_session(profile_home, user_id, session_id, **changes)
    return record


def update_checkpoint_metadata(
    profile_home: str | Path,
    user_id: str | int,
    session_id: str,
    *,
    latest_reply_message_id: Any = _UNSET,
    progress_message_id: Any = _UNSET,
) -> dict[str, Any]:
    """Refresh lightweight task-chain metadata without rereading large research artifacts."""
    directory = resolve_session_dir(profile_home, user_id, session_id)
    session = load_session(profile_home, user_id, session_id)
    path = directory / "checkpoint.json"
    with _lock_for(path):
        previous = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if path.is_file() and (not isinstance(previous, dict) or previous.get("session_id") != str(session_id)):
            raise ValueError("Deep-research checkpoint is invalid; refusing to replace saved state")
        if not path.is_file():
            previous = {
                "session_id": str(session_id), "todos": [],
                "source_ledger": {"file": "research_notes.md", "content": ""},
                "partial_report": {"file": "report.md", "content": ""},
                "phase": str(session.get("phase") or "starting"),
                "last_error": "",
            }
        previous.update({
            "status": str(session.get("status") or "starting"),
            "session_dir": str(directory.resolve()),
            "chat_id": str(session.get("chat_id") or ""),
            "chat_type": str(session.get("chat_type") or "unknown"),
            "thread_id": session.get("thread_id"),
            "trigger_message_id": session.get("trigger_message_id"),
            "latest_reply_message_id": session.get("latest_reply_message_id"),
            "progress_message_id": session.get("progress_message_id"),
            "failure_class": session.get("failure_class"),
            "artifact_status": session.get("artifact_status", "not_checked"),
            "final_response_status": session.get("final_response_status", "pending"),
            "updated_at": _utc_now(),
        })
        if latest_reply_message_id is not _UNSET:
            previous["latest_reply_message_id"] = (
                str(latest_reply_message_id) if latest_reply_message_id is not None else None
            )
        if progress_message_id is not _UNSET:
            previous["progress_message_id"] = (
                str(progress_message_id) if progress_message_id is not None else None
            )
        _write_json(path, previous)
    return previous


def load_checkpoint(profile_home: str | Path, user_id: str | int, session_id: str) -> dict[str, Any]:
    """Load an owner-bound checkpoint; return an empty initial checkpoint when none exists."""
    directory = resolve_session_dir(profile_home, user_id, session_id)
    path = directory / "checkpoint.json"
    if not path.is_file():
        session = load_session(profile_home, user_id, session_id)
        return {
            "session_id": str(session_id), "status": session.get("status", "starting"),
            "phase": session.get("phase", "starting"), "todos": [],
            "source_ledger": {"file": "research_notes.md", "content": ""},
            "partial_report": {"file": "report.md", "content": ""},
        }
    with _lock_for(path):
        value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("session_id") != str(session_id):
        raise ValueError("Deep-research checkpoint is invalid")
    return value


def validate_resume_state(profile_home: str | Path, user_id: str | int, session_id: str,
                           *, accept_artifact_drift: bool = False) -> dict[str, Any]:
    """Read and compare durable state without repairing, overwriting or claiming it.

    A discrepancy requires owner review, not a model-invented recovery plan.
    Older checkpoints may omit newly introduced optional fields, but must retain
    their original identity, topic, task ledger and artifact snapshots.
    ``accept_artifact_drift`` only waives the notes/report snapshot-equality
    check, for an explicit owner reconcile; every other discrepancy still blocks.
    """
    directory = resolve_session_dir(profile_home, user_id, session_id)
    session = load_session(profile_home, user_id, session_id)
    path = directory / "checkpoint.json"
    if not path.is_file() or path.is_symlink():
        raise ValueError("checkpoint.json is missing or is a symbolic link")
    checkpoint = load_checkpoint(profile_home, user_id, session_id)
    issues = []
    for key in ("session_id", "chat_id", "thread_id", "session_dir", "status"):
        if key not in checkpoint:
            issues.append(f"{key} is missing from checkpoint.json")
    for key in ("session_id", "chat_id", "thread_id", "session_dir", "status",
                "artifact_status", "final_response_status", "progress_message_id",
                "latest_reply_message_id", "query", "user_id"):
        if key in checkpoint and checkpoint.get(key) != session.get(key):
            issues.append(f"{key} differs between session.json and checkpoint.json")
    if not session.get("thread_id"):
        issues.append("the original research topic is missing")
    if not str(session.get("query") or "").strip():
        issues.append("the original question is missing")
    todos = checkpoint.get("todos")
    if not isinstance(todos, list):
        issues.append("the task ledger is missing or invalid")
    else:
        ids = set()
        for item in todos:
            if (not isinstance(item, dict) or not item.get("id") or not item.get("content")
                    or item.get("status") not in {"pending", "in_progress", "completed", "cancelled"}):
                issues.append("the task ledger contains an invalid task")
                break
            if item["id"] in ids:
                issues.append("the task ledger contains duplicate task IDs")
                break
            ids.add(item["id"])
    evidence = checkpoint.get("research_evidence", {})
    if (not isinstance(evidence, dict)
            or not isinstance(evidence.get("searches", 0), int)
            or evidence.get("searches", 0) < 0
            or any(not isinstance(evidence.get(key, []), list) for key in ("read_urls", "result_urls"))):
        issues.append("the durable research evidence is invalid")
    elif (not isinstance(evidence.get("read_sources", []), list)
          or any(not source_identity(item) or _url_identity(item.get("url")) not in {
              _url_identity(url) for url in evidence.get("read_urls", [])
          } for item in evidence.get("read_sources", []))):
        issues.append("the durable source-read identities are invalid or lack successful read evidence")
    history = checkpoint.get("tool_history")
    has_work = isinstance(evidence, dict) and bool(evidence.get("searches") or evidence.get("read_urls") or evidence.get("result_urls"))
    if has_work and (not isinstance(history, list) or not history):
        issues.append("the prior tool-outcome history is missing; source counters alone cannot reconstruct inspected outputs")
    elif history is not None and (not isinstance(history, list) or any(not isinstance(item, dict) for item in history)):
        issues.append("the prior tool-outcome history is invalid")
    if any(isinstance(checkpoint.get(key), dict) and checkpoint[key].get("content")
           for key in ("source_ledger", "partial_report")) and not evidence:
        issues.append("saved artifacts exist but their successful source evidence is missing")
    for key, filename in (("source_ledger", "research_notes.md"), ("partial_report", "report.md")):
        saved = checkpoint.get(key)
        actual = _read_checkpoint_artifact(directory, filename)
        if not isinstance(saved, dict) or not isinstance(saved.get("content"), str):
            issues.append(f"the {filename} checkpoint snapshot is missing or invalid")
        elif actual.get("error") or saved.get("error") or not accept_artifact_drift and saved["content"] != actual.get("content"):
            issues.append(f"{filename} differs from its checkpoint snapshot or cannot be read")
    if session.get("final_response_status") == "delivered":
        issues.append("final delivery is already recorded; replay could duplicate the report")
    if session.get("artifact_status") == "ready":
        valid, issue = validate_research_artifacts(directory, evidence)
        if not valid:
            issues.append(f"the ready report fails evidence validation: {issue}")
    if issues:
        raise ValueError("; ".join(issues))
    return checkpoint


def find_session_for_topic(profile_home: str | Path, chat_id: str | int,
                           thread_id: str | int | None) -> dict[str, Any] | None:
    """Find the research owner for an exact dedicated topic, across user scopes.

    Group session keys may be shared, so looking up only the incoming user's
    directory would let a different user bypass the research owner's boundary.
    Read metadata only; never reconcile or mutate saved sessions here.
    """
    if thread_id in (None, "", 0, "0"):
        return None
    base = Path(profile_home).expanduser().resolve(strict=False) / "deep_research_sessions"
    if not base.exists():
        return None
    matches = []
    for owner in base.iterdir():
        if not _USER_ID_RE.fullmatch(owner.name):
            continue
        if owner.is_symlink() or not owner.is_dir():
            raise ValueError("Cannot verify saved research topic ownership: invalid owner directory")
        for directory in owner.iterdir():
            if not _SESSION_ID_RE.fullmatch(directory.name):
                continue
            path = directory / "session.json"
            if directory.is_symlink() or path.is_symlink() or not directory.is_dir():
                raise ValueError("Cannot verify saved research topic ownership: invalid session path")
            try:
                record = load_session(profile_home, owner.name, directory.name)
            except Exception as exc:
                raise ValueError("Cannot verify saved research topic ownership: unreadable session metadata") from exc
            if str(record.get("chat_id")) == str(chat_id) and str(record.get("thread_id")) == str(thread_id):
                matches.append(record)
    if len(matches) > 1:
        raise ValueError("Multiple research sessions claim the same Telegram topic; owner review is required")
    return matches[0] if matches else None


def list_sessions(
    profile_home: str | Path, user_id: str | int, *, limit: int | None = 10,
    chat_id: str | int | None = None, statuses: set[str] | None = None,
    thread_id: str | int | None = None,
) -> list[dict[str, Any]]:
    """Select this user's matching sessions before applying the newest-first display limit."""
    base = _base_dir(profile_home, user_id)
    if not base.exists():
        return []
    rows: list[dict[str, Any]] = []
    for directory in base.iterdir():
        if not _SESSION_ID_RE.fullmatch(directory.name) or not directory.is_dir():
            continue
        try:
            row = load_session(profile_home, user_id, directory.name)
            if chat_id is not None and str(row.get("chat_id")) != str(chat_id):
                continue
            if thread_id is not None and str(row.get("thread_id")) != str(thread_id):
                continue
            if statuses is not None and row.get("status") not in statuses:
                continue
            rows.append(row)
        except Exception:
            continue
    rows.sort(key=lambda row: str(row.get("updated_at", "")), reverse=True)
    return rows if limit is None else rows[: max(1, min(int(limit), 50))]
