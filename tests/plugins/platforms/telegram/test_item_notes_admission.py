"""An oversized-file note never costs the message: the event the adapter dispatches (single file or
album) passes the real native admission, with the caption and every per-item note in its text.

Fork port: the note is the intake's "download deferred" line (one per
deferred attachment), not upstream's "too large" wording, and the event is
built by the real Telethon adapter through ``_on_new_message`` / ``_on_album``.
The admission half (``admit_message`` over a real runner) is unchanged.
"""

import weakref
from datetime import UTC, datetime
from pathlib import Path

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner
from gateway.run_runtime import initialize_gateway_runtime
from gateway.runtime_ownership import process_ownership
from gateway.session_authorities import active_authority
from gateway.session_ingress import admit_message
from gateway.session_ingress_context import native_callback, register_transport_home
from persistence_assembly import close_stores_under
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter
from tests.gateway.test_telegram_documents import (
    _make_album,
    _make_document,
    _make_message,
    _make_update,
    adapter_for,
)

TOO_BIG = 500 * 1024 * 1024


@pytest.fixture(autouse=True)
def _redirect_cache(tmp_path, monkeypatch):
    for attr in (
        "DOCUMENT_CACHE_DIR",
        "VIDEO_CACHE_DIR",
        "AUDIO_CACHE_DIR",
        "IMAGE_CACHE_DIR",
    ):
        monkeypatch.setattr(f"gateway.platforms.base.{attr}", tmp_path / attr.lower())


def _zip(caption=None, group=None):
    msg = _make_message(
        document=_make_document("report.zip", "application/zip", file_size=TOO_BIG),
        caption=caption,
        media_group_id=group,
    )
    # A real update always carries a date (the envelope stamps it) and no reply unless it is one.
    msg.date, msg.reply_to_message, msg.quote, msg.external_reply = (
        datetime.now(UTC),
        None,
        None,
        None,
    )
    return msg


async def _dispatched(monkeypatch, tmp_path, items):
    adapter, _source = adapter_for(monkeypatch, tmp_path)
    if len(items) == 1 and not getattr(items[0], "grouped_id", None):
        await adapter._on_new_message(_make_update(items[0]))
    else:
        await adapter._on_album(_make_album(items))
    adapter.handle_message.assert_awaited_once()
    return adapter.handle_message.await_args.args[0]


async def _admit(tmp_path, monkeypatch, event):
    root = tmp_path / ".hermes"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(root))
    config = GatewayConfig()
    config._runtime_profile_homes = (("default", root),)
    runner = GatewayRunner(config)
    process_ownership.reserve([root])
    try:
        await initialize_gateway_runtime(runner)
        register_transport_home(runner, None, root)
        transport = object.__new__(TelethonAdapter)
        runner.adapters = {Platform.TELEGRAM: transport}
        runner._is_user_authorized_for_source = lambda *a, **k: True
        event.source._transport_adapter_ref = weakref.ref(transport)
        with native_callback(runner, event, root, None):
            return await admit_message(active_authority(runner), event)
    finally:
        for authority in list(getattr(runner, "session_authorities", []) or []):
            close_stores_under(authority.persistence.scope.profile_dir)
        process_ownership.release(root)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "items",
    [
        lambda: [_zip("here it is")],
        lambda: [_zip("here it is", "mg"), _zip(None, "mg")],
    ],
    ids=["single", "album"],
)
async def test_oversized_file_message_passes_native_admission(
    tmp_path, monkeypatch, items
):
    built = items()
    event = await _dispatched(monkeypatch, tmp_path, built)
    # The caption is the turn's own first line; the intake note echoes it once
    # inside the first attachment's context line ("caption: here it is").
    assert event.text.split("\n", 1)[0] == "here it is", event.text
    assert event.text.count("caption: here it is") == 1, event.text
    assert event.text.count("download deferred") == len(built), event.text

    reply = await _admit(tmp_path, monkeypatch, event)

    assert not (reply and "refused" in reply), reply
