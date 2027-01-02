"""Long Telegram replies keep inline entities intact across split chunks.

Fork-native: this fork's Telegram transport is Telethon (MTProto, rich messages), so there is no
upstream adapter surface to drive here. The splitting code itself is what is under test —
``plugins.platforms.telegram.telegram_chunking`` on both of its routes:

- formatted-first: ``to_markdown_v2`` renders the reply, then ``split_formatted_mdv2`` cuts it;
- raw overflow-edit: ``split_raw_carrying_emphasis`` cuts the raw markdown (the text the fork
  actually sends, Telethon parses it) and each chunk is rendered with ``to_markdown_v2``.

A split point chosen by newline/space can land inside ``**bold**``, ``*italic*``, ``~~strike~~``
or ``||spoiler||``. A chunk whose entities are unbalanced is what Telegram refuses to parse (the
user then gets stripped plain text), and an unpaired marker rendered on its own shows as a
literal escaped marker. Every chunk below must therefore be balanced — ``open_mdv2_entities``
finds nothing still open — with no escaped style marker, inside the length limit.
"""

import re

import pytest

from gateway.platforms.base import BasePlatformAdapter, utf16_len
from plugins.platforms.telegram.telegram_chunking import (
    open_mdv2_entities,
    separate_chunk_indicator_from_fence,
    split_formatted_mdv2,
    split_raw_carrying_emphasis,
)
from plugins.platforms.telegram.telegram_markdown import to_markdown_v2

LIMIT = 4096

UNITS = (
    "Mening med **viktig fetstil** mitt i texten som upprepas. ",
    "Some words with ~~struck through text~~ in the text again. ",
    "Some words with ||hidden spoiler words|| in the text again. ",
    "Words with *an italic stretch here* again and again. ",
)

_INDICATOR_RE = re.compile(r" \\?\(\d+/\d+\\?\)$")


def _formatted_len(chunk: str) -> int:
    """A raw chunk's length once rendered, as the overflow-edit path measures it."""
    return max(utf16_len(to_markdown_v2(chunk)), utf16_len(chunk))


def _split_formatted(content: str) -> list[str]:
    """Formatted-first route: render the whole reply, then split the MarkdownV2."""
    return split_formatted_mdv2(
        to_markdown_v2(content), LIMIT, BasePlatformAdapter.truncate_message, utf16_len)


def _split_raw(content: str) -> list[str]:
    """Raw overflow-edit route: the carried raw-markdown chunks, as sent."""
    _raw, carried = split_raw_carrying_emphasis(
        content, LIMIT, BasePlatformAdapter.truncate_message, utf16_len,
        formatted_len=_formatted_len)
    return carried


def _render_raw_chunks(carried: list[str]) -> list[str]:
    return [separate_chunk_indicator_from_fence(to_markdown_v2(chunk)) for chunk in carried]


def _styled_everywhere(chunks: list[str]) -> bool:
    """Every rendered chunk is balanced, shows no escaped (literal) style marker, and fits."""
    return all(
        open_mdv2_entities(_INDICATOR_RE.sub("", chunk)) == []
        and not re.search(r"\\[*~|]", chunk)
        and utf16_len(chunk) <= LIMIT
        for chunk in chunks
    )


def test_open_mdv2_entities_names_what_is_still_open():
    """The balance check above is not vacuous: it sees open entities and ignores code/escapes."""
    assert open_mdv2_entities("*bold _italic") == ["*", "_"]
    assert open_mdv2_entities("||spoiler ~strike~ done||") == []
    assert open_mdv2_entities("`*not bold*` \\*literal") == []


