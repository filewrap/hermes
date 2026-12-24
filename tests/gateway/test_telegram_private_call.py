"""Private DM call bridge contracts: DH flow, signaling, PCM, rich groups.

No live call, no network, no ntgcalls/Telethon install needed: fakes stand
in for the binding, the assistant client and the TL constructors, matching
the real names/shapes the bridge drives. The real private-call test is the
owner's, on the host.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from plugins.platforms.telegram.live_voice import private_call
from plugins.platforms.telegram.live_voice.audio import CALL_FRAME_BYTES
from plugins.platforms.telegram.live_voice.private_call import (
    PrivateCallBridge, PrivateCallError, PrivateCallUnavailable,
    private_call_blocked_reason, start_private_call,
)
from plugins.platforms.telegram.telegram_rich_markdown import (
    rich_message_to_markdown,
)
from tests.waiting import async_wait_until

USER = 424242
G_B = b"\xaa" * 256
G_A = b"\xbb" * 256
G_A_HASH = b"\xcc" * 32


def _cls(name):
    """A fake TL/binding class with the real name, recording its fields."""
    def __init__(self, *args, **kwargs):
        self.args = args
        self.__dict__.update(kwargs)
    return type(name, (), {"__init__": __init__})


def _fake_tl():
    phone = SimpleNamespace(**{name: _cls(name) for name in (
        "RequestCallRequest", "ConfirmCallRequest",
        "SendSignalingDataRequest", "DiscardCallRequest")})
    return SimpleNamespace(
        functions=SimpleNamespace(
            messages=SimpleNamespace(
                GetDhConfigRequest=_cls("GetDhConfigRequest")),
            phone=phone),
        types=SimpleNamespace(**{name: _cls(name) for name in (
            "PhoneCallProtocol", "InputPhoneCall",
            "PhoneCallDiscardReasonHangup",
            "PhoneCallDiscardReasonMissed")}),
    )


def _fake_api():
    return SimpleNamespace(
        NTgCalls=_cls("NTgCalls"), DhConfig=_cls("DhConfig"),
        RTCServer=_cls("RTCServer"),
        MediaDescription=_cls("MediaDescription"),
        AudioDescription=_cls("AudioDescription"),
        MediaSource=SimpleNamespace(EXTERNAL="external"),
        StreamMode=SimpleNamespace(CAPTURE="capture", PLAYBACK="playback"),
        StreamDevice=SimpleNamespace(MICROPHONE="microphone"),
        FrameData=_cls("FrameData"),
    )


class FakeBinding:
    def __init__(self, order):
        self.order = order
        self.callbacks = {}
        self.frame_sent = asyncio.Event()
        self.stopped = []
        self.muted = []

    def on_frames(self, cb):
        self.callbacks["frames"] = cb

    def on_signaling_data(self, cb):
        self.callbacks["signaling"] = cb

    def on_connection_change(self, cb):
        self.callbacks["connection"] = cb

    async def create_p2p_call(self, user_id):
        self.order.append(("create_p2p_call", user_id))

    async def set_stream_sources(self, user_id, mode, description):
        self.order.append(("set_stream_sources", mode, description))

    async def init_exchange(self, user_id, dh_config, g_a_hash):
        self.order.append(("init_exchange", dh_config, g_a_hash))
        return G_A_HASH

    def get_protocol(self):
        return SimpleNamespace(min_layer=65, max_layer=92, udp_p2p=True,
                               udp_reflector=True,
                               library_versions=["2.7.7"])

    async def exchange_keys(self, user_id, g_a_or_b, fingerprint):
        self.order.append(("exchange_keys", g_a_or_b, fingerprint))
        return SimpleNamespace(g_a_or_b=G_A, key_fingerprint=987654321)

    async def connect_p2p(self, user_id, servers, versions, p2p_allowed,
                          custom=None):
        self.order.append(("connect_p2p", servers, versions, p2p_allowed,
                           custom))

    async def send_signaling_data(self, user_id, data):
        self.order.append(("send_signaling_data", user_id, data))

    async def send_external_frame(self, user_id, device, data, frame_data):
        self.order.append(("send_external_frame", device, data))
        self.frame_sent.set()

    async def mute(self, user_id):
        self.muted.append(True)

    async def unmute(self, user_id):
        self.muted.append(False)

    async def stop(self, user_id):
        self.order.append(("binding_stop", user_id))
        self.stopped.append(user_id)


class FakeClient:
    """Assistant Telethon client stand-in, dispatching on request type name."""

    def __init__(self, order):
        self.order = order
        self.requests = []
        self.requested = asyncio.Event()
        self.signaling_sent = asyncio.Event()
        self.handlers = []

    async def get_input_entity(self, user_id):
        return SimpleNamespace(user_id=user_id)

    def add_event_handler(self, handler, _event):
        self.handlers.append(handler)

    def remove_event_handler(self, handler):
        self.handlers.remove(handler)

    async def __call__(self, request):
        kind = type(request).__name__
        self.requests.append(request)
        self.order.append((kind, request))
        if kind == "GetDhConfigRequest":
            dh = _cls("DhConfig")()
            dh.g, dh.p, dh.random = 3, b"\x01" * 256, b"\x02" * 256
            return dh
        if kind == "RequestCallRequest":
            self.requested.set()
            return SimpleNamespace(phone_call=SimpleNamespace(
                id=111, access_hash=222))
        if kind == "ConfirmCallRequest":
            webrtc = _cls("PhoneConnectionWebrtc")()
            webrtc.__dict__.update(
                id=1, ip="203.0.113.1", ipv6="::1", port=443,
                username="u", password="p", turn=True, stun=True)
            plain = _cls("PhoneConnection")()
            plain.__dict__.update(
                id=2, ip="203.0.113.2", ipv6="", port=80,
                tcp=False, peer_tag=b"\x00" * 16)
            return SimpleNamespace(phone_call=SimpleNamespace(
                id=111, access_hash=222, connections=[webrtc, plain],
                p2p_allowed=True,
                protocol=SimpleNamespace(library_versions=["2.7.7"]),
                custom_parameters=SimpleNamespace(data="{}")))
        if kind == "SendSignalingDataRequest":
            self.signaling_sent.set()
        return SimpleNamespace()


def _update(name, **fields):
    obj = _cls(name)()
    obj.__dict__.update(fields)
    return obj


def _accepted():
    call = _update("PhoneCallAccepted", participant_id=USER,
                   id=111, access_hash=222, g_b=G_B)
    return _update("UpdatePhoneCall", phone_call=call)


@pytest.fixture
def fakes(monkeypatch):
    order = []
    binding = FakeBinding(order)
    client = FakeClient(order)
    monkeypatch.setattr(private_call, "_load_telethon", _fake_tl)
    # The fake client has add_event_handler; keep Raw registration offline.
    def register(self):
        self._raw_handler = self.handle_update
        self._client.handlers.append(self.handle_update)

    monkeypatch.setattr(PrivateCallBridge, "_register_raw_handler", register)
    return SimpleNamespace(order=order, binding=binding, client=client,
                           api=_fake_api())


def test_private_call_dh_flow_signaling_and_pcm(fakes, caplog):
    recorded, disconnects = [], []
    played = [b"\x01\x00" * (CALL_FRAME_BYTES // 2)]

    async def run():
        bridge = PrivateCallBridge(
            fakes.client, recorded.append,
            lambda n: played.pop(0) if played else b"",
            lambda: disconnects.append(True),
            binding=fakes.binding, api=fakes.api)
        with caplog.at_level(logging.INFO):
            start = asyncio.create_task(bridge.start(USER))
            await asyncio.wait_for(fakes.client.requested.wait(), 5)
            await bridge.handle_update(_accepted())
            await asyncio.wait_for(start, 5)
            assert bridge.connected and bridge.chat_id == USER

            # Signaling out: binding callback -> phone.sendSignalingData.
            fakes.binding.callbacks["signaling"](USER, b"out-sig")
            await asyncio.wait_for(fakes.client.signaling_sent.wait(), 5)
            # Signaling in: update -> binding.send_signaling_data.
            await bridge.handle_update(_update(
                "UpdatePhoneCallSignalingData",
                phone_call_id=111, data=b"in-sig"))
            # A signaling update for another call is ignored.
            await bridge.handle_update(_update(
                "UpdatePhoneCallSignalingData",
                phone_call_id=999, data=b"stray"))

            # PCM in: PLAYBACK frames forwarded, CAPTURE loopback dropped.
            frames = fakes.binding.callbacks["frames"]
            frames(USER, "playback", "microphone",
                   [SimpleNamespace(data=b"\x02\x00" * 960)])
            frames(USER, "capture", "microphone",
                   [SimpleNamespace(data=b"\x03\x00" * 960)])
            frames(999, "playback", "microphone",
                   [SimpleNamespace(data=b"\x04\x00" * 960)])
            assert recorded == [b"\x02\x00" * 960]

            # PCM out: the pump pulls on_played and sends one frame.
            await asyncio.wait_for(fakes.binding.frame_sent.wait(), 5)

            await bridge.mute()
            await bridge.unmute()
            assert fakes.binding.muted == [True, False]
            await bridge.stop()
            await bridge.stop()  # idempotent
        return bridge

    asyncio.run(run())

    names = [entry[0] for entry in fakes.order]
    assert names[:8] == [
        "GetDhConfigRequest", "create_p2p_call", "set_stream_sources",
        "init_exchange", "RequestCallRequest", "exchange_keys",
        "ConfirmCallRequest", "connect_p2p"]
    by_name = {}
    for entry in fakes.order:
        by_name.setdefault(entry[0], []).append(entry)
    # DH config handed to the binding, no g_a_hash on the outgoing side.
    dh_config = by_name["init_exchange"][0][1]
    assert dh_config.args == (3, b"\x01" * 256, b"\x02" * 256)
    assert by_name["init_exchange"][0][2] is None
    # requestCall carries the hash + binding protocol, audio only.
    request = by_name["RequestCallRequest"][0][1]
    assert request.g_a_hash == G_A_HASH and request.video is False
    assert request.protocol.library_versions == ["2.7.7"]
    assert request.protocol.udp_p2p is True
    # exchange_keys gets the peer g_b; confirmCall the derived g_a/fingerprint.
    assert by_name["exchange_keys"][0][1:] == (G_B, 0)
    confirm = by_name["ConfirmCallRequest"][0][1]
    assert confirm.g_a == G_A and confirm.key_fingerprint == 987654321
    assert (confirm.peer.id, confirm.peer.access_hash) == (111, 222)
    # connect_p2p gets both server shapes, versions, p2p flag, custom params.
    _, servers, versions, p2p_allowed, custom = by_name["connect_p2p"][0]
    assert versions == ["2.7.7"] and p2p_allowed is True and custom == "{}"
    assert servers[0].args[:4] == (1, "203.0.113.1", "::1", 443)
    assert servers[0].args[4:8] == ("u", "p", True, True)
    assert servers[1].args[4:8] == (None, None, True, False)
    # CAPTURE sources before ringing, PLAYBACK after connect_p2p.
    modes = [e[1] for e in by_name["set_stream_sources"]]
    assert modes == ["capture", "playback"]
    mic = by_name["set_stream_sources"][0][2].microphone
    assert mic.media_source == "external"
    assert mic.sample_rate == 48000 and mic.channel_count == 2
    # Signaling relayed both ways, stray call ignored.
    sent = [r for r in fakes.client.requests
            if type(r).__name__ == "SendSignalingDataRequest"]
    assert [r.data for r in sent] == [b"out-sig"]
    assert by_name["send_signaling_data"] == [
        ("send_signaling_data", USER, b"in-sig")]
    # Playout frame went out on the microphone device at full frame size.
    sent_frame = by_name["send_external_frame"][0]
    assert sent_frame[1] == "microphone"
    assert len(sent_frame[2]) == CALL_FRAME_BYTES
    # Stop discards (hangup) and stops the binding exactly once.
    discards = [r for r in fakes.client.requests
                if type(r).__name__ == "DiscardCallRequest"]
    assert len(discards) == 1
    assert type(discards[0].reason).__name__ == "PhoneCallDiscardReasonHangup"
    assert fakes.binding.stopped == [USER]
    assert disconnects == []
    # Secrets never reach the log.
    assert G_B.hex() not in caplog.text and repr(G_A) not in caplog.text
    assert "out-sig" not in caplog.text and "in-sig" not in caplog.text


def test_private_call_discarded_before_answer(fakes):
    disconnects = []

    async def run():
        bridge = PrivateCallBridge(
            fakes.client, lambda pcm: None, lambda n: b"",
            lambda: disconnects.append(True),
            binding=fakes.binding, api=fakes.api)
        start = asyncio.create_task(bridge.start(USER))
        await asyncio.wait_for(fakes.client.requested.wait(), 5)
        await bridge.handle_update(_update(
            "UpdatePhoneCall",
            phone_call=_update("PhoneCallDiscarded", id=111)))
        with pytest.raises(PrivateCallError, match="discarded"):
            await asyncio.wait_for(start, 5)
        assert bridge.user_id is None and not bridge.connected

    asyncio.run(run())
    # Peer already discarded: no discard request of our own, binding stopped,
    # and on_disconnect stays silent (the call never connected).
    assert not [r for r in fakes.client.requests
                if type(r).__name__ == "DiscardCallRequest"]
    assert fakes.binding.stopped == [USER]
    assert disconnects == []


def test_private_call_unanswered_times_out_and_discards(fakes):
    async def run():
        bridge = PrivateCallBridge(
            fakes.client, lambda pcm: None, lambda n: b"",
            binding=fakes.binding, api=fakes.api, answer_timeout=0.05)
        with pytest.raises(PrivateCallError, match="not answered"):
            await bridge.start(USER)

    asyncio.run(run())
    discards = [r for r in fakes.client.requests
                if type(r).__name__ == "DiscardCallRequest"]
    assert len(discards) == 1
    assert type(discards[0].reason).__name__ == "PhoneCallDiscardReasonMissed"
    assert fakes.binding.stopped == [USER]


def test_private_call_peer_hangup_notifies_disconnect_once(fakes):
    disconnects = []

    async def run():
        task = asyncio.create_task(start_private_call(
            fakes.client, USER, lambda pcm: None, lambda n: b"",
            lambda: disconnects.append(True),
            binding=fakes.binding, api=fakes.api))
        await asyncio.wait_for(fakes.client.requested.wait(), 5)
        handler = fakes.client.handlers[0]
        await handler(_accepted())
        bridge = await asyncio.wait_for(task, 5)
        discarded = _update(
            "UpdatePhoneCall",
            phone_call=_update("PhoneCallDiscarded", id=111))
        await handler(discarded)
        await handler(discarded)
        await async_wait_until(lambda: bridge.user_id is None,
                               what="bridge teardown after peer hangup")
        assert not bridge.connected

    asyncio.run(run())
    assert disconnects == [True]
    assert fakes.binding.stopped == [USER]


def test_private_call_unavailable_is_plain(monkeypatch):
    def missing():
        raise PrivateCallUnavailable("ntgcalls is not installed (fake)")

    monkeypatch.setattr(private_call, "_load_api", missing)
    assert "not installed" in private_call_blocked_reason()

    client = FakeClient([])
    bridge = PrivateCallBridge(client, lambda pcm: None, lambda n: b"")
    with pytest.raises(PrivateCallUnavailable, match="not installed"):
        asyncio.run(bridge.start(USER))
    assert client.requests == []  # nothing was attempted on the client


def test_private_call_binding_missing_methods_is_unavailable(fakes):
    class ThinBinding:
        def on_frames(self, cb):
            pass

    bridge = PrivateCallBridge(
        fakes.client, lambda pcm: None, lambda n: b"",
        binding=ThinBinding(), api=fakes.api)
    with pytest.raises(PrivateCallUnavailable, match="Missing binding methods"):
        asyncio.run(bridge.start(USER))
    assert fakes.client.requests == []


# --- rich markdown: pageBlockGroup ------------------------------------------

def _text(value):
    return _update("TextPlain", text=value)


def _paragraph(value):
    return _update("PageBlockParagraph", text=_text(value))


def test_rich_group_renders_children_ignoring_no_animate():
    group = _update("PageBlockGroup", no_animate=True, blocks=[
        _paragraph("first"),
        _update("PageBlockGroup", no_animate=False,
                blocks=[_paragraph("nested")]),
        _paragraph("last"),
    ])
    rich = SimpleNamespace(blocks=[_paragraph("before"), group])
    assert rich_message_to_markdown(rich) == "before\n\nfirst\n\nnested\n\nlast"


def test_rich_empty_group_renders_nothing():
    rich = SimpleNamespace(blocks=[
        _update("PageBlockGroup", no_animate=True, blocks=[]),
        _paragraph("only"),
    ])
    assert rich_message_to_markdown(rich) == "only"
