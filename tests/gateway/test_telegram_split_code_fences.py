"""A long Telegram reply that splits inside a code block still arrives as code, and the emphasis
after it as emphasis.

Fork-native: this fork's Telegram transport is Telethon (MTProto, rich messages), so the split is
exercised directly on ``plugins.platforms.telegram.telegram_chunking`` — both its formatted-first
route (``split_formatted_mdv2`` over ``to_markdown_v2`` output) and its raw overflow-edit route
(``split_raw_carrying_emphasis``, whose carried raw-markdown chunks are the text the fork sends).
"""

import pytest

from gateway.platforms.base import utf16_len
from plugins.platforms.telegram.telegram_chunking import separate_chunk_indicator_from_fence
from tests.gateway.test_telegram_split_entities import (
    LIMIT,
    _render_raw_chunks,
    _split_formatted,
    _split_raw,
    _styled_everywhere,
)

CODE = "\n".join(f"line_{i} = compute({i})" for i in range(420))
REPLY = f"Here is the file:\n\n```python\n{CODE}\n```\n\nThat is all of it."


@pytest.mark.parametrize("route", ["formatted", "raw-overflow"])
def test_split_inside_code_keeps_every_part_a_code_block(route):
    if route == "formatted":
        chunks = _split_formatted(REPLY)
    else:
        chunks = [separate_chunk_indicator_from_fence(chunk) for chunk in _split_raw(REPLY)]
    assert len(chunks) > 2
    for chunk in chunks:
        assert utf16_len(chunk) <= LIMIT, chunk[-60:]
        assert "\\`" not in chunk, chunk[-60:]  # an escaped fence is shown as literal backticks
        # Fences are closed at the cut and reopened on the next part: two fence lines per part.
        assert sum(line.startswith("```") for line in chunk.split("\n")) == 2, chunk[-60:]


@pytest.mark.parametrize("route", ["formatted", "raw-overflow"])
def test_emphasis_after_code_survives_a_cut_just_before_the_closing_fence(route):
    """That cut lost the splitter's place in the reply, so italics cut later showed literal asterisks."""
    for pad in range(0, 60, 6):
        code = "x" * pad + ("\n" + "x" * 59) * 100
        content = f"```python\n{code}\n```\n\n" + "Now *a long italic stretch of words that goes on* then. " * 160
        if route == "formatted":
            chunks = _split_formatted(content)
            assert _styled_everywhere(chunks), (pad, [c[-40:] for c in chunks])
        else:
            carried = _split_raw(content)
            # Raw markdown is what the fork sends: no italic marker is escaped into literal
            # text, and each part's markers pair up (closed at the cut, reopened after it).
            assert all("\\*" not in chunk and chunk.count("*") % 2 == 0 for chunk in carried), (
                pad, [c[-40:] for c in carried])
            assert _styled_everywhere(_render_raw_chunks(carried)), (pad, [c[-40:] for c in carried])
