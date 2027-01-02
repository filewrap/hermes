"""Streaming previews and the final edit share one format (#49536), fork-native.

Upstream's preview could go out plain and finalize as MarkdownV2, flipping
the message's parse mode in place. This fork's Telegram transport is
Telethon/MTProto rich messages: preview and final are both
``messages.editMessage`` requests carrying an ``InputRichMessageMarkdown``
payload (layer 237 ``messages.editMessage`` with
``rich_message:flags.23?InputRichMessage``), so the invariant under test is
that both edits carry the same rich-markdown format, a partial preview lands
whole, a short flood wait retries the same payload, and a table frame at
the old 4,096 display limit keeps its ``~`` estimates.
"""
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.adapter import TelegramAdapter
from plugins.platforms.telegram.mtproto_rich import input_rich_message


class _FakeClient:
    """Callable MTProto client double: records requests, replays failures.

    No ``get_input_entity``: the adapter then uses the chat id as the peer,
    which is all these request-shape assertions need.
    """

    def __init__(self):
        self.requests = []
        self.failures = []

    async def __call__(self, request):
        self.requests.append(request)
        if self.failures:
            raise self.failures.pop(0)
        return None


def _adapter() -> TelegramAdapter:
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    adapter._client = _FakeClient()
    return adapter


def _rich_markdown(request) -> str:
    assert type(request.rich_message).__name__ == "InputRichMessageMarkdown"
    return request.rich_message.markdown


@pytest.mark.asyncio
async def test_preview_and_final_edits_share_rich_markdown_format():
    adapter = _adapter()
    preview = await adapter.edit_message("123", "456", "Here is **bold** and", finalize=False)
    final = await adapter.edit_message("123", "456", "Here is **bold** and more", finalize=True)

    assert preview.success and final.success
    requests = adapter._client.requests
    assert [type(r).__name__ for r in requests] == ["EditMessageRequest"] * 2
    # Same format both times: rich markdown, never a plain-then-formatted flip.
    assert [_rich_markdown(r) for r in requests] == [
        "Here is **bold** and", "Here is **bold** and more"]


@pytest.mark.asyncio
async def test_partial_preview_lands_whole_in_one_rich_edit():
    """An unclosed fence/bold mid-stream is rich-markdown source, not a parse
    error: the preview edit carries the partial text exactly, nothing lost
    and no raw-text retry needed."""
    adapter = _adapter()
    partial = "Code:\n```python\nprint('x')\nhalf **bold"

    result = await adapter.edit_message("123", "456", partial, finalize=False)

    assert result.success is True
    assert len(adapter._client.requests) == 1
    shown = _rich_markdown(adapter._client.requests[0])
    assert "print('x')" in shown and "half **bold" in shown  # nothing lost


@pytest.mark.asyncio
async def test_final_edit_after_short_flood_wait_retries_same_payload(monkeypatch):
    adapter = _adapter()
    flood = Exception("Flood control exceeded. Retry after 2 seconds")
    flood.seconds = 2.0  # Telethon FloodWaitError shape
    adapter._client.failures = [flood]
    sleep = AsyncMock()
    monkeypatch.setattr("plugins.platforms.telegram.telethon_adapter.asyncio.sleep", sleep)

    result = await adapter.edit_message("123", "456", "Done: **bold**", finalize=True)

    assert result.success is True
    sleep.assert_awaited_once_with(2.0)
    requests = adapter._client.requests
    assert len(requests) == 2
    assert _rich_markdown(requests[-1]) == "Done: **bold**"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [4096, 4097])
@pytest.mark.parametrize("draft", [False, True])
async def test_table_frame_preserves_estimates_at_display_limit(size, draft):
    """A table whose displayed text sits at/over the legacy 4,096 limit keeps
    every ``~`` estimate: rich messages carry the pipe table as markdown
    (32,768-char rich limit), so no frame compaction may drop the estimates
    on either the edit route or the rich-draft payload."""
    adapter = _adapter()
    rows = [f"| Route {i} 🚆 | ~25 | ~40 | ~55 |" for i in range(45)]
    table = "| Route | Morning minutes | Midday minutes | Evening minutes |\n|---|---|---|---|\n" + "\n".join(rows)

    def units(text):
        return len(text.encode("utf-16-le")) // 2

    padding = size - units(table)
    assert padding > 0
    content = "x" * (padding - 1) + "\n" + table
    assert units(content) == size

    if draft:
        # The fork's streaming draft payload: a rich-message draft action
        # wrapping the same rich message (layer 237), built here directly.
        from telethon import types

        action = types.InputSendMessageRichMessageDraftAction(
            random_id=1, rich_message=input_rich_message(content))
        shown = action.rich_message.markdown
    else:
        result = await adapter.edit_message("123", "456", content, finalize=True)
        assert result.success
        assert len(adapter._client.requests) == 1
        shown = _rich_markdown(adapter._client.requests[0])
    assert shown.count("~") == 3 * len(rows)
    assert table in shown
