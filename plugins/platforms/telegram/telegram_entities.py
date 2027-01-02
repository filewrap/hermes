"""Inbound message text the adapter facade reads: ``text_link`` expansion and ``rich_message`` blocks.

A rich-text hyperlink arrives as visible anchor text plus a ``text_link`` entity carrying the
URL; the model only ever sees the anchor unless the URL is inlined (#31071). Long multi-paragraph
messages can instead arrive with an empty ``text`` and their content in ``rich_message.blocks``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any


# Real clients nest a handful of levels; content deeper than this is dropped so a hostile payload
# (valid JSON thousands of levels deep) cannot hit the recursion limit and drop the whole update.
_MAX_RICH_DEPTH = 64
_CODE_TYPES = frozenset({"code", "pre"})
# A rich link label is a text_link, not a bot_command or mention. Only the
# entity-synthesis view masks it; the agent-visible text keeps its anchor.
_ADDRESSING_MASK_TYPES = _CODE_TYPES | frozenset({"url", "link", "text_link"})
# Stands in for skipped code: leading content like the code in plain text, never whitespace, a separator or a handle.
_CODE_PLACEHOLDER = "\ufffc"


def _rich_inline(value: Any, depth: int = 0, skip_code: bool = False, urls: bool = True) -> str:
    """Plain text of a rich ``text`` value: a string, a list of runs, or a span dict (bold, link…)
    whose content sits in ``text`` or ``children``, falling back to a link's ``url``, a math
    ``expression`` or a custom emoji's ``alternative_text``. ``skip_code`` masks ``code``/``pre`` and linked-label spans with a placeholder;
    ``urls`` inlines a hidden link's URL after its anchor."""
    if depth > _MAX_RICH_DEPTH:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_rich_inline(part, depth + 1, skip_code, urls) for part in value)
    if isinstance(value, Mapping):
        if skip_code and value.get("type") in _ADDRESSING_MASK_TYPES:
            return _CODE_PLACEHOLDER
        for key in ("text", "children"):
            if value.get(key) is not None:
                text = _rich_inline(value[key], depth + 1, skip_code, urls)
                # A hidden link keeps its URL, as ``expand_link_entities`` inlines a ``text_link``; the
                # addressing views leave it out so ``?u=@bot`` in a URL cannot wake the bot.
                url = value.get("url") if urls else None
                return f"{text} ({url})" if isinstance(url, str) and url and url != text else text
        return str(value.get("url") or value.get("expression") or value.get("alternative_text") or "")
    return ""


def _rich_lines(blocks: Any, prefix: str = "", depth: int = 0, skip_code: bool = False, urls: bool = True) -> list[str]:
    """One line per paragraph-like block (``details`` summary and math included) and per table row; a
    list item's ``label`` (bullet/number) prefixes its first line."""
    lines: list[str] = []
    if depth > _MAX_RICH_DEPTH:
        return lines
    for block in blocks if isinstance(blocks, list) else []:
        if not isinstance(block, Mapping):
            continue
        if skip_code and block.get("type") in _ADDRESSING_MASK_TYPES:
            lines.append(prefix + _CODE_PLACEHOLDER)
            prefix = ""
            continue
        for key in ("text", "summary", "expression", "caption"):  # paragraph-like, details summary, math, media caption
            if key in block:
                lines.append(prefix + _rich_inline(block[key], skip_code=skip_code, urls=urls))
                prefix = ""
        cells, items = block.get("cells"), block.get("items")
        for row in cells if isinstance(cells, list) else []:  # table: one line per row
            if isinstance(row, list):
                lines.append(" | ".join(_rich_inline(c.get("text"), skip_code=skip_code, urls=urls)
                                        for c in row if isinstance(c, Mapping)))
        for item in items if isinstance(items, list) else []:
            if isinstance(item, Mapping):
                label = str(item.get("label") or "-")
                lines += _rich_lines(item.get("blocks") or [item], f"{label} ", depth + 1, skip_code, urls)
        if block.get("blocks"):
            lines += _rich_lines(block["blocks"], prefix, depth + 1, skip_code, urls)
    return lines


