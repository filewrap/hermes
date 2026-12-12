"""Album batching preserves per-attachment text-inlining semantics at admission.

Fork port: the upstream adapter's ``_merge_into_pending`` is gone with the upstream library
adapter, but the merge itself lives on in
``plugins.platforms.telegram.telegram_batching.merge_batched_event`` (it
currently has no production callers — the Telethon adapter delivers albums
whole via ``_on_album`` — so these tests drive it directly as a unit, with
the base ``_merge_caption`` and a single-route key).
"""

import pytest

from gateway.platforms.base import BasePlatformAdapter
from gateway.platforms.event import MessageEvent
from gateway.session_envelope import _media_clause
from plugins.platforms.telegram.telegram_batching import merge_batched_event

_MERGE_KWARGS = {
    "merge_caption": BasePlatformAdapter._merge_caption,
    "route_key": lambda event: "s1",
    "reroute": lambda event: None,
}


def _merge(pending, event):
    merge_batched_event(pending, "album", event, **_MERGE_KWARGS)


def test_six_document_album_passes_native_media_validation(tmp_path):
    pending = {}
    for index in range(6):
        event = MessageEvent(
            text="",
            media_urls=[str(tmp_path / f"invoice-{index}.pdf")],
            media_types=["application/pdf"],
            media_text_inlined=[False],
        )
        _merge(pending, event)
    album = pending["album"]
    assert _media_clause(album) is None
    assert album.media_text_inlined == [False] * 6
    assert album.media_urls == [
        str(tmp_path / f"invoice-{index}.pdf") for index in range(6)
    ]


@pytest.mark.parametrize(
    "flags",
    [([], [True]), ([False], []), ([True], [False]), ([False], [True]), ([], [])],
)
def test_album_preserves_legacy_and_explicit_inlining_flags(flags, tmp_path):
    pending = {}
    for index, inlined in enumerate(flags):
        event = MessageEvent(
            text=f"caption-{index}",
            media_urls=[str(tmp_path / f"file-{index}")],
            media_types=["text/plain"],
            media_text_inlined=inlined,
            media_filenames=[f"file-{index}"],
        )
        _merge(pending, event)
    album = pending["album"]
    assert _media_clause(album) is None
    assert album.media_text_inlined == [
        value for flag in flags for value in (flag or [None])
    ]
    assert album.media_filenames == ["file-0", "file-1"]
    assert album.text == "caption-0\n\ncaption-1"


def test_zip_and_two_inlined_markdown_documents_keep_their_flags(tmp_path):
    pending = {}
    names = ["archive.zip", "first.md", "second.md"]
    paths = [str(tmp_path / name) for name in names]
    types = ["application/zip", "text/markdown", "text/markdown"]
    for path, name, mime, inlined in zip(paths, names, types, [False, True, True]):
        event = MessageEvent(
            text="",
            media_urls=[path],
            media_types=[mime],
            media_filenames=[name],
            media_text_inlined=[inlined],
        )
        _merge(pending, event)
    album = pending["album"]
    assert _media_clause(album) is None
    assert album.media_urls == paths
    assert album.media_types == types
    assert album.media_filenames == names
    assert album.media_text_inlined == [False, True, True]
