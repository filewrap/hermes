"""Regression guards for Telegram's MTProto-only Rich Message transport."""
from pathlib import Path

from gateway.config import PlatformConfig
from plugins.platforms.telegram.adapter import _build_adapter
from plugins.platforms.telegram.mtproto_rich import edit_request, input_rich_message, send_request
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter


def _walk(node):
    """Walk Telethon TL objects/lists without relying on their repr formatting."""
    from telethon import types

    yield node
    if isinstance(node, (list, tuple)):
        for child in node:
            yield from _walk(child)
    elif isinstance(node, types.TLObject):
        for child in vars(node).values():
            if isinstance(child, (types.TLObject, list, tuple)):
                yield from _walk(child)


def test_registered_telegram_adapter_is_telethon_mtproto():
    adapter = _build_adapter(PlatformConfig(extra={}))
    assert isinstance(adapter, TelethonAdapter)
    assert adapter.name == "Telegram (MTProto)"


def test_telegram_source_has_no_bot_api_rich_message_endpoint_wiring():
    root = Path(__file__).resolve().parents[2]
    for relative in (
        "plugins/platforms/telegram/adapter.py",
        "plugins/platforms/telegram/telethon_adapter.py",
    ):
        source = (root / relative).read_text(encoding="utf-8")
        assert "sendRichMessage" not in source
        assert "sendRichMessageDraft" not in source
        assert "_bot_api_rich_fallback" not in source


def test_display_latex_is_sent_as_native_page_block_math_with_surrounding_blocks():
    from telethon import types

    source = (
        "## Derivation\n\n"
        "For **x**, the integral is:\n\n"
        "$$\n\\int_0^1 x^2\\,dx=\\frac13\n$$\n\n"
        "- First step\n- Final result"
    )
    request = send_request(types.PeerUser(1), source)

    assert isinstance(request.rich_message, types.InputRichMessage)
    blocks = request.rich_message.blocks
    assert [type(block).__name__ for block in blocks] == [
        "PageBlockHeading2", "PageBlockParagraph", "PageBlockMath", "PageBlockList",
    ]
    assert blocks[2].source == r"\int_0^1 x^2\,dx=\frac13"
    assert len(request._bytes()) > 0  # The MTProto request serializes with native blocks.


def test_inline_latex_uses_native_text_math_and_retains_markdown_emphasis():
    from telethon import types

    request = send_request(types.PeerUser(1), "The **answer** is $x^2 + y^2$. ")
    assert isinstance(request.rich_message, types.InputRichMessage)
    nodes = list(_walk(request.rich_message))
    assert any(isinstance(node, types.TextMath) and node.source == "x^2 + y^2" for node in nodes)
    assert any(isinstance(node, types.TextBold) for node in nodes)
    assert len(request._bytes()) > 0


def test_math_fence_is_native_page_block_and_dollars_in_code_are_not_math():
    from telethon import types

    request = send_request(types.PeerUser(1), "```latex\n\\sum_{n=1}^N n\n```")
    assert isinstance(request.rich_message, types.InputRichMessage)
    assert len(request.rich_message.blocks) == 1
    assert isinstance(request.rich_message.blocks[0], types.PageBlockMath)
    assert request.rich_message.blocks[0].source == r"\sum_{n=1}^N n"

    code = "Example: `$x$`\n\n```python\nprint('$$x$$')\n```"
    code_request = send_request(types.PeerUser(1), code)
    assert isinstance(code_request.rich_message, types.InputRichMessage)
    assert any(isinstance(block, types.PageBlockPreformatted) for block in code_request.rich_message.blocks)
    copy_row = next(block for block in code_request.rich_message.blocks
                    if isinstance(block, types.PageBlockButtonRow))
    assert isinstance(copy_row.buttons[0].type, types.InlineButtonTypeCopy)
    assert copy_row.buttons[0].type.copy_text == "print('$$x$$')"
    inline_copy = next(node for node in _walk(code_request.rich_message)
                       if isinstance(node, types.TextButton))
    assert isinstance(inline_copy.type, types.InlineButtonTypeCopy)
    assert inline_copy.type.copy_text == "$x$"
    assert len(code_request._bytes()) > 0


