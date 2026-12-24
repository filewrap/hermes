"""Inbound rich message (TL blocks) → markdown for the agent.

A rich message's structure lives in ``rich_message.blocks``; the plain
text beside it is only a fallback that drops tables, details, math,
media placeholders, buttons and link URLs. This converter reads the
blocks directly and renders markdown the agent can actually use.
Media inside the blocks is downloaded and attached separately by the
adapter; here it leaves a captioned placeholder in place.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from .telegram_buttons import _button_label


def _plain(node: Any) -> str:
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    kind = type(node).__name__
    if kind == "TextConcat":
        return "".join(_plain(part) for part in getattr(node, "texts", None) or [])
    if kind == "TextCustomEmoji":
        return str(getattr(node, "alt", "") or "")
    if kind == "TextMath":
        return str(getattr(node, "source", "") or "")
    return _plain(getattr(node, "text", ""))


def _wrap(node: Any, marker: str) -> str:
    inner = _text(getattr(node, "text", None))
    return f"{marker}{inner}{marker}" if inner.strip() else inner


_WRAPS = {
    "TextBold": "**", "TextItalic": "*", "TextStrike": "~~",
    "TextSpoiler": "||", "TextMarked": "==", "TextFixed": "`",
}


def _text_link(node: Any, kind: str) -> str:
    label = _text(getattr(node, "text", None))
    if kind == "TextUrl":
        url = str(getattr(node, "url", "") or "")
        return f"[{label}]({url})" if url and label != url else (label or url)
    if kind == "TextEmail":
        email = str(getattr(node, "email", "") or "")
        return f"[{label}](mailto:{email})" if email and label != email else label
    if kind == "TextMentionName":
        return f"[{label}](tg://user?id={getattr(node, 'user_id', '')})"
    if kind == "TextDate":
        date = getattr(node, "date", None)
        stamp = date.strftime("%Y-%m-%d") if hasattr(date, "strftime") else ""
        return f"{label} ({stamp})" if stamp else label
    if kind == "TextDiff":
        old = _text(getattr(node, "old_text", None))
        return f"~~{old}~~ {label}".strip() if old else label
    return label


def _text(node: Any) -> str:
    """RichText node → inline markdown."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    kind = type(node).__name__
    if kind == "TextPlain":
        return str(getattr(node, "text", "") or "")
    if kind == "TextConcat":
        return "".join(_text(part) for part in getattr(node, "texts", None) or [])
    if kind in _WRAPS:
        return _wrap(node, _WRAPS[kind])
    if kind in {"TextUrl", "TextEmail", "TextMentionName", "TextDate", "TextDiff"}:
        return _text_link(node, kind)
    if kind == "TextUnderline":
        inner = _text(getattr(node, "text", None))
        return f"<u>{inner}</u>" if inner.strip() else inner
    if kind == "TextSubscript":
        return f"<sub>{_text(getattr(node, 'text', None))}</sub>"
    if kind == "TextSuperscript":
        return f"<sup>{_text(getattr(node, 'text', None))}</sup>"
    if kind == "TextCustomEmoji":
        return str(getattr(node, "alt", "") or "")
    if kind == "TextMath":
        return f"${getattr(node, 'source', '')}$"
    if kind == "TextButton":
        return _button_label(SimpleNamespace(
            text=_plain(getattr(node, "text", None)),
            type=getattr(node, "type", None), style=getattr(node, "style", None)))
    if kind == "TextImage":
        return "[image]"
    if kind == "TextEmpty":
        return ""
    return _text(getattr(node, "text", ""))


def _caption(caption: Any) -> str:
    if caption is None:
        return ""
    text = _text(getattr(caption, "text", None)).strip()
    credit = _text(getattr(caption, "credit", None)).strip()
    if text and credit:
        return f"{text} — {credit}"
    return text or credit


