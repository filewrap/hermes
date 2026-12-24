"""Turn-scoped web-design skill selection for explicitly authored design requests.

This selects an installed skill. It is not admission, a tool grant, a global
mode switch, or a substitute for the existing one-run-per-thread start gate.
"""
from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)
# Conservative direct-object match. Ambiguous requests are left to ordinary chat.
_WEB = (r"(?:web[ -]?(?:site|app|page)|landing page|home[ -]?page|"
        r"(?:portfolio|marketing|business|company|storefront|static) site|"
        r"(?:site|web dashboard)(?![ -](?:map|crawler|scraper|checker|"
        r"generator|template engine|monitor|builder))|वेबसाइट|वेब ऐप|डैशबोर्ड|लैंडिंग पेज)")
_QUALIFIER = r"(?:(?:a|an|the|my|our|this|that|me|us|new|responsive|small|simple|public|private|personal|modern|editorial|accessible|portfolio|project|company|business|photography|interactive|web)\s+)*"
_ACTION = (r"^(?:(?:please|hey[,!]?|can you|could you|would you|i want you to|i need you to|"
           r"let['’]s)\s+)*(?:build|design|redesign|rebuild|create|make|develop)\s+")
_EN = re.compile(_ACTION + _QUALIFIER + _WEB + r"(?=\s|[.,?!:]|$)", re.IGNORECASE)
_NEED = re.compile(r"^(?:i|we)\s+(?:need|want)\s+" + _QUALIFIER + _WEB +
                   r"(?=\s|[.,?!:]|$)", re.IGNORECASE)
_HI = re.compile(r"^(?:(?:मुझे|मेरा|मेरे लिए|मेरी|हमारे लिए|एक|नई|नया|इस|यह|कृपया|"
                 r"mujhe|mere liye|meri|mera|hamare liye|ek|naya|nayi|is|ye|please)\s+)*"
                 + _WEB + r"\s+(?:(?:को|ko|का|ka|नया|naya|फिर से|dobara)\s+)*"
                 r"(?:(?:डिज़ाइन|डिजाइन|रीडिजाइन|रीडिज़ाइन|design|redesign|build)\s+)?"
                 r"(?:बनाओ|बना दो|बनाना है|बनानी है|करो|कर दो|चाहिए|banao|bana do|"
                 r"banana hai|banani hai|karo|kar do|chahiye)(?=\s|[।!?,.]|$)", re.IGNORECASE)
_NON_TASK = re.compile(r"\b(?:example prompt|example request|just an example|not asking|"
                       r"(?:don['’]t|do not)\s+(?:build|design|redesign|make|create|start|implement|proceed|do (?:it|this|that)|act on)|"
                       r"not yet|without (?:building|making)|"
                       r"scraper|crawler|snippet|hypothetically)\b|मत बनाओ|मत करो|नहीं बनाना|नहीं चाहिए|"
                       r"mat (?:banao|karo)", re.IGNORECASE)


def explicit_design_intent(text: str) -> bool:
    """Classify the user's leading request, not code, URLs, quotes, or pasted instructions."""
    if not isinstance(text, str):
        return False
    message = text.strip()
    if not message or message.startswith(("/", ">", "`", "#", "<", '"', "'", "“", "‘")):
        return False
    first = message.splitlines()[0].strip()
    return (not _NON_TASK.search(message) and
            bool(_EN.match(first) or _NEED.match(first) or _HI.match(first)))