def test_markdown_hrefs_and_command_code_use_native_rich_link_and_copy_actions():
    from telethon import types

    source = "Open [the guide](https://example.com/docs), then run `/start`.\n\n```bash\necho ready\n```"
    request = send_request(types.PeerUser(1), source)
    nodes = list(_walk(request.rich_message))
    assert any(isinstance(node, types.TextUrl) and node.url == "https://example.com/docs" for node in nodes)
    assert any(isinstance(node, types.TextButton) and isinstance(node.type, types.InlineButtonTypeCopy)
               and node.type.copy_text == "/start" for node in nodes)
    assert any(isinstance(node, types.PageButton) and isinstance(node.type, types.InlineButtonTypeCopy)
               and node.type.copy_text == "echo ready" for node in nodes)
    assert len(request._bytes()) > 0


def test_fenced_code_copy_pagebutton_boundary_is_100_characters():
    from telethon import types

    for size, expects_copy in ((100, True), (101, False)):
        code = "x" * size
        request = send_request(types.PeerUser(1), f"```text\n{code}\n```")
        assert isinstance(request.rich_message, types.InputRichMessage)
        pre = next(block for block in request.rich_message.blocks
                   if isinstance(block, types.PageBlockPreformatted))
        assert pre.text.text == code
        copy_rows = [block for block in request.rich_message.blocks
                     if isinstance(block, types.PageBlockButtonRow)
                     and any(isinstance(button.type, types.InlineButtonTypeCopy)
                             for button in block.buttons)]
        assert bool(copy_rows) is expects_copy
        if expects_copy:
            assert copy_rows[0].buttons[0].type.copy_text == code
        assert len(request._bytes()) > 0


def test_inline_code_copy_textbutton_boundary_is_100_characters():
    from telethon import types

    for size, expects_copy in ((100, True), (101, False)):
        code = "x" * size
        request = send_request(types.PeerUser(1), f"`{code}`")
        inline_buttons = [node for node in _walk(request.rich_message)
                          if isinstance(node, types.TextButton)]
        copies = [node for node in inline_buttons
                  if isinstance(node.type, types.InlineButtonTypeCopy)]
        assert bool(copies) is expects_copy
        if expects_copy:
            assert copies[0].type.copy_text == code
        else:
            assert not inline_buttons
            assert any(isinstance(node, types.TextFixed) for node in _walk(request.rich_message))
        assert len(request._bytes()) > 0


def test_markdown_html_send_and_edit_remain_native_rich_message_variants():
    from telethon import types

    markdown = send_request(types.PeerUser(1), "**Strong** and _emphasized_.")
    assert isinstance(markdown.rich_message, types.InputRichMessageMarkdown)
    assert len(markdown._bytes()) > 0

    html_source = "<table><tr><th>Term</th><th>Value</th></tr><tr><td>x</td><td>2</td></tr></table>"
    html = send_request(types.PeerUser(1), html_source)
    assert isinstance(html.rich_message, types.InputRichMessageHTML)
    assert html.rich_message.html == html_source
    assert len(html._bytes()) > 0
    html_link_source = '<p>Open <a href="https://example.com/docs">the guide</a>.</p>'
    html_link = send_request(types.PeerUser(1), html_link_source, rich_format="html")
    assert isinstance(html_link.rich_message, types.InputRichMessageHTML)
    assert html_link.rich_message.html == html_link_source
    assert len(html_link._bytes()) > 0

    edited = edit_request(types.PeerUser(1), 17, "$$x^2$$")
    assert isinstance(edited.rich_message, types.InputRichMessage)
    assert isinstance(edited.rich_message.blocks[0], types.PageBlockMath)
    assert len(edited._bytes()) > 0


def test_auto_detects_embedded_html_after_prose_but_keeps_code_examples_literal():
    from telethon import types
    from plugins.platforms.telegram.mtproto_rich import send_request

    html_source = 'Status: <b>ready</b>; style: <i>native</i>. <a href="https://example.com">Open</a>'
    html = send_request(types.PeerUser(1), html_source)
    assert isinstance(html.rich_message, types.InputRichMessageHTML)
    assert html.rich_message.html == html_source
    assert html.message == html_source
    assert len(html._bytes()) > 0

    code_example = "Literal tags:\n```html\n<b>ready</b>\n```"
    code = send_request(types.PeerUser(1), code_example)
    assert not isinstance(code.rich_message, types.InputRichMessageHTML)
    assert isinstance(code.rich_message, types.InputRichMessage)


