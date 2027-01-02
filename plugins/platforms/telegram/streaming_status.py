"""Streaming status (Beta): the instant working line inside the streaming draft.

Owner design: like a header status while the agent works, shown only inside
the streaming message. Different angles by size — a very small thing shows
emoji only; a bigger task shows one short line of at least two words
(``Checking files``). Beta setting ``platforms.telegram.streaming_status``,
off by default; nothing shows unless it is on.

This module is the dedicated status mechanism: it decides the line for every
tool/task from the tool name and its (display-redacted) arguments. Intent is
only named where it is clear from the call itself — a terminal ``rm`` is
``Removing files``, a test run is ``Finding bugs`` — anything unclear stays
the honest generic ``Working on it`` rather than inventing a purpose.
"""
import re
import shlex
from typing import Any

# Very small, instant things: emoji only, no words.
_EMOJI_ONLY: dict[str, str] = {
    "todo_list": "📋",
    "memory": "🧠",
    "tool_search": "🔎",
    "tool_describe": "🔎",
    "tool_call": "⚡",
    "skills_list": "📚",
    "clarify": "❓",
}

# Bigger tasks: emoji + one line of at least two words.
_TOOL_LINES: dict[str, str] = {
    "read_file": "📖 Reading files",
    "search_files": "🔍 Checking files",
    "write_file": "✍️ Writing files",
    "patch": "✏️ Editing files",
    "skill_view": "📚 Reading skills",
    "web_search": "🌐 Searching web",
    "web_extract": "🌐 Reading pages",
    "browser_navigate": "🌐 Browsing web",
    "browser_click": "🖱️ Clicking page",
    "browser_type": "⌨️ Typing text",
    "execute_code": "💻 Running code",
    "image_generate": "🎨 Generating image",
    "video_generate": "🎬 Generating video",
    "text_to_speech": "🔊 Generating speech",
    "vision_analyze": "👁️ Checking image",
    "session_search": "🗂️ Searching sessions",
    "delegate_task": "🤝 Delegating work",
    "cronjob_manage": "⏰ Scheduling task",
    "send_message": "💬 Sending message",
    "assistant_read_chat": "💬 Reading chat",
    "assistant_press_button": "🖱️ Pressing button",
    "assistant_start_chat": "💬 Starting chat",
}

_GENERIC_LINE = "⚡ Working on it"

# Terminal heads whose intent is clear from the command itself.
_TERMINAL_LINES: dict[str, str] = {
    "rm": "🗑️ Removing files",
    "rmdir": "🗑️ Removing files",
    "unlink": "🗑️ Removing files",
    "trash": "🗑️ Removing files",
    "ls": "🔍 Checking files",
    "find": "🔍 Checking files",
    "tree": "🔍 Checking files",
    "cat": "📖 Reading files",
    "head": "📖 Reading files",
    "tail": "📖 Reading files",
    "less": "📖 Reading files",
    "grep": "🔍 Searching files",
    "rg": "🔍 Searching files",
    "ag": "🔍 Searching files",
    "pytest": "🐛 Finding bugs",
    "mv": "📦 Moving files",
    "cp": "📦 Copying files",
    "mkdir": "📁 Creating folders",
    "touch": "📄 Creating files",
    "curl": "🌐 Fetching web",
    "wget": "🌐 Fetching web",
}

_GIT_LINES: dict[str, str] = {
    "status": "🔍 Checking changes",
    "diff": "🔍 Checking changes",
    "log": "🔍 Checking history",
    "add": "📦 Staging changes",
    "commit": "📦 Committing changes",
    "push": "🚀 Pushing changes",
    "pull": "⬇️ Pulling changes",
    "fetch": "⬇️ Fetching changes",
}

_TEST_WORDS = re.compile(r"\b(pytest|unittest|jest|vitest|go test|cargo test|npm test|run_tests)\b")
_SHELL_SPLIT = re.compile(r"&&|\|\||;|\|")


def streaming_status_enabled(adapter: Any) -> bool:
    """Beta streaming status. Off unless the profile opts in."""
    runtime = getattr(adapter, "_streaming_status_runtime", None)
    if runtime is not None:
        return bool(runtime)
    extra = getattr(getattr(adapter, "config", None), "extra", {}) or {}
    if "streaming_status" in extra:
        return adapter._truthy_setting(extra.get("streaming_status"), default=False)
    return False


def persist_streaming_status_setting(adapter: Any, source: Any, enabled: bool) -> None:
    """Persist the profile-wide streaming-status toggle in config.yaml."""
    from .guestbot import _persist_guestbot_flag

    _persist_guestbot_flag(adapter, source, key="streaming_status",
                           runtime_attr="_streaming_status_runtime", enabled=enabled)


def _terminal_line(command: str) -> str:
    text = (command or "").strip()
    if not text:
        return "⚡ Running commands"
    if _TEST_WORDS.search(text):
        return "🐛 Finding bugs"
    # First real command head, skipping env assignments and wrappers.
    for segment in _SHELL_SPLIT.split(text):
        try:
            parts = shlex.split(segment)
        except ValueError:
            parts = segment.split()
        while parts and ("=" in parts[0] and not parts[0].startswith(("/", "."))):
            parts.pop(0)
        if parts and parts[0] in ("sudo", "env", "command", "time"):
            parts.pop(0)
        if not parts:
            continue
        head = parts[0].rsplit("/", 1)[-1]
        if head == "git" and len(parts) > 1:
            return _GIT_LINES.get(parts[1], "🔍 Checking changes")
        if head in _TERMINAL_LINES:
            return _TERMINAL_LINES[head]
        # Shell intent unclear: honest generic, never guessed.
        return "⚡ Running commands"
    return "⚡ Running commands"


def streaming_status_line(tool_name: str, args: dict | None = None) -> str:
    """The status shown for one tool call: emoji only, or one short line."""
    name = str(tool_name or "").strip()
    args = args if isinstance(args, dict) else {}
    if name in _EMOJI_ONLY:
        return _EMOJI_ONLY[name]
    if name == "terminal":
        return _terminal_line(str(args.get("command") or ""))
    if name == "skill_manage":
        action = str(args.get("action") or "")
        if action == "delete":
            return "🗑️ Removing skill"
        if action == "create":
            return "📚 Creating skill"
        return "📚 Updating skills"
    return _TOOL_LINES.get(name, _GENERIC_LINE)
