"""Regression tests: MEDIA tag formatting variants that previously broke delivery.

Covers the two follow-up fixes layered on top of the salvaged contributor PRs:

1. Sentence-final punctuation — ``MEDIA:/x/data.csv.`` at the end of a
   sentence must extract ``data.csv`` (the trailing ``.`` is a boundary, not
   part of the path), while multi-part extensions (``archive.tar.gz``)
   remain intact.

2. Inline-code-wrapped tags — a whole ``MEDIA:`` tag inside inline backticks
   (`` `MEDIA:/path.csv` ``) is a real delivery directive when the path
   validates on disk; prose examples with non-existent paths stay masked
   (#35695), and fenced code blocks are always masked.
"""

import os

import pytest

from gateway.platforms.base import BasePlatformAdapter


@pytest.fixture()
def real_file(tmp_path):
    p = tmp_path / "data.csv"
    p.write_text("x,y\n1,2\n")
    return str(p)


@pytest.fixture()
def real_targz(tmp_path):
    p = tmp_path / "archive.tar.gz"
    p.write_bytes(b"\x1f\x8b")
    return str(p)


class TestTrailingPunctuation:


    def test_multipart_extension_not_truncated(self, real_targz):
        media, _ = BasePlatformAdapter.extract_media(f"MEDIA:{real_targz}")
        assert [p for p, _ in media] == [real_targz]


class TestInlineCodeWrappedTags:
    def test_real_path_in_inline_code_delivers(self, real_file):
        media, cleaned = BasePlatformAdapter.extract_media(
            f"Here is your file `MEDIA:{real_file}`"
        )
        assert [p for p, _ in media] == [real_file]
        assert "MEDIA:" not in cleaned


class TestEmphasisAndDedupeIntegration:
    """End-to-end matrix over the salvaged contributor fixes."""

    def test_bold_wrapped_tag_delivers(self, real_file):
        media, cleaned = BasePlatformAdapter.extract_media(f"**MEDIA:{real_file}**")
        assert [p for p, _ in media] == [real_file]
        assert "MEDIA:" not in cleaned

    def test_two_tags_one_line_both_deliver(self, tmp_path):
        a = tmp_path / "a.csv"
        b = tmp_path / "b.csv"
        a.write_text("1")
        b.write_text("2")
        media, _ = BasePlatformAdapter.extract_media(f"MEDIA:{a} MEDIA:{b}")
        assert [p for p, _ in media] == [str(a), str(b)]


class TestMediaTagInsideCopyButton:
    """A MEDIA: tag wrapped in a rich <tg-button> must deliver the file and leave
    no literal tag text behind. The anchored tag regex matches only the attribute
    copy (its terminator is ``"``); the label copy ends at the ``<`` of the closing
    tag, which is deliberately not a path terminator, so without the button pass
    the label leaked into the chat as literal ``MEDIA:...`` text."""

    @pytest.fixture()
    def real_png(self, tmp_path):
        p = tmp_path / "isha-avatar.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n")
        return str(p)

    def test_copy_button_full_tag_delivers_and_removes_button(self, real_png):
        text = (
            f'<tg-button type="copy_text" text="MEDIA:{real_png}">'
            f"MEDIA:{real_png}</tg-button>"
        )
        media, cleaned = BasePlatformAdapter.extract_media(text)
        assert [p for p, _ in media] == [real_png]
        assert "MEDIA:" not in cleaned
        assert "<tg-button" not in cleaned

    def test_copy_button_attribute_only_tag_delivers(self, real_png):
        text = (
            f'<tg-button type="copy_text" text="MEDIA:{real_png}">'
            "Avatar photo</tg-button>"
        )
        media, cleaned = BasePlatformAdapter.extract_media(text)
        assert [p for p, _ in media] == [real_png]
        assert "MEDIA:" not in cleaned
        assert "<tg-button" not in cleaned

    def test_button_tag_removed_from_surrounding_text(self, real_png):
        text = (
            "<p>Here is your avatar:</p>"
            f'<tg-button type="copy_text" text="MEDIA:{real_png}">MEDIA:{real_png}</tg-button>'
            "<p>Let me know what you think.</p>"
        )
        media, cleaned = BasePlatformAdapter.extract_media(text)
        assert [p for p, _ in media] == [real_png]
        assert "MEDIA:" not in cleaned
        assert "Here is your avatar:" in cleaned
        assert "Let me know what you think." in cleaned

    def test_plain_button_without_media_tag_is_untouched(self):
        text = '<tg-button type="url" url="https://example.com">Visit</tg-button>'
        media, cleaned = BasePlatformAdapter.extract_media(text)
        assert media == []
        assert cleaned == text

    def test_display_strip_removes_button_tag_too(self, real_png):
        text = (
            f'<tg-button type="copy_text" text="MEDIA:{real_png}">'
            f"MEDIA:{real_png}</tg-button>"
        )
        stripped = BasePlatformAdapter.strip_media_directives_for_display(text)
        assert "MEDIA:" not in stripped
        assert "<tg-button" not in stripped