def rich_message_text(message: Any, skip_code: bool = False, urls: bool | None = None) -> str:
    """Flattened text of a ``rich_message`` payload ("" when there is none), for inbound messages and
    the replied-to message alike; ``skip_code`` masks ``code``/``pre`` and linked-label spans with a placeholder, ``urls`` (default: not
    ``skip_code``) inlines hidden link URLs. The upstream library keeps the Bot API field in ``api_kwargs``, a
    ``mappingproxy`` (not a ``dict``), when it has no attribute for it."""
    rich = getattr(message, "rich_message", None)
    if rich is None and isinstance(kwargs := getattr(message, "api_kwargs", None), Mapping):
        rich = kwargs.get("rich_message")
    if not isinstance(rich, Mapping):
        return ""
    return "\n".join(_rich_lines(rich.get("blocks"), skip_code=skip_code,
                                 urls=not skip_code if urls is None else urls)).strip()


# What Telegram itself marks as a mention / bot command in plain text; a rich-only message carries no entities.
_RICH_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_`/])@[A-Za-z0-9_]{2,31}\b")
_RICH_COMMAND_RE = re.compile(r"(?<!\S)/[A-Za-z0-9_]{1,64}(?:@[A-Za-z0-9_]{2,32})?(?![A-Za-z0-9_@/\\])")


def _rich_addressing_entities(text: str) -> list[SimpleNamespace]:
    found = [SimpleNamespace(type=etype, offset=_utf16_length(text[:m.start()]), length=_utf16_length(m.group()))
             for etype, pattern in (("bot_command", _RICH_COMMAND_RE), ("mention", _RICH_MENTION_RE))
             for m in pattern.finditer(text)]
    return sorted(found, key=lambda entity: entity.offset)


def addressing_sources(message: Any) -> list[tuple[str, list]]:
    """``(text, entities)`` every mention / command / addressee check reads: the text and the caption, or for a
    text-less ``rich_message`` its blocks with code and linked labels as placeholders and hidden URLs left out, carrying the
    ``mention``/``bot_command`` entities Telegram would have sent for that text as plain text (#151730)."""
    text, caption = getattr(message, "text", None) or "", getattr(message, "caption", None) or ""
    sources = [(text, getattr(message, "entities", None) or []), (caption, getattr(message, "caption_entities", None) or [])]
    if not text and not caption:
        rich = rich_message_text(message, skip_code=True)
        sources.append((rich, _rich_addressing_entities(rich)))
    return sources


def addressing_text(message: Any) -> str:
    """The text wake-word patterns and the group ``?``/``/`` reply rules read: text, caption, else the rich
    blocks with code kept and hidden link URLs left out (a link to ``chompy.example.com`` is not a wake word)."""
    return (getattr(message, "text", None) or getattr(message, "caption", None)
            or rich_message_text(message, urls=False))


def rich_message_filter(filters: Any) -> Any:
    """An upstream-library message filter matching a text-less, attachment-less message that carries ``rich_message``
    content: text or a media block (a top-level photo with rich content stays with the media handler)."""
    from plugins.platforms.telegram.telegram_rich_media import rich_media_items

    class _RichMessage(filters.MessageFilter):
        def filter(self, message: Any) -> bool:
            return (not getattr(message, "text", None) and not getattr(message, "effective_attachment", None)
                    and bool(rich_message_text(message) or rich_media_items(message)))
    return _RichMessage(name="rich_message")


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _code_point_index(text: str, utf16_offset: int) -> int | None:
    """Python index for a UTF-16 code-unit offset; None when it splits a surrogate pair."""
    try:
        return len(text.encode("utf-16-le")[: utf16_offset * 2].decode("utf-16-le"))
    except UnicodeDecodeError:
        return None


_ENTITY_ALIASES = {
    "text_url": "text_link", "strikethrough": "strike",
    "text_mention": "mention_name", "date_time": "formatted_date",
}


def _entity_type(entity: Any) -> str:
    """Entity kind across transports, one canonical name: Bot API entities
    carry ``type`` (``"text_link"``); Telethon TL entities carry no type at
    all and are named by class (``MessageEntityTextUrl``)."""
    declared = str(getattr(entity, "type", "") or "").split(".")[-1].lower()
    if not declared:
        name = type(entity).__name__
        if name.startswith("MessageEntity"):
            declared = re.sub(r"(?<!^)(?=[A-Z])", "_", name[len("MessageEntity"):]).lower()
    return _ENTITY_ALIASES.get(declared, declared)


def raw_message_text(message: Any) -> str:
    """Plain inbound text, no rendering: command, trigger and control-UI
    matching read this; the agent reads ``inbound_message_text``."""
    if message is None:
        return ""
    raw = getattr(message, "message", None)
    if isinstance(raw, str):
        return raw or rich_message_text(message)
    return (getattr(message, "text", None) or getattr(message, "caption", None)
            or rich_message_text(message))


def inbound_message_text(message: Any) -> str:
    """Agent-visible text of one inbound message, formatting preserved as
    markdown and hidden hyperlink URLs carried by their anchors.

    The MTProto shape keeps the plain text (a media caption included) in
    ``message`` with TL entities beside it; its ``text`` property is the
    formatted rendering, whose offsets no longer match the entities, so it
    is never read here. Bot-API-shaped messages go through
    ``expand_link_entities`` (text/caption, rich blocks when text-less).
    """
    if message is None:
        return ""
    rich = getattr(message, "rich_message", None)
    if rich is not None and getattr(rich, "blocks", None):
        from .telegram_rich_markdown import rich_message_to_markdown
        rendered = rich_message_to_markdown(rich)
        if rendered:
            return rendered
    raw = getattr(message, "message", None)
    if isinstance(raw, str):
        if not raw:
            return expand_link_entities(SimpleNamespace(
                text="", entities=[], rich_message=getattr(message, "rich_message", None)))
        return expand_link_entities(SimpleNamespace(
            text=raw, entities=getattr(message, "entities", None) or []))
    return expand_link_entities(message)


# Inline formatting rendered as markdown markers (open, close). Blockquote
# and pre are line-shaped and handled in the renderer; a link's close carries
# its destination, so it is built per entity.
_MARKERS = {
    "bold": ("**", "**"), "italic": ("*", "*"), "strike": ("~~", "~~"),
    "spoiler": ("||", "||"), "underline": ("<u>", "</u>"), "code": ("`", "`"),
    "diff_delete": ("~~", "~~"),
}
# Formatting whose range shrinks past edge whitespace: ``**bold **`` is not
# bold in markdown, and Telegram ranges routinely include the trailing space.
_SHRINK_TYPES = frozenset({"bold", "italic", "strike", "spoiler", "underline"})
_ESCAPE_RE = re.compile(r"([\\*`~\|\[\]])")


