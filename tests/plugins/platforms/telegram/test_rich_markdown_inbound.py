"""Inbound rich blocks → markdown, structure and links preserved."""

from types import SimpleNamespace

from telethon.tl.types import (
    InlineButtonTypeUrl,
    PageBlockButtonRow,
    PageBlockDetails,
    PageBlockHeading1,
    PageBlockList,
    PageBlockMath,
    PageBlockParagraph,
    PageBlockPhoto,
    PageBlockTable,
    PageButton,
    PageCaption,
    PageListItemText,
    PageTableCell,
    PageTableRow,
    RichMessage,
    TextBold,
    TextConcat,
    TextPlain,
    TextUrl,
)

from plugins.platforms.telegram.telegram_entities import inbound_message_text
from plugins.platforms.telegram.telegram_rich_markdown import rich_message_to_markdown


def _p(text):
    return TextPlain(text=text)


def test_blocks_to_markdown():
    rich = RichMessage(blocks=[
        PageBlockHeading1(text=_p("Title")),
        PageBlockParagraph(text=TextConcat(texts=[
            _p("See "), TextBold(text=_p("this")), _p(" "),
            TextUrl(text=_p("site"), url="https://example.com", webpage_id=0)])),
        PageBlockList(items=[
            PageListItemText(text=_p("done"), checkbox=True, checked=True),
            PageListItemText(text=_p("todo"), checkbox=True, checked=False)]),
        PageBlockDetails(title=_p("More"), open=False,
                         blocks=[PageBlockParagraph(text=_p("hidden body"))]),
        PageBlockMath(source="x^2"),
        PageBlockPhoto(photo_id=1, caption=PageCaption(text=_p("a cat"), credit=_p(""))),
        PageBlockButtonRow(buttons=[
            PageButton(text=_p("Open"), type=InlineButtonTypeUrl(url="https://t.me/x"))]),
    ], photos=[], documents=[])
    assert rich_message_to_markdown(rich) == (
        "# Title\n\n"
        "See **this** [site](https://example.com)\n\n"
        "- [x] done\n- [ ] todo\n\n"
        "**More** (collapsed)\nhidden body\n\n"
        "$$x^2$$\n\n"
        "[Photo: a cat]\n\n"
        "[Buttons: [Open](https://t.me/x)]")


def test_table_markdown_and_wide_table_list():
    def row(*cells):
        return PageTableRow(cells=[PageTableCell(text=_p(c)) for c in cells])
    rich = RichMessage(blocks=[PageBlockTable(
        title=_p("Prices"), rows=[row("Item", "Cost"), row("Tea", "10")])],
        photos=[], documents=[])
    assert rich_message_to_markdown(rich) == (
        "Prices\n| Item | Cost |\n| --- | --- |\n| Tea | 10 |")
    wide = RichMessage(blocks=[PageBlockTable(
        title=_p(""), rows=[row(*[str(i) for i in range(8)])])],
        photos=[], documents=[])
    assert rich_message_to_markdown(wide) == "- 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7"


def test_inbound_text_prefers_rich_blocks_over_fallback():
    rich = RichMessage(blocks=[PageBlockParagraph(text=_p("rich body"))],
                       photos=[], documents=[])
    message = SimpleNamespace(message="plain fallback", entities=[], rich_message=rich)
    assert inbound_message_text(message) == "rich body"