def test_in_body_rich_buttons_render_and_validate_server_limits():
    import pytest
    from telethon import types
    from plugins.platforms.telegram.mtproto_rich import (
        rich_button, rich_button_row, rich_page_footer, send_request,
    )

    assert rich_button("Docs", kind="url", value="https://example.com", style="primary") == (
        '<tg-button type="url" style="primary" url="https://example.com">Docs</tg-button>')
    assert rich_button("Copy", kind="copy", value="clipboard") == (
        '<tg-button type="copy_text" text="clipboard">Copy</tg-button>')
    assert rich_button("Member", kind="profile", value="8") == (
        '<tg-button type="url" url="tg://user?id=8">Member</tg-button>')
    assert rich_button("Details", kind="callback", value="ps:1:home", style="link") == (
        '<tg-button type="callback_data" style="link" data="ps:1:home">Details</tg-button>')
    assert rich_button("Locked", kind="disabled", style="primary") == (
        '<tg-button type="disabled" style="primary">Locked</tg-button>')
    assert rich_button("A & <B>", kind="url", value="https://example.com") == (
        '<tg-button type="url" url="https://example.com">A &amp; &lt;B&gt;</tg-button>')
    assert rich_button_row([rich_button("One", kind="callback", value="x")], align="center") == (
        '<tg-button-row align="center">'
        '<tg-button type="callback_data" data="x">One</tg-button></tg-button-row>')
    assert rich_page_footer(2, 3, 41) == "<p><i>Page 2 of 3 • total 41</i></p>"
    with pytest.raises(ValueError, match="Callback rich buttons"):
        rich_button("Go", kind="callback", value="x" * 65)
    with pytest.raises(ValueError, match="Copy rich buttons"):
        rich_button("Copy", kind="copy", value="x" * 257)
    with pytest.raises(ValueError, match="link button style"):
        rich_button("Open", kind="url", value="https://example.com", style="link")
    with pytest.raises(ValueError, match="numeric Telegram user ID"):
        rich_button("Member", kind="profile", value="not-a-user")
    with pytest.raises(ValueError, match="WebView|kind must be"):
        rich_button("App", kind="webview", value="https://example.com")
    with pytest.raises(ValueError, match="1–8 buttons"):
        rich_button_row([])
    with pytest.raises(ValueError, match="Page indexation"):
        rich_page_footer(0, 1, 1)

    html_source = ('<p>Read the guide.</p><tg-button-row>'
                   '<tg-button type="callback_data" data="ps:1:home">Open</tg-button></tg-button-row>')
    sent = send_request(types.PeerUser(1), html_source)
    assert isinstance(sent.rich_message, types.InputRichMessageHTML)
    assert sent.rich_message.html == html_source
    assert len(sent._bytes()) > 0


def test_html_finals_drop_empty_label_buttons_instead_of_failing_delivery():
    """A model-written <tg-button> with no visible label used to make the
    server reject the whole reply (RICH_MESSAGE_BUTTON_TEXT_EMPTY); the HTML
    branch sends markup verbatim, so the empty button must go at the boundary."""
    from telethon import types
    from plugins.platforms.telegram.mtproto_rich import input_rich_html, strip_empty_rich_buttons

    # One empty button among good ones: only it goes, the answer and the good button stay.
    html = ('<p>Main Kiro hoon.</p><tg-button-row>'
            '<tg-button type="callback_data" data="x"></tg-button>'
            '<tg-button type="url" url="https://example.com">Docs</tg-button></tg-button-row>'
            '<p>Config ke hisaab se Opus 5.5 chal raha hai.</p>')
    cleaned, dropped = strip_empty_rich_buttons(html)
    assert dropped == 1
    assert 'data="x"' not in cleaned
    assert '<tg-button-row>' in cleaned and 'Docs</tg-button>' in cleaned
    assert 'Main Kiro hoon' in cleaned

    # Whitespace-only and nested-empty labels, and a copy button with no label.
    assert strip_empty_rich_buttons('<tg-button type="url" url="https://x">   </tg-button>')[1] == 1
    assert strip_empty_rich_buttons('<tg-button type="url" url="https://x"><b></b></tg-button>')[1] == 1
    assert strip_empty_rich_buttons('<tg-button type="copy_text" text="abc"></tg-button>')[1] == 1

    # A row left with no buttons goes with them; the text survives.
    emptied = input_rich_html('<p>Hi</p><tg-button-row><tg-button type="callback_data" data="y"></tg-button></tg-button-row>')
    assert '<tg-button-row>' not in emptied.html
    assert 'Hi' in emptied.html

    # End to end: a final with an empty button still sends as HTML, clean.
    sent = send_request(types.PeerUser(1), html)
    assert isinstance(sent.rich_message, types.InputRichMessageHTML)
    assert 'data="x"' not in sent.rich_message.html
    assert 'Docs</tg-button>' in sent.rich_message.html
    assert len(sent._bytes()) > 0

    # Valid buttons pass through untouched.
    valid = ('<p>Read the guide.</p><tg-button-row>'
             '<tg-button type="callback_data" data="ps:1:home">Open</tg-button></tg-button-row>')
    assert strip_empty_rich_buttons(valid) == (valid, 0)
    assert input_rich_html(valid).html == valid