def _field(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _authored_text(event, source) -> str | None:
    """Only plain native human Telegram DMs. A missing transport envelope is not proof."""
    if (getattr(getattr(source, "platform", None), "value", None) != "telegram"
            or getattr(source, "chat_type", None) not in ("dm", "private")
            or getattr(source, "is_bot", False) or not getattr(source, "user_id", None)
            or not getattr(source, "chat_id", None) or not getattr(event, "message_id", None)
            or getattr(event, "source", None) is not source
            or getattr(getattr(event, "message_type", None), "value", None) != "text"
            or getattr(event, "allow_gateway_control", False) is not True
            or any(getattr(event, key, False) for key in (
                "internal", "inherit_channel_pin", "_fifo_only", "_b2b_admitted", "_b2b_secure",
                "_hermes_startup_restore_replay", "_rewritten_from", "voice_consult", "auto_skill",
                "media_urls", "media_types", "prompt_response", "edit_revision"))
            or not callable(getattr(event, "turn_origin", None)) or event.turn_origin() is not None):
        return None
    # Live or authority-queued native input carries its authentic raw envelope.
    # Restart-recreated/quoted/forward-only records may have none: use normal chat.
    raw = getattr(event, "raw_message", None) or getattr(event, "_admission_raw", None)
    if raw is None:
        return None
    msg = _field(raw, "effective_message") or _field(raw, "message")
    if msg is None or isinstance(msg, str):
        msg = raw
    if any(_field(msg, k) for k in ("fwd_from", "forward_origin", "forward_date", "forward_from",
                                   "forward_info", "sender_chat", "via_bot", "via_bot_id")):
        return None
    text = _field(msg, "text") or _field(msg, "message")
    if not isinstance(text, str):
        return None
    sender = _field(msg, "from_user") or _field(msg, "from") or _field(msg, "sender")
    uid = _field(sender, "id") or _field(msg, "sender_id")
    if (sender is None or _field(sender, "is_bot", _field(sender, "bot", None)) is not False
            or str(uid) != str(source.user_id)):
        return None
    mid = _field(msg, "message_id") or _field(msg, "id")
    cid = _field(_field(msg, "chat"), "id") or _field(msg, "chat_id")
    if str(mid) != str(event.message_id) or str(cid) != str(source.chat_id):
        return None
    return text if text == getattr(event, "text", None) else None


def _installed_skill(platform: str, task_id: str) -> str | None:
    from agent.skill_commands import get_skill_commands, _load_skill_payload
    from agent.skill_utils import get_disabled_skill_names

    name = "web-design"
    catalog = get_skill_commands()
    entry = catalog.get("/web-design")
    if not entry or entry.get("name") != name or name in get_disabled_skill_names(platform=platform):
        return None
    from hermes_constants import get_skills_dir
    # Never auto-inject a project-local or plugin skill shadowing this name. Explicit
    # manual invocation uses the normal registry; this route trusts just the installed
    # profile/bundled Designer. Reject symlink hops outside the expected install root.
    path = entry.get("skill_md_path")
    if not path:
        return None
    resolved = Path(path).resolve()
    roots = (Path(get_skills_dir()).resolve(), Path(__file__).resolve().parents[2] / "skills")
    if not any(resolved == root / name / "SKILL.md" for root in roots):
        return None
    # Read the selected, installed skill file only. No shell preprocessing,
    # environment expansion or additional tool permissions for automatic routing.
    loaded = _load_skill_payload(entry.get("skill_identifier") or entry["skill_dir"],
                                 task_id=task_id, skill_md_path=entry.get("skill_md_path"))
    if not loaded or loaded[2] != name:
        return None
    content = loaded[0].get("content")
    return content.strip() if isinstance(content, str) and content.strip() else None


async def append_designer_note(notes: list[str], event: Any, source: Any, session_key: str) -> None:
    """Called by the normal admitted turn *after* its lease and accepted text.

    Add only ephemeral context; do not alter the transcript, open a run,
    execute any design tool, or act on model-generated/third-party content.
    The installed skill itself drives the existing admitted start/resume workflow.
    """
    try:
        if not session_key or not explicit_design_intent(_authored_text(event, source)):
            return
        content = await asyncio.to_thread(_installed_skill, "telegram", session_key)
        if not content:
            return
        notes.append("[Hermes selected the installed web-design skill for this requested website build. "
                "Use the normal Designer workflow for this turn with its existing tools, "
                "admission and approval checks. If this thread already has a Designer run, "
                "use its existing checkpoint; do not create another. During reference selection, record what "
                "the source demonstrated, the independent design decision and its verification evidence. "
                "The installed skill’s reference-decision.md is a worksheet, not a new stage.]\n\n" + content)
    except Exception:
        log.debug("Designer skill not selected; keeping normal turn", exc_info=True)
