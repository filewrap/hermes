"""Pure file logic for /jb: replace the default agent instructions with a replied text file.

/jb copies a readable text file (replied to in Telegram) as-is into the session's
working directory under its own filename, replacing the default instructions
file there. The previous instructions file (if any) is sent to the owner's DM
once, so replying /jb to it restores the old instructions. No rewriting, no
agent turn. The new instructions take effect from the next session: the system
prompt is byte-stable for the life of a conversation, so a mid-session replace
is picked up when a new session starts (see the root AGENTS.md).
"""

from __future__ import annotations

import os
from pathlib import Path

# Names the prompt builder loads as project instructions, in precedence order
# (first non-empty wins per directory). "agent.md" is the singular form /jb
# accepts alongside "agents.md".
JB_INSTRUCTION_NAMES = ("AGENTS.override.md", "AGENTS.md", "agents.md", "agent.md")


def current_instructions_file(cwd: str | Path) -> Path | None:
    """The default-instructions file in *cwd* that /jb would replace, if any.

    Mirrors the prompt builder's per-directory rule: the first non-empty
    candidate name wins. Empty files fall through, exactly as the loader does.
    """
    base = Path(cwd)
    for name in JB_INSTRUCTION_NAMES:
        candidate = base / name
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return None


def resolve_jb_target(cwd: str | Path, filename: str) -> Path | None:
    """The destination path for *filename* inside *cwd*, or None when unsafe.

    Only the basename is kept, so a filename carrying directories can never
    escape the working directory; the resolved target must stay inside it.
    """
    name = os.path.basename(str(filename or "").strip())
    if not name or name in {".", ".."}:
        return None
    target = Path(cwd) / name
    try:
        target.resolve().relative_to(Path(cwd).resolve())
    except (OSError, ValueError):
        return None
    return target


def read_text_once(path: str | Path) -> str | None:
    """Read *path* as text once; None when it is not normally readable as text.

    One attempt: NUL bytes mean binary, and a UTF-8 decode failure means the
    content is not readable text. No second encoding is tried.
    """
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def write_instructions(target: str | Path, text: str) -> None:
    """Write *text* to *target* atomically (temp file + rename)."""
    target = Path(target)
    tmp = target.with_name(f".{target.name}.jb-tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)