def _entity_markers(entity_type: str, entity: Any) -> tuple[str, str] | None:
    """Markdown (open, close) for one entity; None when it renders as plain
    text (mention, hashtag, custom emoji alt, …)."""
    if entity_type in _MARKERS:
        return _MARKERS[entity_type]
    if entity_type == "text_link":
        raw_url = getattr(entity, "url", None)
        url = raw_url.strip() if isinstance(raw_url, str) else ""
        if not url:
            return None
        dest = f"<{url}>" if any(c in url for c in " ()<>") else url
        return "[", f"]({dest})"
    if entity_type == "mention_name":
        user_id = getattr(entity, "user_id", None)
        if user_id is None:
            user_id = getattr(getattr(entity, "user", None), "id", None)
        return ("[", f"](tg://user?id={user_id})") if user_id else None
    if entity_type == "pre":
        language = str(getattr(entity, "language", "") or "").strip()
        return f"```{language}\n", "\n```"
    if entity_type == "blockquote":
        return "> ", ""
    if entity_type == "formatted_date":
        date = getattr(entity, "date", None)
        stamp = date.strftime("%Y-%m-%d") if hasattr(date, "strftime") else ""
        return ("", f" ({stamp})") if stamp else None
    return None


def _render_entities(text: str, entities: list) -> str:
    """Text with its formatting entities rendered as markdown.

    No renderable entity means the raw text, byte for byte — command and
    trigger matching read the same string the agent does. Entity offsets
    are UTF-16 code units, mapped to code-point indices before slicing;
    malformed entities are skipped. Overlapping ranges close and reopen
    at segment boundaries so the markdown stays well-formed.
    """
    spans = _collect_spans(text, entities)
    if not spans:
        return text
    return _render_spans(text, spans)


