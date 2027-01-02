"""Debate settings screen for the Telegram personal settings UI (V3 item 8).

The Beta row on the settings home card opens this screen: header and
description, the For/Against fighting models explained in plain lines,
Modify For / Modify Against buttons, Back, and Close (red). Modify opens a
full provider-first-then-model selection — every provider the model picker
knows, not only the current one — with a typed-model fallback for providers
whose catalog lists no models. Saving writes ``debate.for`` /
``debate.against`` in the profile config (see :mod:`gateway.debate`).
"""

from __future__ import annotations

import asyncio
import logging
from html import escape
from pathlib import Path
from typing import Any

from plugins.platforms.telegram.mtproto_rich import inline_markup, rich_button

logger = logging.getLogger(__name__)

_PAGE_SIZE = 8
_SIDE_LABEL = {"for": "For", "against": "Against"}


class DebateSettingsMixin:
    """Debate screen methods for ``TelegramPersonalSettingsUI`` (duck-typed host)."""

    @staticmethod
    def _debate_settings(home: str):
        from gateway.debate import debate_settings

        return debate_settings(home)

    async def _open_debate(self, state: dict[str, Any], source: Any) -> None:
        if not state.get("is_owner"):
            await self._render_home(
                state, note="Only the profile owner can change the debate models.")
            return
        self._push_control_frame(source, state)
        await self._show_debate(state)

    async def _show_debate(self, state: dict[str, Any], note: str = "") -> None:
        state["control_action"] = "debate"
        state["control_page"] = 0
        settings = self._debate_settings(state["home"])
        badge = rich_button(
            "Ready" if settings.ready else "Not set", kind="disabled",
            style="success" if settings.ready else "danger")

        def side_line(side: str) -> str:
            route = settings.route_for(side)
            if route.configured:
                return (f"<p>The <b>{_SIDE_LABEL[side]}</b> side is argued by "
                        f"<b>{escape(route.model)}</b> on "
                        f"<b>{escape(route.provider)}</b>.</p>")
            return (f"<p>The <b>{_SIDE_LABEL[side]}</b> side has no model yet — "
                    f"use Modify {_SIDE_LABEL[side]} to choose a provider "
                    "first, then a model.</p>")

        judge = settings.judge_route
        judge_line = (
            f"<p>The verdict is written by <b>{escape(judge.model)}</b> on "
            f"<b>{escape(judge.provider)}</b>.</p>" if judge.configured else
            "<p>The verdict is written by your main model.</p>")
        lines = [
            f"<h1>Two-Brain Debate {badge}</h1>",
            "<p>Two pinned models argue a topic — one For, one Against — "
            f"over {settings.rounds} rounds, and a judge gives the verdict. "
            "The fighters see only the topic and the previous rounds: no "
            "memory, no tools, no web search. Start one with "
            "/debate &lt;topic&gt;, or ask in plain words and the debate "
            "tool runs it. The live card is edited after every speech, and "
            "the transcript and verdict are saved and linked from the card.</p>",
            side_line("for"),
            side_line("against"),
            judge_line,
        ]
        if note:
            lines.append(f"<p>{escape(note)}</p>")
        action = lambda value: f"ps:{state['id']}:{value}"
        rows = [
            [("Modify For", action("debate-modify:for"), "primary"),
             ("Modify Against", action("debate-modify:against"), "primary")],
            [("‹ Back", action("home"), "primary")],
            [("Close", action("close"), "danger")],
        ]
        await self._edit(state, "".join(lines), inline_markup(rows))

    async def _debate_providers(self, state: dict[str, Any], source: Any) -> list[dict]:
        """Provider+model catalog, cached on the state for the picker pages."""
        cached = state.get("debate_providers")
        if isinstance(cached, list):
            return cached
        try:
            from plugins.platforms.telegram.telegram_management import _list_models

            providers = await _list_models(self.adapter, source)
        except Exception:
            logger.warning("Could not load provider catalog for debate picker",
                           exc_info=True)
            providers = []
        providers = [item for item in providers if str(item.get("slug") or "").strip()]
        state["debate_providers"] = providers
        return providers

    async def _modify_debate_side(self, state: dict[str, Any], source: Any,
                                  side: str, page: int = 0) -> None:
        """Provider page of the Modify flow (full selection, any provider)."""
        if not state.get("is_owner"):
            await self._render_home(
                state, note="Only the profile owner can change the debate models.")
            return
        if side not in _SIDE_LABEL:
            await self._show_debate(state)
            return
        providers = await self._debate_providers(state, source)
        current = self._debate_settings(state["home"]).route_for(side)
        pages = max(1, (len(providers) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        action = lambda value: f"ps:{state['id']}:{value}"
        rows = []
        for index, item in enumerate(
                providers[page * _PAGE_SIZE:(page + 1) * _PAGE_SIZE],
                start=page * _PAGE_SIZE):
            slug = str(item.get("slug") or "")
            name = str(item.get("name") or slug)
            marker = "✓ " if slug.lower() == current.provider else ""
            rows.append([(f"{marker}{name}"[:40],
                          action(f"debate-provider:{side}:{index}"),
                          "success" if marker else None)])
        nav = []
        if page:
            nav.append(("‹ Previous", action(f"debate-providers:{side}:{page - 1}"),
                        "primary"))
        if page + 1 < pages:
            nav.append(("Next ›", action(f"debate-providers:{side}:{page + 1}"),
                        "primary"))
        if nav:
            rows.append(nav)
        rows.append([("‹ Back", action("debate"), "primary")])
        rows.append([("Close", action("close"), "danger")])
        body = (
            f"<h1>Modify {_SIDE_LABEL[side]} — choose a provider</h1>"
            f"<p>The {_SIDE_LABEL[side]} side will argue with a model from "
            "the provider you pick here. Every provider is listed, not only "
            "the one your main model uses.</p>"
            + (f"<p><i>Page {page + 1} of {pages} · {len(providers)} providers</i></p>"
               if providers else
               "<p>No providers could be loaded. Check the Providers screen, "
               "then reopen this page.</p>"))
        await self._edit(state, body, inline_markup(rows))

    async def _debate_provider_models(self, state: dict[str, Any], source: Any,
                                      side: str, provider_index: int,
                                      page: int = 0) -> None:
        """Model page for the chosen provider, plus a typed-model fallback."""
        if not state.get("is_owner") or side not in _SIDE_LABEL:
            await self._show_debate(state)
            return
        providers = await self._debate_providers(state, source)
        if not 0 <= provider_index < len(providers):
            await self._modify_debate_side(state, source, side)
            return
        item = providers[provider_index]
        slug = str(item.get("slug") or "")
        name = str(item.get("name") or slug)
        models = [str(model) for model in (item.get("models") or []) if str(model).strip()]
        current = self._debate_settings(state["home"]).route_for(side)
        pages = max(1, (len(models) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        action = lambda value: f"ps:{state['id']}:{value}"
        rows = []
        for index, model in enumerate(
                models[page * _PAGE_SIZE:(page + 1) * _PAGE_SIZE],
                start=page * _PAGE_SIZE):
            marker = "✓ " if (slug.lower() == current.provider
                              and model == current.model) else ""
            rows.append([(f"{marker}{model}"[:48],
                          action(f"debate-model:{side}:{provider_index}:{index}"),
                          "success" if marker else None)])
        nav = []
        if page:
            nav.append(("‹ Previous",
                        action(f"debate-models:{side}:{provider_index}:{page - 1}"),
                        "primary"))
        if page + 1 < pages:
            nav.append(("Next ›",
                        action(f"debate-models:{side}:{provider_index}:{page + 1}"),
                        "primary"))
        if nav:
            rows.append(nav)
        rows.append([("Type model name",
                      action(f"debate-type-model:{side}:{provider_index}"), None)])
        rows.append([("‹ Providers", action(f"debate-modify:{side}"), "primary")])
        rows.append([("Close", action("close"), "danger")])
        body = (
            f"<h1>Modify {_SIDE_LABEL[side]} — choose a model</h1>"
            f"<p>Provider: <b>{escape(name)}</b>. Pick the model that will "
            f"argue the {_SIDE_LABEL[side]} side"
            + (f", or type its exact name.</p><p><i>Page {page + 1} of {pages} "
               f"· {len(models)} models</i></p>" if models else
               ". This provider lists no models here, so type the exact "
               "model name.</p>"))
        await self._edit(state, body, inline_markup(rows))

    async def _save_debate_model(self, state: dict[str, Any], source: Any,
                                 side: str, provider_index: int,
                                 model_index: int) -> None:
        providers = await self._debate_providers(state, source)
        try:
            item = providers[provider_index]
            model = str(item["models"][model_index])
            provider = str(item["slug"])
        except (IndexError, KeyError, TypeError):
            await self._modify_debate_side(state, source, side)
            return
        await self._apply_debate_route(state, side, provider, model)

    async def _apply_debate_route(self, state: dict[str, Any], side: str,
                                  provider: str, model: str) -> None:
        from gateway.debate import set_debate_route

        await asyncio.to_thread(set_debate_route, state["home"], side, provider, model)
        await self._show_debate(
            state,
            f"The {_SIDE_LABEL[side]} side is now argued by {model} on {provider}.")

    async def _type_debate_model(self, state: dict[str, Any], source: Any,
                                 side: str, provider_index: int) -> None:
        """Arm the next owner message as the exact model name."""
        if not state.get("is_owner") or side not in _SIDE_LABEL:
            await self._show_debate(state)
            return
        providers = await self._debate_providers(state, source)
        if not 0 <= provider_index < len(providers):
            await self._modify_debate_side(state, source, side)
            return
        provider = str(providers[provider_index].get("slug") or "")
        state["pending_mode"] = "debate-model"
        state["debate_pending"] = {"side": side, "provider": provider}
        self._pending[self._pending_key(Path(state["home"]), source)] = {
            "state_id": state["id"], "mode": "debate-model"}
        text = (
            f"# Modify {_SIDE_LABEL[side]} — model name\n\n"
            f"*Send the exact model name on {provider}, for example "
            "`provider/model-id`. Choose Cancel or send `/cancel` to keep "
            "the current model.*")
        await self._edit(state, text, inline_markup(
            [[("Cancel", f"ps:{state['id']}:debate", "danger")]]))

    async def _save_typed_debate_model(self, state: dict[str, Any], source: Any,
                                       text: str) -> bool:
        """Consume the owner's typed model name; True when handled."""
        pending = state.get("debate_pending") or {}
        side, provider = pending.get("side"), pending.get("provider")
        model = str(text or "").strip()
        if side not in _SIDE_LABEL or not provider or not model:
            await self._edit(
                state,
                "# Model name\n\n*That was empty. Send the exact model name, "
                "or `/cancel`.*",
                inline_markup([[("Cancel", f"ps:{state['id']}:debate", "danger")]]))
            return True
        self._cancel_pending(state, source)
        state.pop("debate_pending", None)
        await self._apply_debate_route(state, side, provider, model)
        return True