def test_html_finals_drop_invalid_url_buttons_instead_of_failing_delivery():
    """A model-written <tg-button type="url"> with a missing, schemeless, or
    malformed URL used to make the server reject the whole reply (Button URL
    invalid); the HTML branch sends markup verbatim, so the bad button must
    go at the boundary — same shape as the empty-label fix."""
    from telethon import types
    from plugins.platforms.telegram.mtproto_rich import input_rich_html, strip_invalid_rich_button_urls

    # Each bad shape drops only its own button; the answer and good buttons stay.
    bad = ('<p>See the dashboard.</p><tg-button-row>'
           '<tg-button type="url">No URL</tg-button>'
           '<tg-button type="url" url="">Empty</tg-button>'
           '<tg-button type="url" url="example.com">No scheme</tg-button>'
           '<tg-button type="url" url="javascript:alert(1)">Bad scheme</tg-button>'
           '<tg-button type="url" url="https://example.com/a b">Space</tg-button>'
           '<tg-button type="url" url="https://example.com">Good</tg-button></tg-button-row>')
    cleaned, dropped = strip_invalid_rich_button_urls(bad)
    assert dropped == 5
    assert 'Good</tg-button>' in cleaned
    assert 'No URL' not in cleaned and 'No scheme' not in cleaned
    assert 'See the dashboard.' in cleaned

    # href carries the URL when url is absent: rewritten, not dropped.
    rewritten, dropped = strip_invalid_rich_button_urls(
        '<tg-button href="https://example.com">Docs</tg-button>')
    assert dropped == 0
    assert rewritten == '<tg-button url="https://example.com">Docs</tg-button>'

    # A too-long URL goes too.
    assert strip_invalid_rich_button_urls(
        '<tg-button type="url" url="https://example.com/' + 'x' * 2040 + '">Long</tg-button>')[1] == 1

    # Non-URL buttons are untouched, and a row left with no buttons goes.
    untouched = ('<tg-button-row>'
                 '<tg-button type="callback_data" data="ps:1:home">Open</tg-button>'
                 '<tg-button type="copy_text" text="abc">Copy</tg-button>'
                 '<tg-button type="switch_inline_query" query="test">Switch</tg-button>'
                 '<tg-button type="disabled">Off</tg-button></tg-button-row>')
    assert strip_invalid_rich_button_urls(untouched) == (untouched, 0)
    emptied = input_rich_html('<p>Hi</p><tg-button-row><tg-button type="url" url="example.com">Gone</tg-button></tg-button-row>')
    assert '<tg-button-row>' not in emptied.html
    assert 'Hi' in emptied.html

    # End to end: a final with a bad-URL button still sends as HTML, clean.
    sent = send_request(types.PeerUser(1), '<p>Hi</p><tg-button type="url" url="example.com">Gone</tg-button><tg-button type="url" url="https://example.com">Good</tg-button>')
    assert isinstance(sent.rich_message, types.InputRichMessageHTML)
    assert 'Gone</tg-button>' not in sent.rich_message.html
    assert 'Good</tg-button>' in sent.rich_message.html

    # The full button inventory passes through untouched: every kind and
    # style the model may write, with valid URLs and values.
    showcase = (
        '<!-- Callback: Default, Primary, Success, Danger, Link -->\n'
        '<tg-button type="callback_data" data="/default">Default</tg-button>\n'
        '<tg-button type="callback_data" style="primary" data="/primary">Primary</tg-button>\n'
        '<tg-button type="callback_data" style="success" data="/success">Success</tg-button>\n'
        '<tg-button type="callback_data" style="danger" data="/danger">Danger</tg-button>\n'
        '<tg-button type="callback_data" style="link" data="/link">Link Style</tg-button>\n'
        '<!-- URL: Default, Primary, Success, Danger (Link style NOT allowed for URL) -->\n'
        '<tg-button type="url" url="https://example.com">URL Default</tg-button>\n'
        '<tg-button type="url" style="primary" url="https://example.com">URL Primary</tg-button>\n'
        '<tg-button type="url" style="success" url="https://example.com">URL Success</tg-button>\n'
        '<tg-button type="url" style="danger" url="https://example.com">URL Danger</tg-button>\n'
        '<!-- Switch Inline Query: Default, Primary, Success, Danger -->\n'
        '<tg-button type="switch_inline_query" query="test">Switch</tg-button>\n'
        '<tg-button type="switch_inline_query" style="primary" query="test">Switch Primary</tg-button>\n'
        '<tg-button type="switch_inline_query" style="success" query="test">Switch Success</tg-button>\n'
        '<tg-button type="switch_inline_query" style="danger" query="test">Switch Danger</tg-button>\n'
        '<!-- Copy Text: Default, Primary, Success, Danger -->\n'
        '<tg-button type="copy_text" text="copied!">Copy</tg-button>\n'
        '<tg-button type="copy_text" style="primary" text="copied!">Copy Primary</tg-button>\n'
        '<tg-button type="copy_text" style="success" text="copied!">Copy Success</tg-button>\n'
        '<tg-button type="copy_text" style="danger" text="copied!">Copy Danger</tg-button>\n'
        '<!-- Disabled: Default, Primary, Success, Danger -->\n'
        '<tg-button type="disabled">Disabled</tg-button>\n'
        '<tg-button type="disabled" style="primary">Disabled Primary</tg-button>\n'
        '<tg-button type="disabled" style="success">Disabled Success</tg-button>\n'
        '<tg-button type="disabled" style="danger">Disabled Danger</tg-button>')
    assert strip_invalid_rich_button_urls(showcase) == (showcase, 0)
    assert input_rich_html(showcase).html == showcase


