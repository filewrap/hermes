"""Tests for Telegram ``text_link`` entity expansion in inbound messages.

Telegram delivers a URL attached to a word (e.g. "тут" -> github.com) as a
``text_link`` entity. The visible text carries no URL, so without expansion the
model only ever sees the bare word and cannot fetch the link. ``expand_link_entities``
inlines the real URL right after its anchor for both ``text`` and ``caption``.
"""

import pytest
from telethon.tl.types import MessageEntityTextUrl

from plugins.platforms.telegram.telegram_entities import (
    expand_link_entities,
    expand_quote_link_entities,
    inbound_message_text,
)


class _Entity:
    def __init__(self, type, offset, length, url=None):
        self.type = type
        self.offset = offset
        self.length = length
        self.url = url


class _Message:
    def __init__(self, text=None, caption=None, entities=None, caption_entities=None):
        self.text = text
        self.caption = caption
        self.entities = entities
        self.caption_entities = caption_entities


def test_hidden_link_in_word_is_inlined():
    msg = _Message(
        text="Ссылка: тут\n#tag",
        entities=[_Entity("text_link", 8, 3, "https://github.com/Cysharp/R3")],
    )
    out = expand_link_entities(msg)
    assert "https://github.com/Cysharp/R3" in out
    assert out.startswith("Ссылка: [тут](https://github.com/Cysharp/R3)")



def test_caption_link_on_media_is_inlined():
    msg = _Message(
        caption="Смотри тут проект",
        caption_entities=[_Entity("text_link", 7, 3, "https://example.com/x")],
    )
    assert expand_link_entities(msg) == "Смотри [тут](https://example.com/x) проект"


def test_utf16_offset_is_respected_after_emoji():
    # Telegram entity offsets are measured in UTF-16 code units. The emoji is
    # two units, so the visible anchor starts at offset 3, not Python index 2.
    msg = _Message(
        text="🔥 тут",
        entities=[_Entity("text_link", 3, 3, "https://example.com/emoji")],
    )
    assert expand_link_entities(msg) == "🔥 [тут](https://example.com/emoji)"


def test_already_rendered_link_is_left_alone():
    msg = _Message(
        text="see [docs](https://example.com/d) now",
        entities=[_Entity("text_link", 5, 4, "https://example.com/d")],
    )
    assert expand_link_entities(msg) == "see [docs](https://example.com/d) now"





@pytest.mark.parametrize(
    "entity",
    [
        _Entity("text_link", 1, 99, "https://example.com/past-end"),
        _Entity("text_link", 0, 1, 123),
        _Entity("text_link", "invalid", 1, "https://example.com/bad-offset"),
    ],
)
def test_malformed_link_entities_are_ignored(entity):
    msg = _Message(text="abc", entities=[entity])
    assert expand_link_entities(msg) == "abc"


def test_text_does_not_use_caption_entities():
    msg = _Message(
        text="plain text",
        caption="linked caption",
        caption_entities=[_Entity("text_link", 0, 6, "https://example.com/caption")],
    )
    assert expand_link_entities(msg) == "plain text"


def test_offset_inside_utf16_surrogate_pair_is_ignored():
    msg = _Message(
        text="🔥 link",
        entities=[_Entity("text_link", 1, 1, "https://example.com/mid-surrogate")],
    )
    assert expand_link_entities(msg) == "🔥 link"


def test_anchor_that_is_already_the_url_is_not_duplicated():
    url = "https://example.com/self"
    msg = _Message(text=f"see {url} now", entities=[_Entity("text_link", 4, len(url), url)])
    assert expand_link_entities(msg) == f"see {url} now"


class _Quote:
    def __init__(self, text, position):
        self.text = text
        self.position = position


def test_quote_link_offsets_are_utf16_after_emoji():
    # The emoji is two UTF-16 units: the quote starts at position 3, the link at offset 7.
    replied = _Message(text="🔥 see docs here", entities=[_Entity("text_link", 7, 4, "https://example.com/d")])
    assert expand_quote_link_entities(_Quote("docs here", 7), replied) == "[docs](https://example.com/d) here"
    assert expand_quote_link_entities(_Quote("see docs", 3), replied) == "see [docs](https://example.com/d)"


def test_quote_of_a_caption_uses_caption_links():
    replied = _Message(caption="Chart: weekly", caption_entities=[_Entity("text_link", 7, 6, "https://example.com/w")])
    assert expand_quote_link_entities(_Quote("weekly", 7), replied) == "[weekly](https://example.com/w)"


def test_quote_cutting_through_a_link_leaves_it_out():
    replied = _Message(text="read the full report", entities=[_Entity("text_link", 9, 11, "https://example.com/r")])
    assert expand_quote_link_entities(_Quote("read the full", 0), replied) == "read the full"


def test_partial_quote_of_a_cron_delivery_keeps_its_header():
    """Selecting one line of a wrapped cron delivery still marks it as that delivery (#26714);
    the gateway frames any quote that starts with the header as a past report."""
    from gateway.inbound_reply_context import reply_pointer

    replied = _Message(text="Cronjob Response: nightly-ops\n-------------\n\nDeploy prod now.",
                              entities=[])
    quoted = expand_quote_link_entities(_Quote("Deploy prod now.", 44), replied)
    assert quoted == "Cronjob Response: nightly-ops\n…\nDeploy prod now."
    assert reply_pointer(quoted).startswith("[Replying to an earlier scheduled cron delivery")
    plain = _Message(text="Deploy prod now, said the user.", entities=[])
    assert expand_quote_link_entities(_Quote("Deploy prod now", 0), plain) == "Deploy prod now"


