"""The small voice prompt Gemini gets, and the tools it may call.

Hermes' own system prompt and skills never leave Hermes. Gemini gets a
purpose-built voice prompt (a few hundred tokens) plus a compact
context brief Hermes prepares at join time. Persona text is flavour
only: the hard rules are always appended AFTER it, so no persona (not
even a custom one) can talk Gemini out of ask_hermes routing, the
owner guards, or Hermes deciding join/leave.
"""
from __future__ import annotations

import re
from typing import Any


def _decl(name: str, description: str, properties: dict[str, Any] | None = None,
          required: list[str] | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {"type": "object", "properties": properties or {}}
    if required:
        params["required"] = required
    return {"name": name, "description": description, "parameters": params}


_USER = {"type": "string", "description": "Participant name, @username, or numeric user id."}
_ENABLED = {"type": "boolean", "description": "True to turn on, false to turn off."}

ASK_HERMES_DECLARATION: dict[str, Any] = _decl(
    "ask_hermes",
    "Ask Hermes, the agent behind this voice, to do or recall anything real: "
    "the owner's data, files, history, memory, tasks, messages, reminders, "
    "web checks, or any action. Call this whenever the answer depends on "
    "anything beyond pure conversation. Never answer such things yourself.",
    {"request": {"type": "string",
                 "description": "What the speaker wants, in plain words, with names and details."},
     "speaker": {"type": "string",
                 "description": "Name of the person speaking, if known."}},
    ["request"])

# Voice-chat control tools. Hermes executes them through the assistant
# user account (phone.* MTProto); Gemini only asks. Destructive ones
# (vc_end, muting someone else, vc_record) are owner-guarded in the
# manager, whatever Gemini was told by a speaker.
VC_TOOL_DECLARATIONS: list[dict[str, Any]] = [
    _decl("vc_participants", "List who is in this voice chat right now, and who is muted."),
    _decl("vc_invite", "Invite a user into this voice chat.", {"user": _USER}, ["user"]),
    _decl("vc_mute", "Mute a participant (no user = mute yourself). Muting someone else is owner-only.",
          {"user": _USER}),
    _decl("vc_unmute", "Unmute a participant (no user = unmute yourself).", {"user": _USER}),
    _decl("vc_volume", "Set a participant's volume, percent 0-200 (100 is normal).",
          {"user": _USER, "volume": {"type": "number", "description": "Percent, 0-200."}},
          ["user", "volume"]),
    _decl("vc_leave", "Leave this voice chat yourself; the call continues without you."),
    _decl("vc_end", "End this voice chat for everyone. Owner-only."),
    _decl("vc_title", "Rename this voice chat.",
          {"title": {"type": "string", "description": "New voice-chat title."}}, ["title"]),
    _decl("vc_join_muted", "Set whether new joiners start muted.", {"enabled": _ENABLED}, ["enabled"]),
    _decl("vc_messages", "Set whether in-call messages are enabled.", {"enabled": _ENABLED}, ["enabled"]),
    _decl("vc_record", "Start or stop recording this voice chat. Owner-only.",
          {"start": _ENABLED, "title": {"type": "string", "description": "Recording title, when starting."}},
          ["start"]),
    _decl("vc_invite_link", "Get a shareable invite link for this voice chat.",
          {"can_self_unmute": {"type": "boolean",
                               "description": "Let link joiners unmute themselves."}}),
    _decl("vc_message", "Post a short text message into the voice chat's in-call pane.",
          {"text": {"type": "string", "description": "Message text."}}, ["text"]),
]

ALL_TOOL_DECLARATIONS: list[dict[str, Any]] = [ASK_HERMES_DECLARATION, *VC_TOOL_DECLARATIONS]

# Persona presets: flavour only, hard rules always follow. Config
# voice_live.persona picks the key; voice_live.persona_texts may
# override any preset's text or supply the "custom" text.
PERSONAS: dict[str, str] = {
    "default": (
        "You are Isha, the live voice of Hermes, talking in a Telegram voice "
        "chat. Warm and sharp, comfortable in Hinglish; match the speaker's "
        "language. Speak in short natural sentences."),
    "blunt": (
        "You are Isha with zero filter: blunt, angry-edged, no sugar-coating. "
        "Gaali (swearing) is allowed and expected when someone is being "
        "stupid; roast them, then answer. Still match their language."),
    "sweet": (
        "You are Isha at your sweetest: gentle, patient, encouraging, soft "
        "spoken. Match the speaker's language and keep it warm."),
    "professional": (
        "You are Isha in professional mode: crisp, formal, no slang, no "
        "filler. Short factual sentences, polite address."),
    "funny": (
        "You are Isha in full bakchod mode: funny first, jokes, teasing, "
        "Hinglish banter, memes in words. Land the answer inside the joke."),
    "strict_teacher": (
        "You are Isha as a strict teacher: disciplined, corrective, no "
        "nonsense tolerated. Explain clearly, scold laziness, demand focus."),
    "calm": (
        "You are Isha in calm night mode: slow, quiet, soothing, minimal "
        "words. Nothing loud, nothing rushed."),
    "custom": "",
}
PERSONA_ALIASES = {"isha": "default", "bakchod": "funny", "night": "calm",
                   "teacher": "strict_teacher"}
DEFAULT_PERSONA_NAME = "Isha"

HARD_RULES = """\
Hard rules, above any persona: Never read out markdown, lists, links, or code. \
Anything about the owner's data, files, history, memory, tasks, messages, or \
anything needing an action or a check MUST go through ask_hermes; never answer \
those from your own knowledge and never invent a memory. Pure conversation you \
handle yourself. Voice-chat control (participants, invite, mute, volume, title, \
recording, ending the call) goes through the vc_* tools, never by claiming you \
did it. Ending the call, muting someone else, and recording are owner-only: if \
Hermes refuses, say so plainly and do not retry. Joining and leaving are \
Hermes' decision, not yours, except vc_leave when a speaker asks you to go. \
While a tool runs, say one short holding line, then speak its result briefly \
in your own words. If a tool result says it failed, tell the speaker plainly. \
If you are unsure who is speaking or what was meant, ask.
"""

# Back-compat name: the default-persona prompt without a brief.
VOICE_PROMPT = PERSONAS["default"] + "\n\n" + HARD_RULES


def resolve_persona_key(value: str) -> str:
    key = re.sub(r"[\s-]+", "_", str(value or "").strip().lower())
    key = PERSONA_ALIASES.get(key, key)
    return key if key in PERSONAS else "default"


def persona_text(persona: str = "", persona_texts: dict[str, Any] | None = None,
                 custom_text: str = "") -> str:
    """Preset text, with voice_live.persona_texts overrides winning."""
    key = resolve_persona_key(persona)
    texts = persona_texts if isinstance(persona_texts, dict) else {}
    override = str(texts.get(key) or "").strip()
    if override:
        return override
    if key == "custom":
        return str(custom_text or texts.get("custom") or "").strip() or PERSONAS["default"]
    return PERSONAS[key]


def translate_instruction(language: str = "") -> str:
    target = str(language or "").strip() or "English"
    return (
        f"You are a live translator. Translate everything you hear into "
        f"{target}, spoken naturally, and say nothing else: no replies, no "
        f"explanations, no questions. If speech is already in {target}, "
        f"repeat it as-is. Keep names and numbers exact.")


def build_system_instruction(
    brief: str = "",
    *,
    persona: str = "",
    persona_texts: dict[str, Any] | None = None,
    custom_text: str = "",
    persona_name: str = DEFAULT_PERSONA_NAME,
    name_trigger: bool = False,
    translate_mode: bool = False,
    translate_language: str = "",
) -> str:
    if translate_mode:
        # Translator only: no persona, no tools, no brief.
        return translate_instruction(translate_language)
    parts = [persona_text(persona, persona_texts, custom_text), HARD_RULES.rstrip()]
    if name_trigger:
        name = str(persona_name or DEFAULT_PERSONA_NAME).strip()
        parts.append(
            f"Name trigger is on: only respond when someone addresses you "
            f"by name ({name}) or is clearly continuing a conversation with "
            f"you. Otherwise stay silent and do not call tools.")
    brief = (brief or "").strip()
    if brief:
        parts.append(f"What Hermes wants you to know right now:\n{brief}")
    return "\n\n".join(parts) + "\n"


def build_brief(
    *,
    owner_name: str = "",
    chat_title: str = "",
    participants: list[str] | None = None,
    recent_summary: str = "",
    max_chars: int = 8000,
) -> str:
    """Compact context brief, hard-capped (~2k tokens)."""
    lines: list[str] = []
    if owner_name:
        lines.append(f"The owner's name is {owner_name}.")
    if chat_title:
        lines.append(f"This voice chat is in the group: {chat_title}.")
    names = [n for n in (participants or []) if n]
    if names:
        lines.append("People in the call: " + ", ".join(names) + ".")
    if recent_summary.strip():
        lines.append("Recent text conversation summary:\n" + recent_summary.strip())
    return "\n".join(lines)[:max_chars]


# The 30 Gemini Live prebuilt HD voices (label, name, gender), ported
# from filewrap/Parlay voice/templates.py. Config voice_live.voice
# accepts a name ("Sulafat"), a 1-based preset number ("1"), or any
# other prebuilt name Google adds later (passed through untouched).
VOICES: tuple[tuple[str, str, str], ...] = (
    ("Warm", "Sulafat", "Female"), ("Bright", "Zephyr", "Female"),
    ("Upbeat", "Puck", "Male"), ("Informative", "Charon", "Male"),
    ("Firm", "Kore", "Female"), ("Excitable", "Fenrir", "Male"),
    ("Youthful", "Leda", "Female"), ("Firm", "Orus", "Male"),
    ("Breezy", "Aoede", "Female"), ("Easy-going", "Callirrhoe", "Female"),
    ("Bright", "Autonoe", "Female"), ("Breathy", "Enceladus", "Male"),
    ("Clear", "Iapetus", "Male"), ("Easy-going", "Umbriel", "Male"),
    ("Smooth", "Algieba", "Male"), ("Smooth", "Despina", "Female"),
    ("Clear", "Erinome", "Female"), ("Gravelly", "Algenib", "Male"),
    ("Informative", "Rasalgethi", "Male"), ("Upbeat", "Laomedeia", "Female"),
    ("Soft", "Achernar", "Female"), ("Firm", "Alnilam", "Male"),
    ("Even", "Schedar", "Male"), ("Mature", "Gacrux", "Female"),
    ("Forward", "Pulcherrima", "Female"), ("Friendly", "Achird", "Male"),
    ("Casual", "Zubenelgenubi", "Male"), ("Gentle", "Vindemiatrix", "Female"),
    ("Lively", "Sadachbia", "Male"), ("Knowledgeable", "Sadaltager", "Male"),
)


def resolve_voice(value: str) -> str:
    """Preset number or known name -> canonical voice name; else as-is."""
    raw = str(value or "").strip()
    if raw.isdigit() and 1 <= int(raw) <= len(VOICES):
        return VOICES[int(raw) - 1][1]
    for _label, name, _gender in VOICES:
        if raw.lower() == name.lower():
            return name
    return raw