def test_rich_markdown_normalizer_preserves_math_and_indented_list_structure():
    from plugins.platforms.telegram.mtproto_rich import normalize_rich_markdown

    source = "Result:\n\n$$\nx^2 + y^2\n=z^2\n$$\n\n- parent\n  - nested\n1. ordered\n   continuation\n"
    normalized = normalize_rich_markdown(source)
    assert "$$\nx^2 + y^2\n=z^2\n$$" in normalized
    assert "- parent\n  - nested\n1. ordered\n   continuation" in normalized


def test_rich_message_chunking_respects_native_limit_without_splitting_formula_blocks():
    from plugins.platforms.telegram.mtproto_rich import MAX_RICH_MESSAGE_CHARS, split_rich_message

    formula = "$$\n\\sum_{n=1}^{10} n\n$$"
    parts = split_rich_message("p" * 32_740 + "\n\n" + formula + "\n\nConclusion")

    assert len(parts) == 2
    assert all(len(part) <= MAX_RICH_MESSAGE_CHARS for part in parts)
    assert "$$" not in parts[0]
    assert formula in parts[1]
    assert parts[0].endswith("(1/2)")
    assert parts[1].endswith("(2/2)")


def test_rich_message_chunking_never_cuts_inside_an_img_tag():
    """An embedded-photo ``<img>`` tag is one protected region: with no line
    break to fall back on and the tag straddling the length cap, the split
    lands before it, never inside it, so no part carries a broken reference."""
    from plugins.platforms.telegram.mtproto_rich import MAX_RICH_MESSAGE_CHARS, split_rich_message

    img = "<img src=\"tg://photo?id=1\">"
    # The tag straddles the first cut (32752): without protection the split
    # lands inside it; with protection it lands just before it, and both
    # parts still fit the cap once the "(n/2)" suffix is added.
    text = "p" * 32_740 + img + "q" * 32_732
    parts = split_rich_message(text)

    assert len(parts) == 2
    assert all(len(part) <= MAX_RICH_MESSAGE_CHARS for part in parts)
    assert sum(part.count(img) for part in parts) == 1
    assert all("<img" not in part or img in part for part in parts)