def _collect_spans(text: str, entities: list) -> list[tuple[int, int, str, str]]:
    utf16_length = _utf16_length(text)
    spans: list[tuple[int, int, str, str]] = []  # start, end, open, close
    for entity in entities:
        entity_type = _entity_type(entity)
        markers = _entity_markers(entity_type, entity)
        if markers is None:
            continue
        try:
            offset = int(getattr(entity, "offset", -1))
            length = int(getattr(entity, "length", 0))
        except (TypeError, ValueError):
            continue
        if offset < 0 or length <= 0 or offset + length > utf16_length:
            continue
        start, end = _code_point_index(text, offset), _code_point_index(text, offset + length)
        if start is None or end is None or end <= start:
            continue
        if entity_type == "text_link":
            url = str(getattr(entity, "url", "") or "").strip()
            if text[start:end].strip() == url:
                continue  # anchor already reads as its own URL
            if start > 0 and text[start - 1] == "[" and text[end:].startswith(f"]({url})"):
                continue  # already rendered
        if entity_type in _SHRINK_TYPES:
            while start < end and text[start].isspace():
                start += 1
            while end > start and text[end - 1].isspace():
                end -= 1
            if end <= start:
                continue
        spans.append((start, end, markers[0], markers[1]))
    return spans


def _render_spans(text: str, spans: list[tuple[int, int, str, str]]) -> str:
    spans.sort(key=lambda span: (span[0], -span[1]))
    points = sorted({0, len(text)} | {span[0] for span in spans} | {span[1] for span in spans})
    out: list[str] = []
    active: list[tuple[int, int, str, str]] = []
    for seg_start, seg_end in zip(points, points[1:]):
        wanted = [span for span in spans if span[0] <= seg_start and seg_end <= span[1]]
        for span in reversed(active):
            if span not in wanted:
                out.append(span[3])
        for span in wanted:
            if span not in active:
                out.append(span[2])
        active = wanted
        segment = text[seg_start:seg_end]
        if any(span[2] == "> " for span in active):
            segment = segment.replace("\n", "\n> ")
        if not any(span[2].startswith(("`", "```")) for span in active):
            segment = _ESCAPE_RE.sub(r"\\\1", segment)
        out.append(segment)
    for span in reversed(active):
        out.append(span[3])
    return "".join(out)


def render_text_with_entities(text: str, entities: list) -> str:
    """Markdown rendering of a TextWithEntities value (poll, checklist)."""
    return _render_entities(text, entities) if text else ""


def inbound_text_pair(messages: list) -> tuple[str, str]:
    """(raw, agent-visible) text for one inbound batch (album captions join)."""
    raw = "\n".join(c for c in (raw_message_text(m).strip() for m in messages) if c)
    model = "\n".join(c for c in (inbound_message_text(m).strip() for m in messages) if c)
    return raw, model


def append_note_pair(text: str, model_text: str, note: str) -> tuple[str, str]:
    """Append the same note line to the raw and agent-visible copies. The note can name a
    file, and its uploader picks that name, so an ``@`` reference in it stays literal."""
    from agent.context_references import inert_references
    note = inert_references(note)
    return f"{text}\n{note}".strip(), f"{model_text}\n{note}".strip()


