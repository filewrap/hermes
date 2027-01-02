"""Offline log/text summarizer (V3 item 12): Drain-style template mining.

No LLM call, no network, no third-party dependency. The upstream Drain3
package is not in ``pyproject.toml``/``uv.lock`` and adding it would put a
new install-time dependency on every Hermes install for one offline
feature, so this is a small in-tree implementation of the Drain algorithm
(fixed-depth parse tree + similarity-threshold template merging, after
He et al., "Drain: An Online Log Parsing Approach with Fixed Depth Tree").

Pipeline, in order:

1. **Record joining** — a stamped log line starts a record; unstamped
   continuation lines (traceback frames, ``Traceback (most recent call
   last):``, chained-exception markers, indented detail) join the record
   above them instead of becoming templates of their own. The final
   exception line of a traceback is kept on the record, because that is
   the line that names the failure.
2. **Masking** — timestamps, session tags, UUIDs, hex ids, numbers,
   paths, URLs and IPs are replaced with ``<*>`` so the same failure
   with different ids clusters together.
3. **Mining** — records route through a fixed-depth tree keyed by
   (level, token count, first tokens); inside a leaf, a record joins
   the cluster whose template is most similar (at or above the
   threshold) and differing positions become ``<*>``, otherwise it
   starts a new cluster.
4. **Reporting** — groups sorted by count, one line each: count,
   template, first/last seen, one sample.

The engine is generic over text: :func:`summarize_text` /
:func:`summarize_lines` take any lines (chat history later), while
:func:`summarize_log_files` knows the Hermes log layout
(``<home>/logs/errors.log`` WARNING+, ``gateway.log`` INFO+; the digest
reads WARNING+ from both).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, Sequence

WILDCARD = "<*>"
DEFAULT_SIMILARITY = 0.5
_LEVEL_ORDER = {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3, "CRITICAL": 4}

# Hermes file format (hermes_logging._LOG_FORMAT):
#   "2026-12-25 09:14:03,123 WARNING [sess_abc] gateway.run: message"
# The verbose variant uses " - " separators; both parse here.
_STAMP_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:[+-]\d{2}:?\d{2}|Z)?)"
    r"\s+(?:-\s+)?"
    r"(?:(?P<logger1>\S+)\s+-\s+)?"
    r"(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)"
    r"(?:\s+\[[^\]]*\])?"
    r"(?:\s+(?P<logger2>\S+):)?"
    r"\s*(?:-\s+)?(?P<message>.*)$"
)
_TRACEBACK_START = "Traceback (most recent call last):"
_CHAIN_MARKERS = (
    "During handling of the above exception",
    "The above exception was the direct cause",
)
# A traceback's final line: "ValueError: bad input" / "asyncio.TimeoutError".
_EXCEPTION_RE = re.compile(r"^[A-Za-z_][\w.]*(?:Error|Exception|Warning|Timeout|Interrupt|Exit|Failure|Fault)\b.*$")

_MASKS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), WILDCARD),
    (re.compile(r"https?://\S+"), WILDCARD),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"), WILDCARD),
    # Absolute POSIX / Windows paths (keep a trailing :line out of the mask
    # only when it is part of the path token itself).
    (re.compile(r"(?:[A-Za-z]:)?(?:/[\w.@%+-]+){2,}(?::\d+)?"), WILDCARD),
    (re.compile(r"\b[0-9a-fA-F]{12,}\b"), WILDCARD),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b"), WILDCARD),
    (re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|secs?|seconds?|mins?|minutes?|hrs?|hours?|days?)\b"), WILDCARD),
    (re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])"), WILDCARD),
)


def mask_text(text: str) -> str:
    """Replace variable parts (ids, numbers, paths, URLs) with ``<*>``."""
    for pattern, replacement in _MASKS:
        text = pattern.sub(replacement, text)
    return text


@dataclass
class LogRecord:
    """One joined log record (header line plus its continuations)."""

    message: str
    level: str = ""
    logger: str = ""
    timestamp: Optional[datetime] = None
    exception: str = ""
    raw: str = ""

    @property
    def text(self) -> str:
        """Mining text: the message, plus the exception line when present."""
        if self.exception and self.exception not in self.message:
            return f"{self.message} [{self.exception}]" if self.message else self.exception
        return self.message


@dataclass
class LogGroup:
    """One mined template cluster."""

    template: str
    count: int = 0
    level: str = ""
    logger: str = ""
    first_seen: Optional[datetime] = None
    last_seen: Optional[datetime] = None
    sample: str = ""

    def line(self) -> str:
        """One-line rendering: count, level, template, span, sample."""
        parts = [f"{self.count}×"]
        if self.level:
            parts.append(self.level)
        parts.append(self.template or self.sample)
        span = _span_label(self.first_seen, self.last_seen)
        if span:
            parts.append(f"({span})")
        return " ".join(parts)


@dataclass
class LogSummary:
    """Result of one mining run."""

    total_lines: int = 0
    total_records: int = 0
    groups: list[LogGroup] = field(default_factory=list)

    @property
    def shown_records(self) -> int:
        return sum(g.count for g in self.groups)


def _span_label(first: Optional[datetime], last: Optional[datetime]) -> str:
    if first is None and last is None:
        return ""
    fmt = "%Y-%m-%d %H:%M"
    if first is not None and last is not None and first != last:
        return f"first {first.strftime(fmt)}, last {last.strftime(fmt)}"
    moment = first or last
    return moment.strftime(fmt) if moment else ""


def _parse_timestamp(raw: str) -> Optional[datetime]:
    text = raw.replace("T", " ").replace(",", ".")
    text = re.sub(r"(Z|[+-]\d{2}:?\d{2})$", "", text).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def join_records(lines: Iterable[str]) -> list[LogRecord]:
    """Join raw lines into records; tracebacks fold into their header.

    A stamped line starts a new record. Every unstamped line continues
    the record above it (traceback frames, chained exceptions, wrapped
    detail) — it never becomes a record of its own once a header exists.
    Leading unstamped lines (a file that starts mid-traceback) form one
    headerless record so nothing is silently dropped.
    """
    records: list[LogRecord] = []
    current: Optional[LogRecord] = None
    in_traceback = False
    for raw_line in lines:
        line = raw_line.rstrip("\n").rstrip("\r")
        if not line.strip():
            continue
        match = _STAMP_RE.match(line)
        if match:
            current = LogRecord(
                message=match.group("message").strip(),
                level=match.group("level"),
                logger=(match.group("logger2") or match.group("logger1") or "").strip(),
                timestamp=_parse_timestamp(match.group("ts")),
                raw=line.strip(),
            )
            records.append(current)
            in_traceback = False
            continue
        stripped = line.strip()
        if current is None:
            current = LogRecord(message=stripped, raw=stripped)
            records.append(current)
            in_traceback = stripped == _TRACEBACK_START
            continue
        if stripped == _TRACEBACK_START or stripped.startswith(_CHAIN_MARKERS):
            in_traceback = True
            continue
        if in_traceback:
            # Frames ("File ...", source excerpts) are noise for mining;
            # the final exception line names the failure, keep that one.
            if _EXCEPTION_RE.match(stripped) and not stripped.startswith("File "):
                current.exception = stripped
            continue
        # Plain continuation of a multi-line message.
        current.message = f"{current.message} {stripped}".strip()
    return records


class _Cluster:
    __slots__ = ("group", "tokens")

    def __init__(self, tokens: list[str], record: LogRecord):
        self.tokens = list(tokens)
        self.group = LogGroup(
            template=" ".join(tokens),
            level=record.level,
            logger=record.logger,
            sample=(record.text or record.raw)[:300],
        )
        self.add(record, tokens)

    def add(self, record: LogRecord, tokens: list[str]) -> None:
        group = self.group
        group.count += 1
        if record.timestamp is not None:
            if group.first_seen is None or record.timestamp < group.first_seen:
                group.first_seen = record.timestamp
            if group.last_seen is None or record.timestamp > group.last_seen:
                group.last_seen = record.timestamp
        if len(tokens) == len(self.tokens):
            merged = [
                current if current == token else WILDCARD
                for current, token in zip(self.tokens, tokens)
            ]
            if merged != self.tokens:
                self.tokens = merged
                group.template = " ".join(merged)

    def similarity(self, tokens: list[str]) -> float:
        if len(tokens) != len(self.tokens) or not tokens:
            return 0.0
        same = sum(
            1 for current, token in zip(self.tokens, tokens)
            if current == WILDCARD or current == token
        )
        return same / len(tokens)


def mine_records(
    records: Sequence[LogRecord],
    *,
    top_n: int = 15,
    similarity: float = DEFAULT_SIMILARITY,
) -> list[LogGroup]:
    """Drain-mine *records* into template groups, largest first."""
    # Fixed-depth tree: (level, token count, first token, second token).
    leaves: dict[tuple, list[_Cluster]] = {}
    for record in records:
        masked = mask_text(record.text)
        tokens = masked.split()
        if not tokens:
            continue
        key = (
            record.level,
            len(tokens),
            tokens[0] if tokens[0] != WILDCARD else WILDCARD,
            tokens[1] if len(tokens) > 1 and tokens[1] != WILDCARD else WILDCARD,
        )
        clusters = leaves.setdefault(key, [])
        best: Optional[_Cluster] = None
        best_score = 0.0
        for cluster in clusters:
            score = cluster.similarity(tokens)
            if score > best_score:
                best, best_score = cluster, score
        if best is not None and best_score >= similarity:
            best.add(record, tokens)
        else:
            clusters.append(_Cluster(tokens, record))
    groups = [cluster.group for clusters in leaves.values() for cluster in clusters]
    groups.sort(key=lambda g: (-g.count, g.template))
    return groups[:top_n] if top_n and top_n > 0 else groups


def summarize_lines(
    lines: Iterable[str],
    *,
    top_n: int = 15,
    min_level: Optional[str] = None,
    since: Optional[datetime] = None,
) -> LogSummary:
    """Mine arbitrary lines (logs today, chat history later). Offline."""
    materialized = list(lines)
    records = join_records(materialized)
    if min_level:
        floor = _LEVEL_ORDER.get(min_level.upper(), 0)
        records = [r for r in records if _LEVEL_ORDER.get(r.level, floor) >= floor]
    if since is not None:
        records = [r for r in records if r.timestamp is None or r.timestamp >= since]
    return LogSummary(
        total_lines=len(materialized),
        total_records=len(records),
        groups=mine_records(records, top_n=top_n),
    )


def summarize_text(text: str, **kwargs) -> LogSummary:
    """Mine a block of text; see :func:`summarize_lines`."""
    return summarize_lines(text.splitlines(), **kwargs)


def summarize_records(records: Iterable[str], *, top_n: int = 15) -> LogSummary:
    """Mine discrete text records — one item is one record.

    The chat-history shape: thousands of messages, each mined as its own
    record (internal newlines fold to spaces), no log-stamp parsing.
    """
    items = [" ".join(str(item).split()) for item in records]
    items = [item for item in items if item]
    parsed = [LogRecord(message=item, raw=item) for item in items]
    return LogSummary(total_lines=len(items), total_records=len(parsed),
                      groups=mine_records(parsed, top_n=top_n))


def summarize_log_files(
    home: Path | str,
    *,
    since: Optional[datetime] = None,
    top_n: int = 15,
    min_level: str = "WARNING",
    filenames: Sequence[str] = ("errors.log", "gateway.log"),
) -> LogSummary:
    """Mine the profile's current logs (``<home>/logs/...``), WARNING+.

    Rotated siblings (``errors.log.1``) are included when *since* reaches
    before the live file's first stamp would cover them; reading a missing
    file is an empty contribution, never an error.
    """
    log_dir = Path(home) / "logs"
    lines: list[str] = []
    for filename in filenames:
        for candidate in (log_dir / filename, log_dir / f"{filename}.1"):
            try:
                lines.extend(candidate.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                continue
    return summarize_lines(lines, top_n=top_n, min_level=min_level, since=since)


def render_summary(summary: LogSummary, *, title: str = "Log summary") -> str:
    """Plain-text rendering: header counts, then one line per group."""
    lines = [
        f"{title}: {summary.total_records} record(s) in "
        f"{summary.total_lines} line(s), {len(summary.groups)} group(s) shown."
    ]
    if not summary.groups:
        lines.append("No matching records.")
        return "\n".join(lines)
    for group in summary.groups:
        lines.append(f"- {group.line()}")
        if group.sample and group.sample != group.template:
            lines.append(f"  sample: {group.sample[:220]}")
    return "\n".join(lines)