def test_math_rich_blocks_preserve_paragraphs_nested_list_indentation_and_tables():
    from telethon import types
    from plugins.platforms.telegram.mtproto_rich import send_request

    message = (
        "## Result\n\n"
        "Inline formula: \\(a^2+b^2=c^2\\).\n\n"
        "$$\n\\int_0^1 x\\,dx=\\frac12\n$$\n\n"
        "- Parent item\n  - Child item\n    - Grandchild item\n\n"
        "| Name | Value |\n|:-----|------:|\n| Answer | **42** |"
    )
    request = send_request(types.PeerUser(1), message)

    assert isinstance(request.rich_message, types.InputRichMessage)
    assert [type(block).__name__ for block in request.rich_message.blocks] == [
        "PageBlockHeading2", "PageBlockParagraph", "PageBlockMath",
        "PageBlockList", "PageBlockTable",
    ]
    parent_item = request.rich_message.blocks[3].items[0]
    assert type(parent_item).__name__ == "PageListItemBlocks"
    child_list = parent_item.blocks[1]
    assert type(child_list).__name__ == "PageBlockList"
    child_item = child_list.items[0]
    assert type(child_item).__name__ == "PageListItemBlocks"
    assert type(child_item.blocks[1]).__name__ == "PageBlockList"
    math_nodes = [node for node in _walk(request.rich_message) if isinstance(node, types.TextMath)]
    assert len(math_nodes) == 1 and math_nodes[0].source == "a^2+b^2=c^2"
    assert len(request._bytes()) > 0


def test_explicit_math_blocks_enforce_native_structural_limits():
    import pytest
    from telethon import types
    from plugins.platforms.telegram.mtproto_rich import send_request

    columns = [f"C{i}" for i in range(21)]
    table = "| " + " | ".join(columns) + " |\n| " + " | ".join(["---"] * 21) + " |"
    with pytest.raises(ValueError, match="20 columns"):
        send_request(types.PeerUser(1), "$x$\n\n" + table)

    nested = "\n".join("  " * depth + f"- Level {depth}" for depth in range(17))
    with pytest.raises(ValueError, match="16 nested levels"):
        send_request(types.PeerUser(1), nested + "\n\n$x$")

    many_items = "\n".join(f"- Item {index}" for index in range(500))
    with pytest.raises(ValueError, match="500 blocks"):
        send_request(types.PeerUser(1), many_items + "\n\n$x$")


def test_search_progress_card_builds_a_nonempty_markdown_rich_payload():
    """The Nov 16 progress-card storm (D050/D051) was 432 RICH_MESSAGE_CONTENT_REQUIRED
    failures on a 775-char search card. The client-side invariant: that card shape — headings,
    task list, measured-activity table, inline `/stop` code — must build a non-empty
    InputRichMessageMarkdown and a non-empty message field, or the server has nothing to render.
    """
    from telethon import types
    from plugins.platforms.telegram.mtproto_rich import send_request

    card = "\n".join([
        "## Search",
        "**Status: Running**",
        "",
        "**Current activity:** The agent turn started; waiting for its first tool result.",
        "",
        "---",
        "",
        "## Agent tasks",
        "",
        "- [x] **Completed** — Search the web for the upstream release notes",
        "- [ ] **In progress** — Read the gateway backend migration note",
        "- [ ] **Pending** — Compare the fork sync tip against upstream main",
        "- [ ] **Pending** — Draft the daily sync summary for the owner",
        "- [ ] **Pending** — Verify the wakeup load path through the real store after the persistence fix lands on main",
        "",
        "---",
        "",
        "## Measured activity",
        "| Measured activity | Count |",
        "|---|---:|",
        "| Successful web searches | 3 |",
        "| Unique result URLs | 11 |",
        "| Unique websites found | 6 |",
        "| Source pages read | 2 |",
        "| Unique websites read | 2 |",
        "",
        "---",
        "",
        "__To cancel this search session, send `/stop`.__",
    ])
    assert len(card) == 775  # the exact size of the payload the Nov 16 storm rejected
    request = send_request(types.PeerUser(1), card, rich_format="markdown")
    assert isinstance(request.rich_message, types.InputRichMessageMarkdown)
    assert request.rich_message.markdown.strip()
    assert request.message.strip()
    assert len(request._bytes()) > 0