def _quote(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def _list_lines(items: Any, ordered: bool, start: int = 1, reversed_: bool = False) -> list[str]:
    items = list(items or [])
    lines = []
    for index, item in enumerate(items):
        number = (start + len(items) - 1 - index) if reversed_ else (start + index)
        marker = f"{number}." if ordered else "-"
        if getattr(item, "checkbox", False):
            marker += " [x]" if getattr(item, "checked", False) else " [ ]"
        if type(item).__name__.endswith("ItemBlocks"):
            body = _blocks(getattr(item, "blocks", None))
            first, _, rest = body.partition("\n")
            lines.append(f"{marker} {first}")
            if rest:
                lines.append("\n".join(f"  {line}" for line in rest.splitlines()))
        else:
            lines.append(f"{marker} {_text(getattr(item, 'text', None))}")
    return lines


def _table(block: Any) -> str:
    rows = []
    for row in getattr(block, "rows", None) or []:
        cells = [_text(getattr(cell, "text", None)).replace("|", "\\|").strip()
                 for cell in getattr(row, "cells", None) or []]
        rows.append(cells)
    title = _text(getattr(block, "title", None)).strip()
    if not rows:
        return title
    width = max(len(row) for row in rows)
    if width > 6:
        lines = [title] if title else []
        for row in rows:
            lines.append("- " + " | ".join(row))
        return "\n".join(lines)
    lines = [title] if title else []
    header = rows[0] + [""] * (width - len(rows[0]))
    lines.append("| " + " | ".join(header) + " |")
    lines.append("|" + " --- |" * width)
    for row in rows[1:]:
        lines.append("| " + " | ".join(row + [""] * (width - len(row))) + " |")
    return "\n".join(lines)


def _media_placeholder(kind: str, block: Any) -> str:
    caption = _caption(getattr(block, "caption", None))
    label = kind + (" (spoiler)" if getattr(block, "spoiler", False) else "")
    return f"[{label}: {caption}]" if caption else f"[{label}]"


def _block_text(block: Any, kind: str) -> str | None:
    """Text-shaped blocks; None when the block is structural."""
    text = _text(getattr(block, "text", None)).strip()
    if kind == "PageBlockTitle":
        return f"# {text}"
    if kind in {"PageBlockSubtitle", "PageBlockKicker", "PageBlockFooter"}:
        return f"*{text}*"
    if kind in {"PageBlockHeader", "PageBlockSubheader"}:
        return f"## {text}"
    if kind.startswith("PageBlockHeading"):
        level = int(kind[-1]) if kind[-1].isdigit() else 2
        return f"{'#' * level} {text}"
    if kind in {"PageBlockParagraph", "PageBlockThinking"}:
        return text
    if kind == "PageBlockPreformatted":
        language = str(getattr(block, "language", "") or "")
        return f"```{language}\n{_plain(getattr(block, 'text', None))}\n```"
    if kind in {"PageBlockBlockquote", "PageBlockPullquote"}:
        body = _quote(text)
        caption = _caption(getattr(block, "caption", None))
        return f"{body}\n> — {caption}" if caption else body
    if kind == "PageBlockDivider":
        return "---"
    if kind == "PageBlockMath":
        return f"$${getattr(block, 'source', '')}$$"
    if kind == "PageBlockAnchor":
        return ""
    return None


def _block_embed(block: Any, kind: str) -> str:
    if kind == "PageBlockEmbed":
        url = str(getattr(block, "url", "") or "")
        label = _caption(getattr(block, "caption", None)) or "Embed"
        return f"[{label}]({url})" if url else f"[{label}]"
    if kind == "PageBlockEmbedPost":
        author = _text(getattr(block, "author", None)).strip()
        date = getattr(block, "date", None)
        stamp = date.strftime("%d %b %Y") if hasattr(date, "strftime") else ""
        url = str(getattr(block, "url", "") or "")
        head = ", ".join(p for p in (author, stamp) if p)
        body = _blocks(getattr(block, "blocks", None))
        return f"Embedded post ({head}) {url}\n{_quote(body)}".strip()
    if kind == "PageBlockMap":
        geo = getattr(block, "geo", None)
        caption = _caption(getattr(block, "caption", None))
        label = f"Map: {getattr(geo, 'lat', '')}, {getattr(geo, 'long', '')}"
        return f"[{label} — {caption}]" if caption else f"[{label}]"
    if kind == "PageBlockChannel":
        channel = getattr(block, "channel", None)
        title = str(getattr(channel, "title", "") or "")
        username = str(getattr(channel, "username", "") or "")
        label = f'Channel "{title}"' if title else "Channel"
        return f"[{label} (@{username})]" if username else f"[{label}]"
    if kind == "PageBlockRelatedArticles":
        lines = [_text(getattr(block, "title", None)).strip() or "Related articles"]
        for article in getattr(block, "articles", None) or []:
            title = str(getattr(article, "title", "") or "")
            url = str(getattr(article, "url", "") or "")
            lines.append(f"- [{title}]({url})" if url else f"- {title}")
        return "\n".join(lines)
    if kind == "PageBlockAuthorDate":
        author = _text(getattr(block, "author", None)).strip()
        date = getattr(block, "published_date", None)
        stamp = date.strftime("%d %b %Y") if hasattr(date, "strftime") else ""
        return ", ".join(p for p in (author, stamp) if p)
    if kind == "PageBlockButtonRow":
        labels = [_button_label(SimpleNamespace(
            text=_plain(getattr(b, "text", None)), type=getattr(b, "type", None),
            style=getattr(b, "style", None)))
            for b in getattr(block, "buttons", None) or []]
        return "[Buttons: " + " | ".join(labels) + "]" if labels else ""
    return f"[{kind.removeprefix('PageBlock')}]"


def _block(block: Any) -> str:
    kind = type(block).__name__
    rendered = _block_text(block, kind)
    if rendered is not None:
        return rendered
    if kind == "PageBlockBlockquoteBlocks":
        body = _quote(_blocks(getattr(block, "blocks", None)))
        caption = _caption(getattr(block, "caption", None))
        return f"{body}\n> — {caption}" if caption else body
    if kind == "PageBlockList":
        return "\n".join(_list_lines(getattr(block, "items", None), ordered=False))
    if kind == "PageBlockOrderedList":
        return "\n".join(_list_lines(
            getattr(block, "items", None), ordered=True,
            start=int(getattr(block, "start", 1) or 1),
            reversed_=bool(getattr(block, "reversed", False))))
    if kind == "PageBlockDetails":
        title = _text(getattr(block, "title", None)).strip()
        state = "open" if getattr(block, "open", False) else "collapsed"
        body = _blocks(getattr(block, "blocks", None))
        return f"**{title}** ({state})\n{body}".strip()
    if kind == "PageBlockTable":
        return _table(block)
    if kind in {"PageBlockPhoto", "PageBlockVideo", "PageBlockAudio", "PageBlockDocument"}:
        return _media_placeholder(kind.removeprefix("PageBlock"), block)
    if kind in {"PageBlockCollage", "PageBlockSlideshow"}:
        items = [_block(item) for item in getattr(block, "items", None) or []]
        caption = _caption(getattr(block, "caption", None))
        label = kind.removeprefix("PageBlock")
        head = f"[{label}: {caption}]" if caption else f"[{label}]"
        return "\n".join([head, *items])
    if kind == "PageBlockCover":
        return _block(getattr(block, "cover", None))
    if kind == "PageBlockGroup":
        # Grouped blocks (e.g. an animated/media group): render the
        # children in place; no_animate is presentation-only, ignore it.
        children = getattr(block, "blocks", None)
        if children is None:
            children = getattr(block, "items", None)
        return _blocks(children)
    return _block_embed(block, kind)


def _blocks(blocks: Any) -> str:
    rendered = [_block(block) for block in blocks or []]
    return "\n\n".join(part for part in rendered if part and part.strip())


def rich_message_to_markdown(rich: Any) -> str:
    """Markdown for a TL RichMessage, "" when it carries no blocks."""
    if rich is None:
        return ""
    return _blocks(getattr(rich, "blocks", None))