@pytest.mark.parametrize("unit", UNITS)
def test_formatted_split_never_breaks_an_inline_entity(unit):
    for pad in range(0, 60, 3):
        chunks = _split_formatted("x" * pad + unit * (4400 // len(unit) + 2))
        assert len(chunks) == 2 and _styled_everywhere(chunks), (pad, [c[-40:] for c in chunks])


@pytest.mark.parametrize("unit", UNITS)
def test_raw_overflow_split_never_breaks_an_inline_entity(unit):
    for pad in range(0, 60, 3):
        chunks = _render_raw_chunks(_split_raw("x" * pad + unit * (4400 // len(unit) + 2)))
        assert len(chunks) == 2 and _styled_everywhere(chunks), (pad, [c[-40:] for c in chunks])


def test_raw_overflow_split_leaves_literal_markers_and_a_final_backslash_alone():
    """An escaped ``\\*args`` is text, not an entity to carry; a reply ending in ``\\`` keeps it."""
    content = "Use \\*args here. " + "plain words in the reply " * 220 + "C:\\"
    carried = _split_raw(content)
    assert len(carried) == 2
    shown = "".join(_INDICATOR_RE.sub("", chunk) for chunk in carried)
    assert shown.count("*") == 1 and shown.endswith("C:\\"), shown[-30:]


@pytest.mark.parametrize("unit", UNITS)
def test_overflow_edit_keeps_emphasis_styled_after_a_table_that_repeats_its_header(unit):
    """The repeated header is not in the reply, so the split lost its place there and every entity cut
    later in the message showed its literal markers.

    Fork-native route: the raw overflow-edit split (``_split_raw``) plus the
    per-chunk render, which is what this fork sends — there is no upstream
    adapter surface to drive (see module docstring)."""
    table = "| key | value |\n|---|---|\n" + "".join(f"| row{i} | value {i} |\n" for i in range(300))
    for pad in range(0, 60, 3):
        content = table + "\n" + "x" * pad + unit * (9000 // len(unit))
        chunks = _render_raw_chunks(_split_raw(content))
        assert len(chunks) > 3 and _styled_everywhere(chunks), (pad, [text[-40:] for text in chunks])


def _scanned_chars(monkeypatch, content: str) -> tuple[int, list[str], list[str]]:
    """Characters the raw split's emphasis tokenizer reads to split *content* (work done, not time)."""
    from plugins.platforms.telegram import telegram_chunking

    scanned = [0]
    tokens = telegram_chunking._raw_emphasis_tokens

    def counting(text):
        scanned[0] += len(text)
        return tokens(text)

    monkeypatch.setattr(telegram_chunking, "_raw_emphasis_tokens", counting)
    raw, carried = telegram_chunking.split_raw_carrying_emphasis(
        content, LIMIT, BasePlatformAdapter.truncate_message, utf16_len)
    return scanned[0], raw, carried


def test_raw_split_of_a_long_reply_with_many_escapes_stays_linear(monkeypatch):
    """A long streamed reply full of escaped ``\\*`` must not rescan the rest of the message at every
    boundary: that ran seconds on the gateway's event loop. Counted in characters read, not seconds."""
    content = ("word \\\\\\*x " * 40 + "plain words " * 200 + "\n") * 160
    scanned, raw, carried = _scanned_chars(monkeypatch, content)
    assert len(raw) > 50 and carried == raw
    assert scanned <= 2 * len(content), (scanned, len(content))


def test_raw_split_of_one_huge_bold_paragraph_reads_it_a_bounded_number_of_times(monkeypatch):
    """One bold paragraph cut into dozens of chunks keeps the bold on each, and the carry finds the
    closing ``**`` once instead of re-reading the remaining reply at every cut."""
    content = "**" + "word \\* " * 20000 + "end**"
    scanned, raw, carried = _scanned_chars(monkeypatch, content)
    assert len(raw) > 30 and all(chunk.startswith("**") for chunk in carried)
    assert scanned <= 3 * len(content), (scanned, len(content))


def test_raw_overflow_split_never_adds_markers_the_reply_does_not_have():
    """``to_markdown_v2`` shows ``_..._`` as literal underscores, so closing and reopening ``_`` at a
    cut would add two underscores the reply never had; ``***x***`` keeps bold-italic on both halves."""
    for wrapper in ("_", "***"):
        content = wrapper + "word " * 1200 + "done" + wrapper
        chunks = _render_raw_chunks(_split_raw(content))
        assert len(chunks) == 2 and _styled_everywhere(chunks)
        bodies = [_INDICATOR_RE.sub("", chunk) for chunk in chunks]
        visible = " ".join(re.sub(r"\\(.)|[*_]", lambda m: m.group(1) or "", body) for body in bodies)
        assert visible == (content if wrapper == "_" else content.strip("*")), visible[:12] + visible[-12:]
        if wrapper == "_":
            # Exactly the reply's own two underscores survive, escaped as literal text.
            assert sum(body.count("\\_") for body in bodies) == 2
            assert not any(re.search(r"(?<!\\)_", body) for body in bodies)
        else:
            assert all(body.startswith("_*") and body.endswith("*_") for body in bodies)


def test_raw_overflow_split_chunks_stay_within_telegram_limit_once_escaped():
    """The overflow edit cuts raw text and renders each chunk after: a reply dense in ``.``/``-``/``!``
    grows past the limit once MarkdownV2-escaped, and Telegram refuses an over-long message."""
    chunks = _render_raw_chunks(_split_raw("**" + "a.b-c! " * 1500 + "**"))
    assert len(chunks) > 2
    assert max(utf16_len(chunk) for chunk in chunks) <= LIMIT
    assert all(open_mdv2_entities(_INDICATOR_RE.sub("", chunk)) == [] for chunk in chunks)


@pytest.mark.parametrize("content", ["." * 10000, "```text\n" + "." * 10000 + "\n```"], ids=["dots", "fenced"])
def test_raw_overflow_split_of_dense_punctuation_sends_a_handful_of_full_parts(content):
    """Every ``.`` doubles once escaped; the re-cut must shrink the raw budget by that ratio, not by
    the formatted overshoot, or 10,000 dots go out as thousands of tiny messages."""
    carried = _split_raw(content)
    assert len(carried) <= 6
    assert max(_formatted_len(chunk) for chunk in carried) <= LIMIT
    assert sum(chunk.count(".") for chunk in carried) == 10000
    if content.startswith("```"):
        for chunk in carried:
            separated = separate_chunk_indicator_from_fence(chunk)
            assert sum(line.startswith("```") for line in separated.split("\n")) == 2, separated[-60:]