class TestMediaTagInsideRichParagraph:
    """A MEDIA tag on its own line inside a rich message sits in a ``<p>`` block,
    so the character after the path is the ``<`` of ``</p>`` — and the tag was
    neither delivered nor stripped, leaking the raw host path into the chat
    (live 2026-12-01: the NodeSeek screenshot ``ns_img.png``). A closing tag
    ``</`` terminates the path; a bare ``<`` still does not."""

    @pytest.fixture()
    def real_png(self, tmp_path):
        p = tmp_path / "ns_img.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n")
        return str(p)

    @pytest.fixture()
    def real_caddyfile(self, tmp_path):
        p = tmp_path / "Caddyfile"
        p.write_text("example.com {\n}\n")
        return str(p)

    def test_rich_paragraph_media_tag_delivers_and_cleans(self, real_png):
        text = f"<p>MEDIA:{real_png}</p>"
        media, cleaned = BasePlatformAdapter.extract_media(text)
        assert [p for p, _ in media] == [real_png]
        assert "MEDIA:" not in cleaned

    def test_rich_paragraph_with_footer_like_the_live_message(self, real_png):
        text = (
            "<p>Summary of the NodeSeek post.</p>"
            f"<p>MEDIA:{real_png}</p>"
            "<p>claude-opus-5-5 · 7% · ~</p>"
        )
        media, cleaned = BasePlatformAdapter.extract_media(text)
        assert [p for p, _ in media] == [real_png]
        assert "MEDIA:" not in cleaned
        assert "claude-opus-5-5" in cleaned

    def test_extensionless_tag_inside_rich_paragraph_delivers(self, real_caddyfile):
        text = f"<p>MEDIA:{real_caddyfile}</p>"
        media, cleaned = BasePlatformAdapter.extract_media(text)
        assert [p for p, _ in media] == [real_caddyfile]
        assert "MEDIA:" not in cleaned

    def test_closing_tag_does_not_absorb_a_glued_fake_extension(self, real_png):
        """``/a.pngfoo`` is not a deliverable file: it must stay visible, and the
        real tag after it must still deliver — the path must never absorb
        through ``</p>`` into the next tag (#68773)."""
        text = f"<p>MEDIA:/a.pngfoo</p><p>MEDIA:{real_png}</p>"
        media, cleaned = BasePlatformAdapter.extract_media(text)
        assert [p for p, _ in media] == [real_png]
        assert "MEDIA:/a.pngfoo" in cleaned

    def test_eos_sentinel_still_not_a_terminator(self):
        from gateway.platforms.base import MEDIA_TAG_CLEANUP_RE

        assert MEDIA_TAG_CLEANUP_RE.search("MEDIA:/x.png<|eos|>") is None

    def test_opening_tag_still_not_a_terminator(self):
        from gateway.platforms.base import MEDIA_TAG_CLEANUP_RE

        assert MEDIA_TAG_CLEANUP_RE.search("MEDIA:/x.png<b>bold</b>") is None

    def test_display_strip_removes_rich_paragraph_tag(self, real_png):
        text = f"<p>Summary.</p><p>MEDIA:{real_png}</p>"
        stripped = BasePlatformAdapter.strip_media_directives_for_display(text)
        assert "MEDIA:" not in stripped


@pytest.mark.parametrize("text, shown", [
    ("Here is the deck: **[Open HTML](MEDIA:/tmp/deck.html)**", "Here is the deck: **Open HTML**"),
    ('- [Archive](MEDIA:/tmp/a.zip "the zip")\n- ![Render](MEDIA:/tmp/r.png)\ndone', "- Archive\n- \ndone"),
    ("[docs](https://example.com) MEDIA:/tmp/a.pdf", "[docs](https://example.com)"),
])
def test_tag_written_as_a_link_target_leaves_its_label_not_an_empty_link(text, shown):
    """``[label](MEDIA:/path)`` delivers the file and never leaves ``[label]()`` in the message (#178787)."""
    media, cleaned = BasePlatformAdapter.extract_media(text)
    assert media
    assert cleaned == shown
    assert BasePlatformAdapter.strip_media_directives_for_display(text).strip() == shown
