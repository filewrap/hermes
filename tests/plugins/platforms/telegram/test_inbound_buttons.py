"""Inline/reply keyboard notes on inbound messages."""

from types import SimpleNamespace

from telethon.tl.types import (
    InlineButtonTypeCallback,
    InlineButtonTypeCopy,
    InlineButtonTypeUrl,
    InlineButtonTypeUserProfile,
    InlineButtonTypeWebView,
    KeyboardButton,
    KeyboardButtonRow,
    KeyboardButtonStyle,
    KeyboardInlineButton,
    KeyboardInlineButtonRow,
    ReplyInlineMarkup,
    ReplyKeyboardMarkup,
)

from plugins.platforms.telegram.telegram_buttons import (
    append_buttons_notes,
    buttons_note,
)


def _msg(markup):
    return SimpleNamespace(reply_markup=markup)


def test_no_markup_is_empty():
    assert buttons_note(_msg(None)) == ""
    assert buttons_note(SimpleNamespace()) == ""


def test_inline_rows_rendered():
    markup = ReplyInlineMarkup(rows=[
        KeyboardInlineButtonRow(buttons=[
            KeyboardInlineButton(text="Open", type=InlineButtonTypeUrl(url="https://t.me/x")),
            KeyboardInlineButton(text="Vote", type=InlineButtonTypeCallback(data=b"vote:1")),
        ]),
        KeyboardInlineButtonRow(buttons=[
            KeyboardInlineButton(text="App", type=InlineButtonTypeWebView(url="https://app.example")),
            KeyboardInlineButton(text="Copy code", type=InlineButtonTypeCopy(copy_text="1234")),
            KeyboardInlineButton(text="Profile", type=InlineButtonTypeUserProfile(user_id=42)),
        ]),
    ])
    assert buttons_note(_msg(markup)) == (
        "[Buttons: [Open](https://t.me/x) | Vote (callback: vote:1); "
        '[App](https://app.example) (web app) | Copy code (copy: "1234") | '
        "[Profile](tg://user?id=42)]")


def test_reply_keyboard_and_style():
    markup = ReplyKeyboardMarkup(rows=[KeyboardButtonRow(buttons=[
        KeyboardButton(text="Yes", type=None, style=KeyboardButtonStyle(bg_primary=True)),
        KeyboardButton(text="No", type=None),
    ])])
    assert buttons_note(_msg(markup)) == "[Reply keyboard: Yes (primary) | No]"


def test_append_dedupes_album():
    markup = ReplyInlineMarkup(rows=[KeyboardInlineButtonRow(buttons=[
        KeyboardInlineButton(text="Open", type=InlineButtonTypeUrl(url="https://t.me/x"))])])
    out = append_buttons_notes([_msg(markup), _msg(markup)], "hello")
    assert out == "hello\n[Buttons: [Open](https://t.me/x)]"
