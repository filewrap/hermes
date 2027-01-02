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


# --- The ONE main backup ---------------------------------------------------
# Exactly ONE backup: the main backup, created once from the default
# instructions before the first /jb replace, byte-for-byte identical to
# them. A thousand later /jb runs never overwrite, delete, or add to it,
# and no per-run backups are saved. Under <home>/jb-backups/ as
# jb-main-backup-<sha256[:16]>.md; main-backup.json records marker, full
# hash, and the Telegram message reference of the DM it was first sent in.
# Identification exact: filename hash == content hash == recorded hash.
# Content verbatim (no marker lines) so /jb on the backup restores exactly.
JB_BACKUP_MARKER = "hermes-jb-backup-v1"
JB_TARGET_NAME = "AGENTS.md"
_MAIN_STATE = "main-backup.json"


def jb_backup_dir(home: str | Path) -> Path:
    return Path(home) / "jb-backups"


def _sha256(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _append_manifest(home: str | Path, record: dict) -> None:
    import json
    directory = jb_backup_dir(home)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "manifest.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def main_backup_state(home: str | Path) -> dict | None:
    import json
    try:
        state = json.loads((jb_backup_dir(home) / _MAIN_STATE).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) and state.get("file") else None


def _write_main_state(home: str | Path, state: dict) -> None:
    import json
    directory = jb_backup_dir(home)
    directory.mkdir(parents=True, exist_ok=True)
    tmp = directory / f".{_MAIN_STATE}.jb-tmp"
    tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    os.replace(tmp, directory / _MAIN_STATE)


def ensure_main_backup(home: str | Path, source: str | Path) -> tuple[Path, bool]:
    """(main backup path, created_now). First call copies *source* verbatim;
    later calls verify hash identity and return it untouched (*source* not
    read). Missing/tampered recorded backup raises, never silently recreated
    from whatever instructions are current."""
    state = main_backup_state(home)
    if state is not None:
        backup = jb_backup_dir(home) / state["file"]
        if not verify_backup(home, backup):
            raise OSError(f"main backup {backup} missing or hash mismatch")
        return backup, False
    data = Path(source).read_bytes()
    digest = _sha256(data)
    directory = jb_backup_dir(home)
    directory.mkdir(parents=True, exist_ok=True)
    backup = directory / f"jb-main-backup-{digest[:16]}.md"
    if not backup.exists():
        tmp = directory / f".{backup.name}.jb-tmp"
        tmp.write_bytes(data)
        os.replace(tmp, backup)
    _write_main_state(home, {
        "marker": JB_BACKUP_MARKER, "kind": "main-backup", "sha256": digest,
        "file": backup.name, "original_name": Path(source).name,
        "message_chat_id": None, "message_id": None})
    _append_manifest(home, {
        "marker": JB_BACKUP_MARKER, "kind": "main-backup", "sha256": digest,
        "file": backup.name, "original_name": Path(source).name})
    return backup, True


def record_backup_message(home: str | Path, chat_id: str, message_id: str) -> None:
    state = main_backup_state(home)
    if state is None:
        return
    state["message_chat_id"] = str(chat_id)
    state["message_id"] = str(message_id)
    _write_main_state(home, state)


def backup_message_link(state: dict | None) -> str | None:
    """t.me/c link for supergroup/channel ids; private DM has none -> None,
    caller gives the message number plainly."""
    if not state:
        return None
    chat_id = str(state.get("message_chat_id") or "")
    message_id = str(state.get("message_id") or "")
    if chat_id.startswith("-100") and message_id.isdigit():
        return f"https://t.me/c/{chat_id[4:]}/{message_id}"
    return None


def verify_backup(home: str | Path, backup: str | Path) -> bool:
    backup = Path(backup)
    state = main_backup_state(home)
    if state is None or state.get("marker") != JB_BACKUP_MARKER:
        return False
    try:
        digest = _sha256(backup.read_bytes())
    except OSError:
        return False
    return (backup.name == state.get("file") == f"jb-main-backup-{digest[:16]}.md"
            and state.get("sha256") == digest)


def save_target(home: str | Path, filename: str, text: str) -> Path:
    """Keep the replied /jb target file persistently under its own name.

    Stored at jb-backups/targets/<sha256[:16]>/<basename> so the same file
    can be sent back later with its name and caption, across restarts.
    """
    name = os.path.basename(str(filename or "").strip()) or "instructions.txt"
    digest = _sha256(text.encode("utf-8"))
    directory = jb_backup_dir(home) / "targets" / digest[:16]
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    if not target.exists():
        tmp = directory / f".{name}.jb-tmp"
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)
        _append_manifest(home, {
            "marker": JB_BACKUP_MARKER, "kind": "target", "sha256": digest,
            "file": str(target.relative_to(jb_backup_dir(home))),
            "original_name": name,
        })
    return target


def stale_instruction_files(cwd: str | Path) -> list[Path]:
    """Non-empty candidate files in *cwd* other than the AGENTS.md target.

    These would outrank or shadow the new AGENTS.md in the prompt builder;
    the handler removes them after the one main backup exists.
    """
    base = Path(cwd)
    stale = []
    for name in JB_INSTRUCTION_NAMES:
        if name == JB_TARGET_NAME:
            continue
        candidate = base / name
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                stale.append(candidate)
        except OSError:
            continue
    return stale
