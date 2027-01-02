"""Behaviour contracts for plugins/platforms/telegram/rich_media_embed.py.

A MEDIA photo tag inside a rich reply embeds as an ``<img>`` block in the
same message instead of travelling as a separate photo message. No caption is
involved: the photo is a block, not a captioned attachment.
"""

from pathlib import Path

import pytest

from plugins.platforms.telegram.rich_media_embed import (
    rewrite_media_tags_to_rich_images,
    rich_image_refs,
    should_embed_rich_media,
    strip_rich_image_tags,
)


@pytest.fixture()
def real_png(tmp_path):
    p = tmp_path / "ns_img.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n")
    return str(p)


@pytest.fixture()
def real_mp4(tmp_path):
    p = tmp_path / "clip.mp4"
    p.write_bytes(b"\x00\x00\x00\x18ftyp")
    return str(p)


@pytest.fixture()
def real_gif(tmp_path):
    p = tmp_path / "anim.gif"
    p.write_bytes(b"GIF89a")
    return str(p)


def _resolved(path):
    return str(Path(path).resolve())


class TestRewriteMediaTagsToRichImages:
    def test_rich_paragraph_tag_becomes_img_block_in_place(self, real_png):
        response = (f"<p>NodeSeek summary.</p><p>MEDIA:{real_png}</p>"
                    "<p>claude-opus-5-5 · 7% · ~</p>")
        rewritten, bindings = rewrite_media_tags_to_rich_images(response)
        assert "MEDIA:" not in rewritten
        assert "<img src=\"tg://photo?id=1\">" in rewritten
        assert rewritten.index("<img") > rewritten.index("NodeSeek summary")
        assert rewritten.index("<img") < rewritten.index("claude-opus")
        assert bindings == [{"id": "1",
                             "media": {"type": "photo", "media": _resolved(real_png)}}]

    def test_mid_paragraph_tag_becomes_own_line_img(self, real_png):
        response = f"<p>Here is the chart MEDIA:{real_png} as requested.</p>"
        rewritten, bindings = rewrite_media_tags_to_rich_images(response)
        assert "MEDIA:" not in rewritten
        assert "\n<img src=\"tg://photo?id=1\">\n" in rewritten
        assert len(bindings) == 1

    def test_two_photos_get_two_ids(self, real_png, tmp_path):
        second = tmp_path / "other.png"
        second.write_bytes(b"\x89PNG\r\n\x1a\n")
        response = f"<p>MEDIA:{real_png}</p><p>MEDIA:{second}</p>"
        rewritten, bindings = rewrite_media_tags_to_rich_images(response)
        assert "<img src=\"tg://photo?id=1\">" in rewritten
        assert "<img src=\"tg://photo?id=2\">" in rewritten
        assert [b["id"] for b in bindings] == ["1", "2"]

    def test_duplicate_path_embeds_once_and_drops_the_repeat(self, real_png):
        response = f"<p>MEDIA:{real_png}</p><p>MEDIA:{real_png}</p>"
        rewritten, bindings = rewrite_media_tags_to_rich_images(response)
        assert rewritten.count("<img") == 1
        assert "MEDIA:" not in rewritten
        assert len(bindings) == 1

    def test_missing_file_tag_is_left_for_the_normal_path(self):
        response = "<p>MEDIA:/nonexistent/nope.png</p>"
        rewritten, bindings = rewrite_media_tags_to_rich_images(response)
        assert rewritten == response
        assert bindings == []

    def test_video_tag_is_left_for_the_separate_delivery(self, real_mp4):
        response = f"<p>MEDIA:{real_mp4}</p>"
        rewritten, bindings = rewrite_media_tags_to_rich_images(response)
        assert rewritten == response
        assert bindings == []

    def test_gif_tag_is_left_for_the_animation_path(self, real_gif):
        response = f"<p>MEDIA:{real_gif}</p>"
        rewritten, bindings = rewrite_media_tags_to_rich_images(response)
        assert rewritten == response
        assert bindings == []

    def test_button_wrapped_tag_stays_on_the_button_path(self, real_png):
        response = (f"<tg-button text=\"MEDIA:{real_png}\">MEDIA:{real_png}</tg-button>")
        rewritten, bindings = rewrite_media_tags_to_rich_images(response)
        assert rewritten == response
        assert bindings == []

    def test_no_media_tag_is_a_no_op(self):
        response = "<p>Just text.</p>"
        assert rewrite_media_tags_to_rich_images(response) == (response, [])


class TestShouldEmbedRichMedia:
    def test_rich_html_final_embeds(self, real_png):
        assert should_embed_rich_media(
            f"<p>Summary.</p><p>MEDIA:{real_png}</p>",
            is_ephemeral_response=False, is_edit_correction=False)

    def test_plain_text_final_does_not_embed(self, real_png):
        assert not should_embed_rich_media(
            f"Summary.\nMEDIA:{real_png}",
            is_ephemeral_response=False, is_edit_correction=False)

    def test_as_document_final_does_not_embed(self, real_png):
        assert not should_embed_rich_media(
            f"<p>Summary.</p><p>MEDIA:{real_png}</p>[[as_document]]",
            is_ephemeral_response=False, is_edit_correction=False)

    def test_ephemeral_final_does_not_embed(self, real_png):
        assert not should_embed_rich_media(
            f"<p>Summary.</p><p>MEDIA:{real_png}</p>",
            is_ephemeral_response=True, is_edit_correction=False)

    def test_edit_correction_final_does_not_embed(self, real_png):
        assert not should_embed_rich_media(
            f"<p>Summary.</p><p>MEDIA:{real_png}</p>",
            is_ephemeral_response=False, is_edit_correction=True)


class TestRichImageRefs:
    def test_refs_and_strip(self):
        text = "<p>Hi.</p><img src=\"tg://photo?id=1\"><p>Bye.</p>"
        assert rich_image_refs(text) == ["1"]
        stripped = strip_rich_image_tags(text)
        assert "<img" not in stripped
        assert "Hi." in stripped and "Bye." in stripped

    def test_no_refs(self):
        assert rich_image_refs("<p>No media here.</p>") == []
