"""Private (1:1 DM) call bridge over the ntgcalls Python binding directly.

Unlike ``vc_bridge`` (group calls via py-tgcalls), a private call is driven
here against the raw ``ntgcalls`` binding plus Telethon MTProto requests on
the assistant user-account client:

    messages.getDhConfig -> ntgcalls init_exchange -> phone.requestCall
    -> (updatePhoneCall / phoneCallAccepted) -> ntgcalls exchange_keys
    -> phone.confirmCall -> ntgcalls connect_p2p
    -> signaling relayed both ways (on_signaling_data callback out,
       updatePhoneCallSignalingData in via send_signaling_data)

Raw PCM shape matches the group bridge exactly -- 48 kHz stereo s16le in
10 ms frames, ``on_recorded(bytes)`` in, ``on_played(frame_bytes) -> bytes``
pulled by a paced pump, ``on_disconnect()`` once -- so the Gemini path in
the manager can reuse either bridge unchanged.

Owner-only is enforced by the CALLER (manager/tool/slash layer): this module
places a call to whatever user id it is handed and performs no allowlist
check of its own. Outgoing calls only; answering an incoming private call
is not implemented here.

Binding surface used (verified against the pytgcalls consumer source and
the ntgcalls C++ header, which the Python binding mirrors): ``NTgCalls()``
with async ``create_p2p_call`` / ``init_exchange`` / ``exchange_keys`` /
``connect_p2p`` / ``set_stream_sources`` / ``send_external_frame`` /
``send_signaling_data`` / ``mute`` / ``unmute`` / ``stop``, sync
``get_protocol()``, and callbacks ``on_frames`` / ``on_signaling_data`` /
``on_connection_change``; types ``DhConfig``, ``RTCServer``,
``MediaDescription``, ``AudioDescription``, ``MediaSource``, ``StreamMode``,
``StreamDevice``, ``FrameData``. Two signature differences between the
ntgcalls 2.x line Hermes pins and 3.x are adapted at runtime
(``connect_p2p`` custom-parameters argument, ``AudioDescription``
keep_open); anything else missing raises :class:`PrivateCallUnavailable`
with a plain message instead of guessing. NOT live-proven: no real private
call has been placed through this code yet.

DH values, g_a/g_b, key fingerprints and signaling payloads are secrets:
they are never logged, only lengths/counts and call state.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import secrets
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from .audio import CALL_CHANNELS, CALL_FRAME_BYTES, CALL_RATE, FRAME_MS

log = logging.getLogger(__name__)

RecordedHandler = Callable[[bytes], None]
PlayedHandler = Callable[[int], bytes]

_REQUIRED_TYPES = (
    "NTgCalls", "DhConfig", "RTCServer", "MediaDescription",
    "AudioDescription", "MediaSource", "StreamMode", "StreamDevice",
    "FrameData",
)
_REQUIRED_METHODS = (
    "create_p2p_call", "init_exchange", "exchange_keys", "connect_p2p",
    "set_stream_sources", "send_external_frame", "send_signaling_data",
    "stop", "get_protocol", "on_frames", "on_signaling_data",
)

_UNAVAILABLE = (
    "ntgcalls private-call binding is not available on this host. "
    "Install the voice-live extra (and libpulse on the host), "
    "then restart Hermes."
)


class PrivateCallUnavailable(RuntimeError):
    """ntgcalls (or its private-call surface) is not usable here."""


class PrivateCallError(RuntimeError):
    """The private call could not be established or was refused."""


def _load_api() -> SimpleNamespace:
    try:
        import ntgcalls
    except ImportError as exc:
        raise PrivateCallUnavailable(_UNAVAILABLE) from exc
    missing = [name for name in _REQUIRED_TYPES if not hasattr(ntgcalls, name)]
    if missing:
        raise PrivateCallUnavailable(
            f"{_UNAVAILABLE} Missing binding names: {', '.join(missing)}.")
    return SimpleNamespace(**{name: getattr(ntgcalls, name)
                              for name in _REQUIRED_TYPES})


def _load_telethon() -> SimpleNamespace:
    try:
        from telethon import functions, types
    except ImportError as exc:
        raise PrivateCallUnavailable(
            "Telethon is not installed; private calls need the assistant "
            "user-account client.") from exc
    return SimpleNamespace(functions=functions, types=types)


def private_call_blocked_reason() -> str | None:
    """None when the ntgcalls private-call surface imports; else the reason."""
    try:
        api = _load_api()
        _check_binding(api.NTgCalls())
    except PrivateCallUnavailable as exc:
        return str(exc)
    except Exception as exc:  # health: allow BLE001 -- status probe only
        return f"{_UNAVAILABLE} ({type(exc).__name__}: {exc})"
    return None


def _check_binding(binding: Any) -> None:
    missing = [name for name in _REQUIRED_METHODS
               if not callable(getattr(binding, name, None))]
    if missing:
        raise PrivateCallUnavailable(
            f"{_UNAVAILABLE} Missing binding methods: {', '.join(missing)}.")


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _kind(obj: Any) -> str:
    return type(obj).__name__


class PrivateCallBridge:
    """Place one outgoing private call and move 10 ms PCM frames both ways.

    ``client`` is the assistant Telethon client (already connected and
    authorized). The caller owns authorization: only ever pass the owner's
    user id. ``binding``/``api`` exist so tests can inject fakes; production
    leaves them None and the real ntgcalls binding is loaded lazily.
    """

    def __init__(
        self,
        client: Any,
        on_recorded: RecordedHandler,
        on_played: PlayedHandler,
        on_disconnect: Callable[[], None] | None = None,
        *,
        binding: Any = None,
        api: Any = None,
        answer_timeout: float = 60.0,
    ) -> None:
        self._client = client
        self._on_recorded = on_recorded
        self._on_played = on_played
        self._on_disconnect = on_disconnect
        self._binding = binding
        self._api = api
        self._answer_timeout = answer_timeout
        self._user_id: int | None = None
        self._input_call: Any = None
        self._call_id: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._accepted: asyncio.Future[Any] | None = None
        self._pump_task: asyncio.Task[None] | None = None
        self._raw_handler: Any = None
        self._pending_signaling: list[bytes] = []
        self._connected = False
        self._disconnect_notified = False
        self._discarded = False
        self._muted = False
        self._started_at: float | None = None
        self._recorded_frames = 0
        self._outgoing_dropped = 0
        self._frames_sent = 0
        self._send_failures = 0
        self._teardown_lock = asyncio.Lock()

    @property
    def user_id(self) -> int | None:
        return self._user_id

    @property
    def chat_id(self) -> int | None:
        """Alias so manager code written for VcBridge can treat both alike."""
        return self._user_id

    @property
    def connected(self) -> bool:
        return self._connected

    # --- lifecycle --------------------------------------------------------
    async def start(self, user_id: int) -> None:
        """Place the call; returns once media is connected, raises otherwise."""
        if self._user_id is not None:
            raise PrivateCallError("private call bridge already started")
        api = self._api = self._api or _load_api()
        binding = self._binding = self._binding or api.NTgCalls()
        _check_binding(binding)
        tl = _load_telethon()
        self._user_id = int(user_id)
        self._loop = asyncio.get_running_loop()
        self._accepted = self._loop.create_future()
        self._register_callbacks(binding)
        self._register_raw_handler()
        try:
            await self._negotiate(api, binding, tl)
        except BaseException:
            await self._teardown(discard=True)
            raise
        self._connected = True
        self._started_at = time.monotonic()
        self._pump_task = asyncio.create_task(self._pump())
        log.info("live voice private call connected to user %s", self._user_id)

    async def stop(self) -> None:
        """Hang up and release the binding; safe to call more than once."""
        if self._user_id is None:
            return
        await self._teardown(discard=True)
        log.info(
            "live voice private call ended (inbound forwarded=%d, "
            "outgoing dropped=%d, frames sent=%d, send failures=%d)",
            self._recorded_frames, self._outgoing_dropped,
            self._frames_sent, self._send_failures)

    async def mute(self) -> None:
        await self._set_muted(True)

    async def unmute(self) -> None:
        await self._set_muted(False)

    async def _set_muted(self, muted: bool) -> None:
        if self._binding is None or self._user_id is None or muted == self._muted:
            return
        method = getattr(self._binding, "mute" if muted else "unmute", None)
        if method is None:
            return
        try:
            await _maybe_await(method(self._user_id))
            self._muted = muted
            log.info("live voice private call self-%s",
                     "mute" if muted else "unmute")
        except Exception as exc:  # health: allow BLE001 -- mute is best-effort
            log.warning("live voice private call self-%s failed: %s",
                        "mute" if muted else "unmute", exc)

    # --- DH exchange + MTProto call setup ---------------------------------
    async def _negotiate(self, api: Any, binding: Any, tl: Any) -> None:
        user_id = self._user_id
        assert user_id is not None
        dh = await self._client(tl.functions.messages.GetDhConfigRequest(
            version=0, random_length=256))
        if _kind(dh) != "DhConfig":
            raise PrivateCallError(
                f"messages.getDhConfig returned {_kind(dh)}, cannot start "
                "the DH exchange")
        await _maybe_await(binding.create_p2p_call(user_id))
        await self._set_sources(api, binding, api.StreamMode.CAPTURE)
        g_a_hash = await _maybe_await(binding.init_exchange(
            user_id, api.DhConfig(dh.g, dh.p, dh.random), None))
        protocol = self._phone_protocol(tl, await _maybe_await(
            binding.get_protocol()))
        input_user = await self._input_user(user_id)
        result = await self._client(tl.functions.phone.RequestCallRequest(
            user_id=input_user,
            random_id=secrets.randbits(31),
            g_a_hash=g_a_hash,
            protocol=protocol,
            video=False,
        ))
        self._remember_call(tl, getattr(result, "phone_call", None))
        await self._flush_signaling(tl)
        log.info("live voice private call ringing user %s", user_id)
        accepted = await self._wait_accepted()
        auth = await _maybe_await(binding.exchange_keys(
            user_id, accepted.g_b, 0))
        confirmed = await self._client(tl.functions.phone.ConfirmCallRequest(
            peer=self._input_call,
            g_a=auth.g_a_or_b,
            key_fingerprint=auth.key_fingerprint,
            protocol=protocol,
        ))
        phone_call = getattr(confirmed, "phone_call", None)
        if phone_call is None or not getattr(phone_call, "connections", None):
            raise PrivateCallError(
                "phone.confirmCall returned no call connections")
        self._remember_call(tl, phone_call)
        await self._connect_p2p(api, binding, phone_call)
        await self._set_sources(api, binding, api.StreamMode.PLAYBACK)
        await self._flush_signaling(tl)

    async def _wait_accepted(self) -> Any:
        assert self._accepted is not None
        try:
            return await asyncio.wait_for(
                self._accepted, timeout=self._answer_timeout)
        except TimeoutError as exc:
            raise PrivateCallError(
                "private call was not answered in time") from exc

    async def _connect_p2p(self, api: Any, binding: Any, phone_call: Any) -> None:
        servers = [self._rtc_server(api, conn)
                   for conn in phone_call.connections]
        versions = list(phone_call.protocol.library_versions)
        custom = getattr(phone_call, "custom_parameters", None)
        custom_data = getattr(custom, "data", None) if custom else None
        args = (self._user_id, servers, versions,
                bool(phone_call.p2p_allowed))
        if custom_data is None:
            await _maybe_await(binding.connect_p2p(*args))
            return
        try:
            await _maybe_await(binding.connect_p2p(*args, custom_data))
        except TypeError:
            # ntgcalls 2.x connect_p2p has no custom-parameters argument.
            log.warning("live voice private call: binding has no "
                        "custom-parameters support; connecting without it")
            await _maybe_await(binding.connect_p2p(*args))

    @staticmethod
    def _rtc_server(api: Any, conn: Any) -> Any:
        if _kind(conn) == "PhoneConnectionWebrtc":
            fields = (conn.id, conn.ip, conn.ipv6, conn.port,
                      conn.username, conn.password, conn.turn, conn.stun,
                      False, None)
        else:
            fields = (conn.id, conn.ip, conn.ipv6, conn.port,
                      None, None, True, False, conn.tcp, conn.peer_tag)
        try:
            return api.RTCServer(*fields)
        except TypeError:
            return api.RTCServer(*fields[:8])

    @staticmethod
    def _phone_protocol(tl: Any, protocol: Any) -> Any:
        return tl.types.PhoneCallProtocol(
            min_layer=protocol.min_layer,
            max_layer=protocol.max_layer,
            udp_p2p=protocol.udp_p2p,
            udp_reflector=protocol.udp_reflector,
            library_versions=list(protocol.library_versions),
        )

    async def _input_user(self, user_id: int) -> Any:
        get_input = getattr(self._client, "get_input_entity", None)
        if get_input is None:
            return user_id
        return await get_input(user_id)

    def _remember_call(self, tl: Any, phone_call: Any) -> None:
        if phone_call is None:
            return
        call_id = getattr(phone_call, "id", None)
        access_hash = getattr(phone_call, "access_hash", None)
        if isinstance(call_id, int) and isinstance(access_hash, int):
            self._call_id = call_id
            self._input_call = tl.types.InputPhoneCall(
                id=call_id, access_hash=access_hash)

    async def _set_sources(self, api: Any, binding: Any, mode: Any) -> None:
        description = self._external_audio(api)
        await _maybe_await(binding.set_stream_sources(
            self._user_id, mode,
            api.MediaDescription(microphone=description)))

    @staticmethod
    def _external_audio(api: Any) -> Any:
        kwargs = dict(
            media_source=api.MediaSource.EXTERNAL, input="",
            sample_rate=CALL_RATE, channel_count=CALL_CHANNELS)
        try:
            return api.AudioDescription(**kwargs, keep_open=False)
        except TypeError:
            return api.AudioDescription(**kwargs)

    # --- updates in (Telethon raw) -----------------------------------------
    def _register_raw_handler(self) -> None:
        add = getattr(self._client, "add_event_handler", None)
        if add is None:
            return
        try:
            from telethon import events
            self._raw_handler = self.handle_update
            add(self._raw_handler, events.Raw())
        except Exception:  # health: allow BLE001 -- caller may route updates
            log.warning("live voice private call: could not register raw "
                        "update handler; caller must forward updates to "
                        "handle_update", exc_info=True)
            self._raw_handler = None

    async def handle_update(self, update: Any) -> None:
        """Route one raw Telethon update; also the registered Raw handler."""
        kind = _kind(update)
        if kind == "UpdatePhoneCallSignalingData":
            await self._handle_signaling_update(update)
        elif kind == "UpdatePhoneCall":
            await self._handle_phone_call_update(update)

    async def _handle_signaling_update(self, update: Any) -> None:
        if self._call_id is not None and update.phone_call_id != self._call_id:
            return
        if self._binding is None or self._user_id is None:
            return
        await _maybe_await(self._binding.send_signaling_data(
            self._user_id, update.data))

    async def _handle_phone_call_update(self, update: Any) -> None:
        phone_call = getattr(update, "phone_call", None)
        kind = _kind(phone_call)
        if kind == "PhoneCallAccepted":
            if getattr(phone_call, "participant_id", None) != self._user_id:
                return
            self._remember_call(_load_telethon(), phone_call)
            if self._accepted is not None and not self._accepted.done():
                self._accepted.set_result(phone_call)
        elif kind == "PhoneCallDiscarded":
            if self._call_id is not None and phone_call.id != self._call_id:
                return
            self._discarded = True
            if self._accepted is not None and not self._accepted.done():
                self._accepted.set_exception(PrivateCallError(
                    "private call was discarded before it connected"))
            elif self._connected:
                log.warning("live voice private call discarded by peer")
                self._notify_disconnect()
                self._schedule_teardown()
        elif kind in {"PhoneCallWaiting", "PhoneCallRequested"}:
            self._remember_call(_load_telethon(), phone_call)

    # --- binding callbacks (may run on a native thread) --------------------
    def _register_callbacks(self, binding: Any) -> None:
        binding.on_frames(self._on_frames)
        binding.on_signaling_data(self._on_signaling_data)
        on_change = getattr(binding, "on_connection_change", None)
        if callable(on_change):
            on_change(self._on_connection_change)

    def _schedule(self, coro: Any) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            coro.close()
            return
        asyncio.run_coroutine_threadsafe(coro, loop)

    def _on_frames(self, chat_id: int, mode: Any, _device: Any,
                   frames: Any) -> None:
        if chat_id != self._user_id or self._api is None:
            return
        if mode != self._api.StreamMode.PLAYBACK:
            # CAPTURE is our own playout looped back: drop it.
            self._outgoing_dropped += 1
            return
        for frame in frames or []:
            data = getattr(frame, "data", None)
            if not data:
                continue
            self._on_recorded(bytes(data))
            self._recorded_frames += 1
            if self._recorded_frames == 1:
                log.info("live voice private call first inbound frame "
                         "forwarded (%d bytes)", len(data))

    def _on_signaling_data(self, chat_id: int, data: bytes) -> None:
        if chat_id != self._user_id:
            return
        self._schedule(self._send_signaling(bytes(data)))

    async def _send_signaling(self, data: bytes) -> None:
        if self._input_call is None:
            self._pending_signaling.append(data)
            return
        tl = _load_telethon()
        await self._client(tl.functions.phone.SendSignalingDataRequest(
            peer=self._input_call, data=data))

    async def _flush_signaling(self, tl: Any) -> None:
        pending, self._pending_signaling = self._pending_signaling, []
        for data in pending:
            await self._client(tl.functions.phone.SendSignalingDataRequest(
                peer=self._input_call, data=data))

    def _on_connection_change(self, chat_id: int, info: Any) -> None:
        if chat_id != self._user_id or not self._connected:
            return
        state = getattr(info, "state", info)
        name = getattr(state, "name", str(state)).upper()
        log.info("live voice private call connection state %s", name)
        if name.endswith("CLOSED"):
            self._notify_disconnect()
            self._schedule_teardown()

    def _notify_disconnect(self) -> None:
        if self._disconnect_notified:
            return
        self._disconnect_notified = True
        if self._on_disconnect is not None:
            self._on_disconnect()

    def _schedule_teardown(self) -> None:
        if self._loop is not None and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                self._teardown(discard=False), self._loop)

    # --- playout pump -------------------------------------------------------
    async def _pump(self) -> None:
        api, binding = self._api, self._binding
        assert api is not None and binding is not None
        frame_data = api.FrameData(0, 0, 0, 0)
        loop = asyncio.get_running_loop()
        next_at = loop.time()
        while True:
            data = self._on_played(CALL_FRAME_BYTES)
            if data and self._user_id is not None:
                try:
                    await _maybe_await(binding.send_external_frame(
                        self._user_id, api.StreamDevice.MICROPHONE,
                        data, frame_data))
                    self._frames_sent += 1
                    if self._frames_sent == 1:
                        log.info("live voice private call first frame sent "
                                 "(%d bytes)", len(data))
                except Exception as exc:  # health: allow BLE001 -- keep pumping
                    self._send_failures += 1
                    if self._send_failures == 1:
                        log.warning("live voice private call "
                                    "send_external_frame failed: %s", exc)
            next_at += FRAME_MS / 1000
            delay = next_at - loop.time()
            if delay < 0:
                next_at, delay = loop.time(), 0.0
            await asyncio.sleep(delay)

    # --- teardown -----------------------------------------------------------
    async def _teardown(self, *, discard: bool) -> None:
        async with self._teardown_lock:
            await self._teardown_locked(discard=discard)

    async def _teardown_locked(self, *, discard: bool) -> None:
        if self._accepted is not None and not self._accepted.done():
            self._accepted.cancel()
        if self._pump_task is not None:
            self._pump_task.cancel()
            try:
                await self._pump_task
            except asyncio.CancelledError:
                pass
            self._pump_task = None
        self._connected = False
        if self._raw_handler is not None:
            remove = getattr(self._client, "remove_event_handler", None)
            if remove is not None:
                remove(self._raw_handler)
            self._raw_handler = None
        if discard and not self._discarded and self._input_call is not None:
            await self._discard()
        if self._binding is not None and self._user_id is not None:
            try:
                await _maybe_await(self._binding.stop(self._user_id))
            except Exception:  # health: allow BLE001 -- already out is fine
                log.warning("live voice private call binding stop failed; "
                            "probably already out", exc_info=True)
        self._user_id = None
        self._input_call = None
        self._call_id = None
        self._pending_signaling = []

    async def _discard(self) -> None:
        tl = _load_telethon()
        duration = 0
        if self._started_at is not None:
            duration = int(time.monotonic() - self._started_at)
        reason = (tl.types.PhoneCallDiscardReasonHangup()
                  if self._started_at is not None
                  else tl.types.PhoneCallDiscardReasonMissed())
        try:
            await self._client(tl.functions.phone.DiscardCallRequest(
                peer=self._input_call, duration=duration, reason=reason,
                connection_id=0, video=False))
        except Exception:  # health: allow BLE001 -- peer may have hung up
            log.warning("live voice private call discard failed",
                        exc_info=True)


async def start_private_call(
    client: Any,
    user_id: int,
    on_recorded: RecordedHandler,
    on_played: PlayedHandler,
    on_disconnect: Callable[[], None] | None = None,
    **kwargs: Any,
) -> PrivateCallBridge:
    """Place a private call to ``user_id`` and return the live bridge.

    The caller enforces owner-only: pass only the owner's user id. Raises
    :class:`PrivateCallUnavailable` when the binding is missing and
    :class:`PrivateCallError` when the call is refused or unanswered; on
    any failure the half-open call is torn down before raising.
    """
    bridge = PrivateCallBridge(
        client, on_recorded, on_played, on_disconnect, **kwargs)
    await bridge.start(user_id)
    return bridge