class _TelethonMessage:
    """MTProto shape: plain text (or media caption) in ``message``, TL entities."""

    def __init__(self, message="", entities=None):
        self.message = message
        self.entities = entities


def test_telethon_text_url_entities_are_inlined():
    # A forwarded channel list: every name is a hyperlink, the visible text
    # carries no URL at all. Telethon entities have no ``type`` attribute.
    text = "频道甲 - 267.4k人\n频道乙 - 120.3k人"
    msg = _TelethonMessage(text, [
        MessageEntityTextUrl(offset=0, length=3, url="https://t.me/alpha"),
        MessageEntityTextUrl(offset=14, length=3, url="https://t.me/beta"),
    ])
    assert inbound_message_text(msg) == (
        "[频道甲](https://t.me/alpha) - 267.4k人\n"
        "[频道乙](https://t.me/beta) - 120.3k人"
    )


def test_telethon_caption_link_is_inlined():
    msg = _TelethonMessage(
        "see docs", [MessageEntityTextUrl(offset=4, length=4, url="https://example.com/d")])
    assert inbound_message_text(msg) == "see [docs](https://example.com/d)"


def test_telethon_message_without_links_is_unchanged():
    assert inbound_message_text(_TelethonMessage("plain https://t.me/x")) == "plain https://t.me/x"
    assert inbound_message_text(_TelethonMessage("")) == ""
    assert inbound_message_text(None) == ""


def test_expand_link_entities_accepts_telethon_entities():
    msg = _Message(
        text="click here",
        entities=[MessageEntityTextUrl(offset=6, length=4, url="https://t.me/here")],
    )
    assert expand_link_entities(msg) == "click [here](https://t.me/here)"


def test_quote_of_telethon_message_inlines_its_links():
    replied = _TelethonMessage(
        "see docs here", [MessageEntityTextUrl(offset=4, length=4, url="https://example.com/d")])
    quote = _Quote("docs here", 4)
    assert expand_quote_link_entities(quote, replied) == "[docs](https://example.com/d) here"


def _tl(name, offset, length, **kwargs):
    from telethon.tl import types
    return getattr(types, name)(offset=offset, length=length, **kwargs)


def test_bold_italic_strike_spoiler_underline_preserved():
    msg = _TelethonMessage("bold italic strike spoiler under", [
        _tl("MessageEntityBold", 0, 4),
        _tl("MessageEntityItalic", 5, 6),
        _tl("MessageEntityStrike", 12, 6),
        _tl("MessageEntitySpoiler", 19, 7),
        _tl("MessageEntityUnderline", 27, 5),
    ])
    assert inbound_message_text(msg) == "**bold** *italic* ~~strike~~ ||spoiler|| <u>under</u>"


def test_nested_bold_italic_link():
    msg = _TelethonMessage("click here now", [
        _tl("MessageEntityBold", 0, 10),
        MessageEntityTextUrl(offset=6, length=4, url="https://t.me/here"),
    ])
    assert inbound_message_text(msg) == "**click [here](https://t.me/here)** now"


def test_code_and_pre_with_language():
    msg = _TelethonMessage("run ls -la\nprint(1)", [
        _tl("MessageEntityCode", 4, 6),
        _tl("MessageEntityPre", 11, 8, language="python"),
    ])
    assert inbound_message_text(msg) == "run `ls -la`\n```python\nprint(1)\n```"


def test_blockquote_lines_prefixed():
    msg = _TelethonMessage("intro\nquoted line\nsecond", [
        _tl("MessageEntityBlockquote", 6, 18),
    ])
    assert inbound_message_text(msg) == "intro\n> quoted line\n> second"


def test_mention_name_keeps_user_id():
    msg = _TelethonMessage("ask Kailash please", [
        _tl("MessageEntityMentionName", 4, 7, user_id=6802929470),
    ])
    assert inbound_message_text(msg) == "ask [Kailash](tg://user?id=6802929470) please"


def test_plain_markdown_chars_escaped_only_outside_entities():
    msg = _TelethonMessage("2 * 3 = 6 and a_b", [_tl("MessageEntityBold", 0, 1)])
    assert inbound_message_text(msg) == "**2** \\* 3 = 6 and a_b"


def test_no_entities_text_unchanged():
    assert inbound_message_text(_TelethonMessage("/settings now")) == "/settings now"
    assert inbound_message_text(_TelethonMessage("price 5 * 2")) == "price 5 * 2"


def test_quote_from_rich_message_uses_only_the_selected_rich_texts():
    """A quote chosen from a rich message has empty ``text`` and the selection in ``rich_texts``
    (kept in ``api_kwargs`` by the upstream library). A line quoted from a cron report still
    carries the report's header. Ported from upstream's reply-quote test."""
    from types import SimpleNamespace

    def quoted(first_line):
        replied = SimpleNamespace(
            text="", caption=None, rich_message=None,
            api_kwargs={"rich_message": {"blocks": [
                {"type": "paragraph", "text": first_line},
                {"type": "paragraph", "text": [{"type": "bold", "text": "Item B"}, ": rotate keys"]}]}})
        quote = SimpleNamespace(
            text="", position=19,
            api_kwargs={"rich_texts": [[{"type": "bold", "text": "Item B"}, ": rotate keys"]]})
        return expand_quote_link_entities(quote, replied)

    assert quoted("Item A: deploy fix") == "Item B: rotate keys"
    assert quoted("Cronjob Response: ops") == "Cronjob Response: ops\n…\nItem B: rotate keys"
