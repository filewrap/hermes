"""Runner side of Voice Note to Task (Beta): intercept, ask, timers, cards.

State machine (per session/chat), all of it behind
``platforms.telegram.voice_note_task`` (off by default):

    idle --qualifying voice note--> ask pending (bundle open, 30s timer)
    ask pending --voice note / text--> ask pending (joins bundle, timer restarts)
    ask pending --20-25s--> ask pending + "Add 30 seconds more" button
    ask pending --extend press--> ask pending (deadline +30s, 60s total fresh)
    ask pending --Dedicated task--> kanban card created, rich card posted,
                                    chat subscribed, live polling; session idle
    ask pending --Same session / 30s timeout--> whole bundle enters this
                                    session as one turn; session idle
    ask pending --Add to running task--> bundle attached to the running card
                                    as an amendment; session idle
    card running --new voice note--> ask pending with the third button
    card running --reply to card--> amendment attached directly, no ask
    card running --terminal kanban event--> card edited to final state,
                                    full result replied in the voice thread

While an ask is pending, no voice note or text from the same sender
auto-enters the session, whatever its length; slash commands still pass.
One button press always acts on the whole bundle received before the press.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
import time
from typing import Any, Optional

from gateway.config import Platform
from gateway.platforms.event import MessageType
from gateway.voice_task import (
    CALLBACK_PREFIX,
    CARD_POLL_SECONDS,
    BundleItem,
    PendingBundle,
    VoiceCard,
    VoiceTaskStore,
    amend_voice_task,
    apply_card_state,
    cancel_voice_task,
    chat_key_for,
    clean_instruction,
    completion_task_end_line,
    create_voice_task,
    qualifies,
    read_voice_task,
    render_ask_html,
    render_card_html,
    render_completion_text,
    resume_voice_task,
    set_desired_model,
    status_badge_word,
    subscribe_voice_task,
    task_body,
    task_title,
    voice_note_task_enabled,
)

logger = logging.getLogger("gateway.run")

_TERMINAL_KINDS = {"completed", "blocked", "gave_up", "crashed", "timed_out",
                   "review_requested", "block_loop_detected"}
_METADATA_TEXT_CAP = 4000


def _parse_duration(formatted: Optional[str]) -> Optional[float]:
    if not formatted:
        return None
    try:
        parts = [float(p) for p in str(formatted).split(":")]
    except ValueError:
        return None
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds


def _plain(html_text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", html_text)
    text = re.sub(r"</(p|h2|details|summary)>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    from html import unescape

    return "\n".join(line.strip() for line in unescape(text).splitlines() if line.strip())


class GatewayVoiceTaskMixin:
    """Voice Note to Task interception and card presentation for GatewayRunner."""

    def _voice_task_store(self) -> VoiceTaskStore:
        store = getattr(self, "_voice_task_state", None)
        if store is None:
            store = self._voice_task_state = VoiceTaskStore()
        return store

    def _voice_task_config(self) -> dict:
        try:
            from gateway.run import _load_gateway_config

            return _load_gateway_config() or {}
        except Exception:
            logger.debug("voice-task config read failed; treating as off", exc_info=True)
            return {}

    def _voice_task_enabled(self, source: Any) -> bool:
        if getattr(source, "platform", None) != Platform.TELEGRAM:
            return False
        return voice_note_task_enabled(self._voice_task_config(), "telegram")

    def _voice_chosen_model(self, session_key: str) -> tuple[str, str, bool]:
        """``(model, provider, explicit)`` chosen in the originating chat.

        A session ``/model`` override wins (explicit); otherwise the
        configured default model. The card poller compares this against
        the card's model, so a later change in the chat is detected and
        saved onto the running card.
        """
        override = None
        getter = getattr(self, "_session_model_override", None)
        if callable(getter):
            try:
                override = getter(session_key)
            except Exception:
                override = None
        if not override:
            overrides = getattr(self, "_session_model_overrides", None)
            if isinstance(overrides, dict):
                override = overrides.get(session_key)
        if isinstance(override, dict) and str(override.get("model") or "").strip():
            return (str(override["model"]).strip(),
                    str(override.get("provider") or "").strip(), True)
        block = self._voice_task_config().get("model")
        if isinstance(block, str) and block.strip():
            return block.strip(), "", False
        if isinstance(block, dict):
            model = str(block.get("default") or block.get("model") or "").strip()
            return model, str(block.get("provider") or "").strip(), False
        return "", "", False

    # -- inbound intercept ----------------------------------------------------

    async def _hm_voice_task_intercept(self, event: Any, source: Any,
                                       session_key: str) -> Optional[str]:
        """``""`` when the message is held/handled here, None to pass through."""
        try:
            return await self._voice_task_intercept_inner(event, source, session_key)
        except Exception:
            # Never lose a message to this Beta: any failure passes it through
            # to the normal turn path exactly as if the Beta were off.
            logger.warning("voice-task intercept failed; message passes through",
                           exc_info=True)
            return None

    async def _voice_task_intercept_inner(self, event: Any, source: Any,
                                          session_key: str) -> Optional[str]:
        if (getattr(event, "internal", False)
                or not getattr(event, "allow_gateway_control", True)
                or getattr(event, "_voice_task_resolved", False)
                or getattr(source, "is_bot", False)
                or event.get_command()):
            return None
        if not self._voice_task_enabled(source):
            return None
        store = self._voice_task_store()
        chat_key = chat_key_for(source)
        bundle = store.pending.get(session_key)
        if bundle is not None and self._same_sender(bundle.source, source):
            return await self._voice_hold_in_bundle(bundle, event, source)
        card = store.card_by_message_id(chat_key, getattr(event, "reply_to_message_id", None))
        if card is not None and not card.finished:
            return await self._voice_attach_to_card(card, event, source)
        if not self._pending_event_audio_paths(event):
            return None
        exact, duration = await self._voice_transcribe(event)
        running = store.running_card_for_chat(chat_key)
        if running is None and not qualifies(duration, exact):
            return None
        bundle = store.open_bundle(
            session_key=session_key, chat_key=chat_key, source=source,
            running_task_id=running.task_id if running else None)
        bundle.add(BundleItem(kind="voice", exact=exact,
                              message_id=getattr(event, "message_id", None),
                              duration_seconds=duration, event=event))
        await self._voice_post_ask(bundle)
        bundle.timer = asyncio.create_task(self._voice_bundle_timer(bundle))
        return ""

    @staticmethod
    def _same_sender(first: Any, second: Any) -> bool:
        first_id = str(getattr(first, "user_id", "") or "")
        second_id = str(getattr(second, "user_id", "") or "")
        return not first_id or not second_id or first_id == second_id

    async def _voice_hold_in_bundle(self, bundle: PendingBundle, event: Any,
                                    source: Any) -> Optional[str]:
        """While the ask is pending nothing auto-enters: hold VN and text."""
        if self._pending_event_audio_paths(event):
            exact, duration = await self._voice_transcribe(event)
            bundle.add(BundleItem(kind="voice", exact=exact,
                                  message_id=getattr(event, "message_id", None),
                                  duration_seconds=duration, event=event))
        elif (event.text or "").strip():
            bundle.add(BundleItem(kind="text", exact=event.text.strip(),
                                  message_id=getattr(event, "message_id", None),
                                  event=event))
        else:
            return None  # other media keeps its normal path
        await self._voice_render_ask(bundle)
        return ""

    async def _voice_attach_to_card(self, card: VoiceCard, event: Any,
                                    source: Any) -> Optional[str]:
        """A direct reply to the task card attaches as an amendment."""
        if self._pending_event_audio_paths(event):
            exact, _duration = await self._voice_transcribe(event)
        else:
            exact = (event.text or "").strip()
        if not exact:
            return None
        await asyncio.to_thread(amend_voice_task, card.task_id, exact)
        card.amendments.append(exact)
        card.add_progress("Amendment added from this chat (exact words).")
        await self._voice_render_card(card, status=card.status or "running",
                                      live_state="Amendment added from this chat.")
        adapter = self._delivery_adapter_for(source)
        if adapter is not None:
            await adapter.send(
                source.chat_id,
                f"Added to the running task as an amendment: {card.title}",
                reply_to=getattr(event, "message_id", None),
                metadata=self._thread_metadata_for_source(source, None))
        return ""

    async def _voice_transcribe(self, event: Any) -> tuple[str, Optional[float]]:
        """Exact words (existing STT path, cached on the event) + duration."""
        _enriched, transcripts = await self._transcribe_pending_audio_event_once(event)
        exact = "\n\n".join(t.strip() for t in transcripts if t and t.strip())
        if not exact and (event.text or "").strip():
            exact = event.text.strip()
        duration = None
        paths = self._pending_event_audio_paths(event)
        if paths:
            try:
                from gateway.run import _probe_audio_duration

                duration = _parse_duration(await _probe_audio_duration(paths[0]))
            except Exception:
                logger.debug("voice-task duration probe failed", exc_info=True)
        return exact, duration

    # -- ask card + timer ------------------------------------------------------

    async def _voice_post_ask(self, bundle: PendingBundle) -> None:
        bundle.ask_message_id = await self._voice_send_rich(
            bundle.source, render_ask_html(bundle), reply_to=bundle.last_message_id)

    async def _voice_render_ask(self, bundle: PendingBundle, *,
                                show_extend: bool = False) -> None:
        html_text = render_ask_html(bundle, show_extend=show_extend)
        if bundle.ask_message_id:
            await self._voice_edit_rich(bundle.source, bundle.ask_message_id, html_text)
        else:
            bundle.ask_message_id = await self._voice_send_rich(
                bundle.source, html_text, reply_to=bundle.last_message_id)

    async def _voice_bundle_timer(self, bundle: PendingBundle) -> None:
        try:
            while not bundle.resolved:
                now = time.monotonic()
                if bundle.expired(now=now):
                    await self._voice_resolve_same(bundle)
                    return
                offer_at = bundle.deadline - 10.0
                if not bundle.extended and now < offer_at:
                    await asyncio.sleep(min(offer_at - now, bundle.deadline - now))
                    if not bundle.resolved and not bundle.extended \
                            and bundle.extend_offer_due():
                        await self._voice_render_ask(bundle, show_extend=True)
                else:
                    await asyncio.sleep(max(bundle.deadline - now, 0.05))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("voice-task ask timer failed", exc_info=True)

    # -- resolutions -----------------------------------------------------------

    def _voice_close_bundle(self, bundle: PendingBundle) -> bool:
        if bundle.resolved:
            return False
        self._voice_task_store().close_bundle(bundle)
        timer = bundle.timer
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()
        return True

    async def _voice_resolve_same(self, bundle: PendingBundle) -> None:
        """Timeout / Same session: the whole bundle is one turn here."""
        if not self._voice_close_bundle(bundle):
            return
        first = bundle.items[0].event if bundle.items else None
        if first is None:
            return
        event = copy.copy(first)
        event.text = bundle.exact_words
        event.media_urls = []
        event.media_types = []
        event.message_type = MessageType.TEXT
        event.message_id = bundle.last_message_id or event.message_id
        event._voice_task_resolved = True
        for attr in ("_gateway_pending_stt_text", "_gateway_pending_stt_transcripts",
                     "_gateway_pending_stt_clips", "_gateway_pending_stt_echoed",
                     "_gateway_pending_stt_shown"):
            if hasattr(event, attr):
                delattr(event, attr)
        if bundle.ask_message_id:
            await self._voice_edit_rich(
                bundle.source, bundle.ask_message_id,
                "<h2>Voice note task</h2><p>Continuing in this session.</p>")
        reply = await self._handle_message_impl(event)
        if reply and str(reply).strip():
            adapter = self._delivery_adapter_for(bundle.source)
            if adapter is not None:
                await adapter.send(
                    bundle.source.chat_id, str(reply),
                    reply_to=bundle.last_message_id,
                    metadata=self._thread_metadata_for_source(bundle.source, None))

    async def _voice_resolve_task(self, bundle: PendingBundle) -> Optional[VoiceCard]:
        """Dedicated task: kanban card, auto-subscription, rich card."""
        if not self._voice_close_bundle(bundle):
            return None
        exact = bundle.exact_words
        cleaned = await asyncio.to_thread(clean_instruction, exact)
        title = task_title(cleaned, exact)
        source = bundle.source
        assignee = str(getattr(source, "profile", "") or "") or self._voice_default_assignee()
        origin = (f"Telegram chat {getattr(source, 'chat_id', '')}, "
                  f"session {bundle.session_key}")
        task_id = await asyncio.to_thread(
            create_voice_task, title=title,
            body=task_body(cleaned=cleaned, exact=exact, origin=origin),
            assignee=assignee, idempotency_key=f"voice-task:{bundle.token}")
        model, provider, explicit = self._voice_chosen_model(bundle.session_key)
        card = VoiceCard(
            task_id=task_id, token=self._voice_task_store().new_token(),
            session_key=bundle.session_key, chat_key=bundle.chat_key,
            title=title, exact_words=exact, cleaned=cleaned,
            voice_message_id=bundle.last_message_id, source=source,
            model=model, provider=provider)
        card.add_progress("Task created — queued for a separate session.")
        if explicit and model:
            # The chat chose a model for this session: pin it on the card
            # so the worker runs it, not the profile default.
            try:
                await asyncio.to_thread(set_desired_model, task_id, model, provider)
                card.add_progress(f"Model pinned for this task: {model}.")
            except Exception as exc:
                card.add_issue(f"Model {model} could not be pinned: {exc}")
        metadata = self._voice_card_metadata(card)
        await asyncio.to_thread(subscribe_voice_task, task_id=task_id,
                                source=source, metadata=metadata)
        card.card_message_id = await self._voice_send_rich(
            source, render_card_html(card, status="ready",
                                     live_state="Queued for a separate session."),
            reply_to=bundle.last_message_id)
        if card.card_message_id:
            metadata = self._voice_card_metadata(card)
            await asyncio.to_thread(subscribe_voice_task, task_id=task_id,
                                    source=source, metadata=metadata)
        self._voice_task_store().register_card(card)
        if bundle.ask_message_id:
            await self._voice_edit_rich(
                source, bundle.ask_message_id,
                f"<h2>Voice note task</h2><p>Dedicated task created: "
                f"{title}. It runs in a separate session; the result will "
                "reply here.</p>")
        card.poller = asyncio.create_task(self._voice_card_poller(card))
        return card

    def _voice_default_assignee(self) -> str:
        try:
            from hermes_cli.profiles import current_profile_name

            return str(current_profile_name("default") or "default")
        except Exception:
            return "default"

    @staticmethod
    def _voice_card_metadata(card: VoiceCard) -> dict[str, Any]:
        return {
            "voice_task": True,
            "voice_title": card.title[:200],
            "voice_exact": card.exact_words[:_METADATA_TEXT_CAP],
            "voice_cleaned": card.cleaned[:_METADATA_TEXT_CAP],
            "voice_message_id": str(card.voice_message_id or ""),
            "voice_card_message_id": str(card.card_message_id or ""),
            "voice_created_at": card.created_at,
            "voice_session_key": card.session_key,
            "voice_model": card.model,
            "voice_provider": card.provider,
        }

    async def _voice_resolve_add(self, bundle: PendingBundle) -> bool:
        """Add to running task: the whole bundle becomes one amendment."""
        task_id = bundle.running_task_id
        if not task_id or not self._voice_close_bundle(bundle):
            return False
        exact = bundle.exact_words
        await asyncio.to_thread(amend_voice_task, task_id, exact)
        card = self._voice_task_store().cards.get(task_id)
        if card is not None:
            card.amendments.append(exact)
            card.add_progress("Amendment added from this chat (exact words).")
            await self._voice_render_card(
                card, status=card.status or "running",
                live_state="Amendment added from this chat.")
        if bundle.ask_message_id:
            await self._voice_edit_rich(
                bundle.source, bundle.ask_message_id,
                "<h2>Voice note task</h2><p>Added to the running task as "
                "an amendment in exact words.</p>")
        return True

    # -- card live state ---------------------------------------------------------

    async def _voice_render_card(self, card: VoiceCard, *, status: str = "running",
                                 live_state: str = "", result: str = "") -> None:
        card.status = status
        if status_badge_word(status) in {"Done", "Cancelled"}:
            card.finished = True
            card.model_pending = False
        html_text = render_card_html(card, status=status,
                                     live_state=live_state, result=result)
        if html_text == card.last_rendered:
            return
        card.last_rendered = html_text
        if card.card_message_id:
            await self._voice_edit_rich(card.source, card.card_message_id, html_text)

    async def _voice_check_model_change(self, card: VoiceCard,
                                        state: dict) -> None:
        """Enforce a model change made in the originating chat on this card.

        The chosen model is persisted on the kanban card; the worker reads
        it at the next turn boundary (next dispatch), context preserved on
        the card. A turn already running keeps its model — that limit is
        stated on the card, and the swap is confirmed in Progress when a
        new run starts under the saved model. Save failures go to Issues.
        """
        status = str(state.get("status") or "")
        if status in {"done", "archived"} or card.finished:
            return
        if card.model_pending and status == "running" and \
                state.get("current_run_id") != card.model_pending_run:
            card.model_pending = False
            card.add_progress(
                f"Model now in use: {card.model} (swapped at the turn boundary).")
        model, provider, _explicit = self._voice_chosen_model(card.session_key)
        if not model or model == card.model or model == card.model_failed_for:
            return
        old = card.model or "profile default"
        try:
            saved = await asyncio.to_thread(
                set_desired_model, card.task_id, model, provider)
            if not saved:
                raise RuntimeError("task not found on the board")
        except Exception as exc:
            card.model_failed_for = model
            card.add_issue(
                f"Model change to {model} could not be saved on the task: {exc}")
            return
        card.model, card.provider = model, provider
        card.model_failed_for = ""
        card.model_pending = status == "running"
        card.model_pending_run = state.get("current_run_id")
        card.add_progress(
            f"Model change saved: {old} → {model} — applies at the next "
            "turn boundary (next dispatch); context preserved on this card.")

    async def _voice_sync_card(self, card: VoiceCard) -> Optional[str]:
        """One poll: fold kanban state into Progress/Issues, enforce any
        model change, edit the card in place. Returns the kanban status."""
        state = await asyncio.to_thread(read_voice_task, card.task_id)
        if state is None:
            return None
        apply_card_state(card, state)
        await self._voice_check_model_change(card, state)
        elapsed = max(time.time() - card.created_at, 0.0)
        live = f"Elapsed {int(elapsed // 60)}m {int(elapsed % 60)}s."
        word = status_badge_word(state["status"])
        await self._voice_render_card(
            card, status=state["status"], live_state=live,
            result=state["result"] if word in {"Done", "Failed", "Blocked"} else "")
        return state["status"]

    async def _voice_card_poller(self, card: VoiceCard) -> None:
        """Edit the card in place after every update until Done/Cancelled.

        Blocked/stopped cards keep polling: Progress/Issues stay current,
        a model change is still saved, and an external resume shows up.
        """
        try:
            while not card.finished:
                await asyncio.sleep(CARD_POLL_SECONDS)
                status = await self._voice_sync_card(card)
                if status is None or card.finished:
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("voice-task card poller failed", exc_info=True)

    async def _voice_resume_card(self, card: VoiceCard) -> str:
        """Resume a stopped/blocked card: same card, last step, chosen model."""
        state = await asyncio.to_thread(read_voice_task, card.task_id) or {}
        status = str(state.get("status") or "")
        if status in {"archived", "done"}:
            card.finished = True
            return "Task is finished — Cancel is final, it cannot resume."
        if status == "running":
            return "Task is already running."
        apply_card_state(card, state)
        model, provider, _explicit = self._voice_chosen_model(card.session_key)
        model = model or card.model
        provider = provider or card.provider
        last_step = (str(state.get("current_step_key") or "")
                     or (card.progress[-1] if card.progress else "")
                     or str(state.get("last_activity") or ""))
        try:
            resumed = await asyncio.to_thread(
                resume_voice_task, card.task_id, model=model,
                provider=provider, last_step=last_step)
        except Exception as exc:
            card.add_issue(f"Resume failed: {exc}")
            await self._voice_render_card(card, status=status or "blocked")
            return "Resume failed — see Issues on the card."
        if not resumed:
            card.add_issue("Resume failed: the task could not be unblocked.")
            await self._voice_render_card(card, status=status or "blocked")
            return "Resume failed — see Issues on the card."
        card.finished = False
        card.model, card.provider = model, provider
        card.model_pending = False
        card.model_failed_for = ""
        step = f" from last step: {last_step}" if last_step else ""
        chosen = f" with model {model}" if model else ""
        card.add_progress(
            f"Resumed{step}{chosen} — same task, prior context kept.")
        await self._voice_render_card(card, status="ready",
                                      live_state="Resumed — queued to continue.")
        if card.poller is None or card.poller.done():
            card.poller = asyncio.create_task(self._voice_card_poller(card))
        return "Task resumed from its last step."

    # -- callbacks (vt:<token>:<action>) ----------------------------------------

    async def _hm_voice_task_callback(self, source: Any, data: str) -> str:
        """Handle one ask/card button press; returns the toast text."""
        parts = str(data or "").split(":")
        if len(parts) != 3 or parts[0] != CALLBACK_PREFIX.rstrip(":"):
            return "This action is unavailable."
        _prefix, token, action = parts
        target = self._voice_task_store().by_token(token)
        if isinstance(target, PendingBundle):
            return await self._voice_bundle_callback(target, action)
        if isinstance(target, VoiceCard):
            return await self._voice_card_callback(target, source, action)
        return "This card is no longer active."

    async def _voice_bundle_callback(self, bundle: PendingBundle, action: str) -> str:
        if bundle.resolved:
            return "Already decided."
        if action == "extend":
            if bundle.extend():
                await self._voice_render_ask(bundle)
                return "Waiting 30 seconds more."
            return "Already extended."
        if action == "task":
            await self._voice_resolve_task(bundle)
            return "Dedicated task created."
        if action == "add":
            return "Added to the running task." if await self._voice_resolve_add(bundle) \
                else "No running task to add to."
        if action == "same":
            asyncio.create_task(self._voice_resolve_same(bundle))
            return "Continuing in this session."
        return "This action is unavailable."

    async def _voice_card_callback(self, card: VoiceCard, source: Any,
                                   action: str) -> str:
        if action == "resume":
            return await self._voice_resume_card(card)
        if action == "cancel":
            state = await asyncio.to_thread(read_voice_task, card.task_id) or {}
            if state.get("status") in {"archived", "done"}:
                card.finished = True
                return "Task was already finished — Cancel is final."
            cancelled = await asyncio.to_thread(cancel_voice_task, card.task_id)
            card.finished = True
            card.add_progress("Cancelled from this chat — final, will not resume.")
            await self._voice_render_card(
                card, status="archived", live_state="Cancelled from this chat.")
            return "Task cancelled." if cancelled else "Task was already finished."
        if action == "result":
            state = await asyncio.to_thread(read_voice_task, card.task_id)
            result = (state or {}).get("result", "").strip()
            if not result:
                return "No result yet — the task is still running."
            adapter = self._delivery_adapter_for(source)
            if adapter is not None:
                await adapter.send(
                    source.chat_id,
                    render_completion_text(title=card.title,
                                           status=(state or {}).get("status", "done"),
                                           result=result),
                    reply_to=card.voice_message_id,
                    metadata=self._thread_metadata_for_source(source, None))
            return "Result sent."
        return "This action is unavailable."

    # -- kanban notifier frontend ------------------------------------------------

    async def _hm_voice_task_notify(self, *, adapter: Any, sub: dict, task: Any,
                                    event_kind: str, event_payload: Any) -> bool:
        """Rich completion presentation for a voice-task subscription.

        Called by the kanban notifier in place of the plain-text ping when
        the subscription metadata carries the voice-task marker. Returns
        True when delivered here; False lets the plain ping stand.
        """
        metadata = sub.get("delivery_metadata") or {}
        if not metadata.get("voice_task") or event_kind not in _TERMINAL_KINDS:
            return False
        task_id = str(sub.get("task_id") or "")
        state = await asyncio.to_thread(read_voice_task, task_id) or {}
        status = state.get("status") or ("done" if event_kind == "completed" else event_kind)
        title = str(metadata.get("voice_title") or state.get("title") or task_id)
        result = str(state.get("result") or "")
        if not result and isinstance(event_payload, dict):
            result = str(event_payload.get("summary") or event_payload.get("reason")
                         or event_payload.get("error") or "")
        card = self._voice_task_store().cards.get(task_id)
        if card is None:
            card = VoiceCard(
                task_id=task_id, token=self._voice_task_store().new_token(),
                session_key=str(metadata.get("voice_session_key") or ""),
                chat_key=f"telegram:{sub.get('chat_id', '')}:"
                f"{sub.get('thread_id') or ''}",
                title=title, exact_words=str(metadata.get("voice_exact") or ""),
                cleaned=str(metadata.get("voice_cleaned") or ""),
                card_message_id=str(metadata.get("voice_card_message_id") or "") or None,
                voice_message_id=str(metadata.get("voice_message_id") or "") or None,
                created_at=float(metadata.get("voice_created_at") or time.time()),
                model=str(metadata.get("voice_model") or ""),
                provider=str(metadata.get("voice_provider") or ""))
            self._voice_task_store().register_card(card)
        if state:
            apply_card_state(card, state)
        # Blocked/stopped is resumable from the card, not finished; only
        # Done and Cancelled (archived) end the card for good.
        card.finished = status in {"done", "archived"}
        source = card.source or self._voice_source_from_sub(sub)
        card.source = source
        live = (f"Finished: {status_badge_word(status)}." if card.finished
                else f"{status_badge_word(status)} — Resume continues this "
                     "same task from its last step; Cancel is final.")
        await self._voice_render_card(card, status=status, result=result,
                                      live_state=live)
        if not card.finished and (card.poller is None or card.poller.done()):
            card.poller = asyncio.create_task(self._voice_card_poller(card))
        from gateway.task_end_line import task_end_line_enabled

        line = completion_task_end_line(
            enabled=task_end_line_enabled(self._voice_task_config(), "telegram"),
            title=title, status=status,
            elapsed_seconds=max(time.time() - card.created_at, 0.0),
            event_count=int(state.get("event_count") or 0))
        text = render_completion_text(title=title, status=status, result=result,
                                      task_end_line=line)
        await adapter.send(
            sub["chat_id"], text,
            reply_to=str(metadata.get("voice_message_id") or "") or None,
            metadata={"thread_id": sub["thread_id"]} if sub.get("thread_id") else None)
        return True

    @staticmethod
    def _voice_source_from_sub(sub: dict) -> Any:
        from gateway.session import SessionSource

        return SessionSource(
            platform=Platform.TELEGRAM, chat_id=str(sub.get("chat_id") or ""),
            chat_type=str(sub.get("chat_type") or "dm"),
            user_id=str(sub.get("user_id") or "") or None,
            thread_id=str(sub.get("thread_id") or "") or None)

    # -- rich send/edit through the Telegram adapter ------------------------------

    async def _voice_send_rich(self, source: Any, html_text: str, *,
                               reply_to: Optional[str] = None) -> Optional[str]:
        adapter = self._delivery_adapter_for(source)
        if adapter is None:
            return None
        send_rich = getattr(adapter, "_send_rich_ui", None)
        if callable(send_rich):
            try:
                response = await send_rich(
                    source, html_text, None,
                    reply_to=int(reply_to) if str(reply_to or "").isdecimal() else None)
                message_id = getattr(response, "id", None)
                return str(message_id) if message_id else None
            except Exception:
                logger.warning("voice-task rich send failed; plain fallback",
                               exc_info=True)
        result = await adapter.send(
            source.chat_id, _plain(html_text), reply_to=reply_to,
            metadata=self._thread_metadata_for_source(source, None))
        message_id = getattr(result, "message_id", None)
        return str(message_id) if message_id else None

    async def _voice_edit_rich(self, source: Any, message_id: str,
                               html_text: str) -> None:
        adapter = self._delivery_adapter_for(source)
        if adapter is None or not str(message_id).isdecimal():
            return
        request_fn = getattr(adapter, "_mtproto_rich_request", None)
        peer_fn = getattr(adapter, "_peer_for", None)
        if callable(request_fn) and callable(peer_fn):
            try:
                from plugins.platforms.telegram.mtproto_rich import edit_request

                await request_fn(edit_request(peer_fn(source.chat_id),
                                              int(message_id), html_text))
                return
            except Exception:
                logger.debug("voice-task rich edit failed", exc_info=True)
