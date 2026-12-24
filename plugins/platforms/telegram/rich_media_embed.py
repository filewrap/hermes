"""Embed MEDIA photos as image blocks inside a Telegram rich message.

A MEDIA photo tag in a rich reply used to leave the message and travel as a
separate photo message. The rich message itself can carry the photo as its own
block (``<img src="tg://photo?id=N">`` bound to an uploaded file through the
``files=`` list of ``InputRichMessageHTML``), so the preview sits inside the
same bubble as the text, where the tag was. No caption is involved: the photo
is a block, not a captioned attachment, and the 1024-character caption limit
never enters into it.
"""

from __future__ import annotations

import re
from pathlib import Path

from gateway.platforms.base import (
    MEDIA_TAG_CLEANUP_RE,
    _button_media_matches,
    _mask_media_scan_text,
    validate_media_delivery_path,
)

from .rich_media import MAX_RICH_MEDIA, MEDIA_REF_RE

RICH_MEDIA_BINDINGS_KEY = "telegram_rich_media"
EMBEDDABLE_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
_IMG_TAG_RE = re.compile(
    r"<img\s+src=\"tg://photo\?id=([A-Za-z0-9_-]+)\"[^>]*>", re.IGNORECASE)
_PARAGRAPH_RE = re.compile(
    r"<p\b[^>]*>(?P<body>.*?)</p>", re.IGNORECASE | re.DOTALL)


def rich_image_refs(text: str) -> list[str]:
    """Photo ids referenced by ``tg://photo?id=N`` in ``text``."""
    return [media_id for kind, media_id in MEDIA_REF_RE.findall(str(text))
            if kind == "photo"]


def strip_rich_image_tags(text: str) -> str:
    """Drop embedded-photo ``<img>`` tags, keeping the surrounding text."""
    return re.sub(r"\n{3,}", "\n\n", _IMG_TAG_RE.sub("", str(text))).strip()


def should_embed_rich_media(response: str, *, is_ephemeral_response: bool,
                            is_edit_correction: bool) -> bool:
    """Whether a turn-final reply may embed its MEDIA photos as rich blocks.

    Only a rich-HTML final on the normal send lane embeds: ``[[as_document]]``
    keeps every attachment a document, an ephemeral notice and an edit
    correction (whose edit path carries no media bindings) stay on the separate
    delivery, and a plain-text reply has no rich message to embed into.
    """
    from .mtproto_rich import _auto_detects_rich_html

    if is_ephemeral_response or is_edit_correction or "[[as_document]]" in response:
        return False
    return _auto_detects_rich_html(response)


def _image_block(text: str, start: int, end: int, media_id: str) -> tuple[int, int, str]:
    """``(span_start, span_end, replacement)`` for one MEDIA tag.

    When the tag is the whole content of a ``<p>`` element the entire paragraph
    is replaced by the image block, so the photo is its own block and never
    sits inline inside a paragraph. Otherwise only the tag itself is replaced,
    on its own lines.
    """
    img = f"<img src=\"tg://photo?id={media_id}\">"
    for paragraph in _PARAGRAPH_RE.finditer(text):
        if paragraph.start() <= start and end <= paragraph.end():
            if paragraph.group("body").strip() == text[start:end].strip():
                return paragraph.start(), paragraph.end(), img
            break
    return start, end, f"\n{img}\n"


def rewrite_media_tags_to_rich_images(
        response: str, *, session_key: str = "") -> tuple[str, list[dict]]:
    """Replace deliverable MEDIA photo tags with ``<img>`` blocks in place.

    Returns ``(rewritten, bindings)``; ``bindings`` are ``bind_rich_media``
    dicts (``{"id": ..., "media": {"type": "photo", "media": <path>}}``) for the
    tags rewritten. A tag is rewritten only when its file validates for delivery
    and has a static photo extension; anything else stays untouched for the
    normal extraction path. The first occurrence of a path wins; later
    duplicates of the same photo are deleted, never embedded twice. At most
    ``MAX_RICH_MEDIA`` photos embed; the rest travel separately.
    """
    text = str(response or "")
    if "MEDIA:" not in text.upper():
        return text, []
    masked = _mask_media_scan_text(text)
    button_spans = [span for _, span in _button_media_matches(masked)]
    matches = list(MEDIA_TAG_CLEANUP_RE.finditer(masked))
    if not matches:
        return text, []
    replacements: list[tuple[int, int, str]] = []
    bindings: list[dict] = []
    embedded: dict[str, str] = {}
    next_id = 1
    for match in matches:
        start, end = match.span()
        if any(begin <= start < finish for begin, finish in button_spans):
            continue  # a button-carried tag stays on the button delivery path
        path = match.group("path")
        if not path:
            continue
        # validate normalizes the raw tag (quotes, whitespace, ~, Docker
        # container paths) and resolves it; dedupe on the resolved path.
        safe = validate_media_delivery_path(path, session_key=session_key)
        if not safe or Path(safe).suffix.lower() not in EMBEDDABLE_IMAGE_EXTS:
            continue  # missing / denied / not a static photo: normal path keeps it
        if safe in embedded:
            replacements.append((start, end, ""))
            continue
        if len(bindings) >= MAX_RICH_MEDIA:
            continue  # over the rich limit: the rest travel separately
        media_id = str(next_id)
        next_id += 1
        embedded[safe] = media_id
        bindings.append({"id": media_id,
                         "media": {"type": "photo", "media": safe}})
        replacements.append(_image_block(text, start, end, media_id))
    if not replacements:
        return text, []
    out: list[str] = []
    cursor = 0
    for start, end, replacement in sorted(replacements):
        out.append(text[cursor:start])
        out.append(replacement)
        cursor = end
    out.append(text[cursor:])
    return "".join(out), bindings