def expand_link_entities(message: Any) -> str:
    """Message text (or caption) with formatting preserved as markdown and
    every hidden ``text_link`` URL carried by its anchor: ``[anchor](url)``."""
    text = getattr(message, "text", None)
    if text:
        entities = getattr(message, "entities", None) or []
    else:
        text = getattr(message, "caption", None) or ""
        entities = getattr(message, "caption_entities", None) or []
    if not text:
        return rich_message_text(message)
    if not entities:
        return text
    return _render_entities(text, entities)


# The cron delivery header (``cron.wrap_response``); gateway/inbound_reply_context.py frames a
# reply whose quote starts with it as a past report.
_CRON_DELIVERY_PREFIX = "Cronjob Response: "


def _quote_rich_text(quote: Any) -> str | None:
    """Text of a quote chosen from a rich message (Bot API 10.4 ``TextQuote.rich_texts``, whose ``text``
    is empty), one line per selected segment; None when the quote has no such field. The upstream library keeps the field
    in ``api_kwargs`` until it models it."""
    rich_texts = getattr(quote, "rich_texts", None)
    if rich_texts is None and isinstance(kwargs := getattr(quote, "api_kwargs", None), Mapping):
        rich_texts = kwargs.get("rich_texts")
    if rich_texts is None:
        return None
    segments = rich_texts if isinstance(rich_texts, list) else [rich_texts]
    return "\n".join(text for text in map(_rich_inline, segments) if text.strip())


def expand_quote_link_entities(quote: Any, replied: Any) -> str | None:
    """A native partial quote, links inlined, led by the delivery's header line when the
    replied-to message is a wrapped cron delivery: a selected line ("Deploy prod now") must keep
    reading as part of a past report, not as the user's own request (#26714). None when the quote
    selects nothing readable, so the caller may use the whole message."""
    text = _expand_quote_links(quote, replied) or _quote_rich_text(quote)
    raw = getattr(replied, "message", None)
    source = raw if isinstance(raw, str) and raw else (
        getattr(replied, "text", None) or getattr(replied, "caption", None)
        or rich_message_text(replied))
    if (text and isinstance(source, str) and source.startswith(_CRON_DELIVERY_PREFIX)
            and not text.startswith(_CRON_DELIVERY_PREFIX)):
        return f"{source.splitlines()[0]}\n…\n{text}"
    return text


def _expand_quote_links(quote: Any, replied: Any) -> str:
    """A native partial quote's text with the replied-to message's hidden links inlined.

    Telegram keeps only formatting entities in a quote, never ``text_link``, so the links are
    taken from the replied-to message. ``position`` is approximate, so they are only mapped when
    the replied-to text at that position is exactly the quote; otherwise the quote is unchanged.
    """
    text = getattr(quote, "text", None)
    if not text or not isinstance(text, str):
        return text or ""
    raw = getattr(replied, "message", None)
    if isinstance(raw, str) and raw:
        # MTProto shape: plain text in ``message`` (``text`` is formatted).
        source, entities = raw, getattr(replied, "entities", None) or []
    elif getattr(replied, "text", None):
        source = getattr(replied, "text", None)
        entities = getattr(replied, "entities", None) or []
    else:
        source = getattr(replied, "caption", None) or ""
        entities = getattr(replied, "caption_entities", None) or []
    if not isinstance(source, str):
        return text
    try:
        position = int(getattr(quote, "position", -1))
    except (TypeError, ValueError):
        return text
    start = _code_point_index(source, position) if 0 <= position <= _utf16_length(source) else None
    if not entities or start is None or source[start : start + len(text)] != text:
        return text
    quote_end = position + _utf16_length(text)
    shifted = []
    for entity in entities:
        try:
            offset, length = int(getattr(entity, "offset", -1)), int(getattr(entity, "length", 0))
        except (TypeError, ValueError):
            continue
        if position <= offset and offset + length <= quote_end:
            shifted.append(SimpleNamespace(
                type=_entity_type(entity), offset=offset - position, length=length,
                url=getattr(entity, "url", None)))
    return expand_link_entities(SimpleNamespace(text=text, entities=shifted))
