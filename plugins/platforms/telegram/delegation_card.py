"""One route-bound MTProto card. Only confirmed refusals can change the delivery strategy."""
from __future__ import annotations

from dataclasses import dataclass

from .delegation_card_view import REPLACEMENT_NOTICE, plain_companion
from .mtproto_rich import edit_request, send_request
from .topic_delivery import _same_peer, topic_reply_header


@dataclass
class Delivery:
    success: bool = False
    message_id: str | None = None
    retry_after: float | None = None
    replaceable: bool = False
    error: str = ""


class NativeDelegationCard:
    def __init__(self, adapter, route):
        self.adapter = adapter
        self.route = route  # frozen SwarmRoute, never reconstructed from a worker event
        self.plain_only = False
        self.message_id = None
        self.edit_errors = 0
        self.sent_anchor = None
        self.successor = None  # deleted | expired, set only after a definitive refusal

    async def _verify_anchor(self, peer, anchor, topic, *, editing, must_exist=False):
        """The original reply and the card may not be silently moved to General."""
        from telethon import types

        target = int(self.message_id) if editing else anchor
        if not editing and (target is None or target == topic):
            return None
        msg = await self.adapter._client.get_messages(peer, ids=target)
        if (isinstance(msg, types.MessageEmpty) and msg.id == target and editing
                and (not getattr(msg, "peer_id", None) or _same_peer(msg.peer_id, peer))):
            return Delivery(replaceable=True, error="Card deleted")
        if msg is None and editing and not must_exist:
            # Telethon normalizes MessageEmpty to None. This read alone is
            # not proof of deletion; edit the correlated ID and let the
            # authoritative edit RPC decide, never send a replacement here.
            return None
        if msg is None or getattr(msg, "id", None) != target or not _same_peer(msg.peer_id, peer):
            return Delivery(error="Unconfirmed Telegram message or peer")
        if editing and not getattr(msg, "out", False):
            return Delivery(error="Not the sent card")
        actual = self.adapter._message_thread_id(msg)
        if topic is None:
            if actual is None:
                return None
        elif actual == str(topic) or (topic == 1 and actual is None):
            return None
        elif actual is None and editing and getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None) == anchor:
            # Threaded DMs can omit top_id when echoing our own reply. This
            # ID was correlated to our original verified send in this peer.
            return None
        return Delivery(error="Telegram topic did not match the original route")

    async def send(self, body):
        return await self._deliver(body, None)

    async def edit(self, message_id, body):
        if self.message_id != str(message_id):
            return Delivery(error="Card receipt mismatch")
        return await self._deliver(body, str(message_id))

    async def _deliver(self, body, message_id):
        from telethon import errors, functions, types

        editing = message_id is not None
        request = None
        route = self.route
        try:
            topic = int(route.thread_id) if route.thread_id is not None else None
            original = int(route.spawn_message_id) if route.spawn_message_id is not None else topic
            anchor = self.sent_anchor if editing else original
            if (topic is not None and topic <= 0) or (anchor is not None and anchor <= 0):
                return Delivery(error="Invalid Telegram route")
            peer = await self.adapter._input_peer_for(route.chat_id)
            if not editing and self.successor == "expired":
                # Preserve continuity: reply to the superseded card only if
                # it is still readable in the same peer and original topic.
                refused = await self._verify_anchor(peer, self.sent_anchor, topic, editing=True, must_exist=True)
                if refused is None:
                    anchor = int(self.message_id)
                elif refused.replaceable:  # it was positively deleted since the refusal
                    self.successor = "deleted"
                else:
                    return refused
            if (editing or self.successor != "expired") and (topic is not None or anchor is not None):
                refused = await self._verify_anchor(peer, anchor, topic, editing=editing)
                if refused:
                    if editing and refused.replaceable:
                        self.successor = "deleted"
                    return refused
            if self.successor:
                body += REPLACEMENT_NOTICE
            plain = plain_companion(body)
            if not callable(getattr(types, "InputRichMessageHTML", None)):
                self.plain_only = True  # local layer cannot construct rich HTML
            if not self.plain_only:
                request = (edit_request(peer, int(message_id), body, rich_format="html") if editing else
                           send_request(peer, body, reply_to=anchor, top_msg_id=topic, rich_format="html", silent=True))
                request.message = plain  # the required companion is not raw HTML
                try:
                    response = await self.adapter._client(request)
                except errors.BadRequestError as exc:
                    # Exact server rejection BEFORE acceptance, not a transport
                    # timeout. A generic BadRequest isn't evidence of an
                    # unsupported format and must not trigger a second send.
                    if getattr(exc, "message", "") not in {"RICH_MESSAGE_INVALID", "RICH_MESSAGE_UNSUPPORTED"}:
                        raise
                    self.plain_only = True
            if self.plain_only:
                request = (functions.messages.EditMessageRequest(peer=peer, id=int(message_id), message=plain)
                           if editing else functions.messages.SendMessageRequest(
                               peer=peer, message=plain, silent=True, reply_to=topic_reply_header(anchor, topic)))
                response = await self.adapter._client(request)
            if not editing:
                # An Updates envelope can contain unrelated messages in this
                # very chat. Only a direct RPC receipt or our random_id binds.
                if isinstance(response, types.UpdateShortSentMessage):
                    receipt = response.id
                else:
                    receipt = next((u.id for u in getattr(response, "updates", ())
                                    if isinstance(u, types.UpdateMessageID) and u.random_id == request.random_id), None)
                if not receipt:
                    return Delivery(error="Unconfirmed Telegram send; not repeated")
                self.message_id = str(receipt)
                self.sent_anchor = anchor
            self.edit_errors = 0
            return Delivery(True, self.message_id)
        except errors.MessageNotModifiedError:
            return Delivery(editing, message_id)
        except (errors.MessageIdInvalidError, errors.MessageEditTimeExpiredError) as exc:
            # Only an edit RPC failure for the already-correlated ID. A
            # verifier/peer lookup failure says nothing about editability.
            replace = editing and request is not None and getattr(exc, "request", None) is request
            if replace:
                self.successor = "expired" if isinstance(exc, errors.MessageEditTimeExpiredError) else "deleted"
            return Delivery(replaceable=replace, error=type(exc).__name__)
        except Exception as exc:
            wait = getattr(exc, "seconds", None)
            if wait is None and editing and isinstance(exc, (OSError, TimeoutError, errors.ServerError)):
                self.edit_errors += 1
                if self.edit_errors <= 5:  # edits are idempotent, sends are not
                    wait = min(60, 2 ** self.edit_errors)
            return Delivery(retry_after=wait, error=type(exc).__name__)


class ManagedPublication:
    """One card per board for its lifetime, even after the scheduler retires.

    All methods run on the observer's event loop. The revision watermark is
    raised before the first await so stale callers cannot win a send race.
    """
    def __init__(self, adapter, route, key):
        from gateway.telegram_progress_scheduler import scheduler_for

        self.scheduler = scheduler_for(adapter, route.chat_id)
        self.io = NativeDelegationCard(adapter, route)
        self.key = key
        self.revision = -1
        self.terminal = False

    async def publish(self, board, text, revision):
        if self.terminal or self.revision >= revision:
            return
        first = self.revision == -1
        self.revision = revision
        self.terminal = board.terminal
        if not first:
            self.scheduler.update(self.key, text, terminal=self.terminal)
            return

        async def bind(message_id):
            board.message_id = message_id  # also follows an authorized replacement

        await self.scheduler.begin(self.key, "delegation", text, send_start=self.io.send,
                                   edit=self.io.edit, on_started=bind, terminal=self.terminal)
