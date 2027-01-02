"""Compression engine picker for the Telegram personal settings UI.

Profile-wide ``context.engine`` selection: the row lives on the personal
settings home card, this mixin owns the picker page and the switch.
Only the profile owner may open or use it; the switch persists through
the atomic config writer and takes effect on the next message (the
gateway's cached-agent signature carries ``context.engine``).
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from plugins.platforms.telegram.mtproto_rich import inline_markup

logger = logging.getLogger(__name__)


class CompressionEngineSettingsMixin:
    """Engine picker methods for ``TelegramPersonalSettingsUI`` (duck-typed host)."""

    @staticmethod
    def _compression_engine(home: str) -> str:
        """Profile-wide ``context.engine`` as the loader takes it.

        Same read as the other Telegram UI settings (raw config.yaml);
        an unset value, the legacy ``default`` placeholder, or an
        unreadable config reads as the built-in ``compressor``.
        """
        try:
            from hermes_cli.config import read_user_config_raw
            from plugins.context_engine import configured_engine

            return configured_engine(read_user_config_raw(Path(home) / "config.yaml"))
        except Exception:  # health: allow BLE001 -- an unreadable config reads as the built-in, never breaks settings
            return "compressor"

    @staticmethod
    def _compression_engine_options(home: str) -> tuple[list[str], str, bool]:
        """``(options, current, current_found)`` for the engine picker.

        The same list the dashboard and ``hermes plugins`` pickers offer:
        the built-in ``compressor`` first, then every discovered engine
        (bundled, user-installed and plugin-registered) the loader would
        run — a user engine parked in ``plugins.disabled`` is left out.
        A configured engine that is no longer discovered is appended so
        it never vanishes from the page; ``current_found`` says whether
        it was discovered. Discovery reads the profile home, so it runs
        under that home, not the launch profile's.
        """
        from gateway.run import _profile_runtime_scope

        current = CompressionEngineSettingsMixin._compression_engine(home)
        options = ["compressor"]
        try:
            from hermes_cli.plugins_cmd_toggle import _discover_context_engines
            from plugins.context_engine import is_turned_off

            with _profile_runtime_scope(Path(home)):
                options.extend(name for name, _desc in _discover_context_engines()
                               if not is_turned_off(name))
        except Exception:  # health: allow BLE001 -- a discovery failure leaves the built-in, never breaks settings
            logger.debug("Could not discover compression engines", exc_info=True)
        options = list(dict.fromkeys(options))
        current_found = current in options
        if not current_found:
            options.append(current)
        return options, current, current_found

    @staticmethod
    def _set_compression_engine(home: str, engine: str) -> None:
        """Persist ``context.engine`` using Hermes' fail-closed atomic config writer."""
        from hermes_cli.config import atomic_config_write, require_readable_config_before_write

        path = Path(home) / "config.yaml"
        cfg = require_readable_config_before_write(path)
        context = cfg.get("context")
        if not isinstance(context, dict):
            context = {}
            cfg["context"] = context
        context["engine"] = engine
        atomic_config_write(path, cfg)

    async def _show_compression_engine(self, state: dict[str, Any], note: str = "") -> None:
        """Compression engine picker: discovered engines, selected first.

        The selected engine leads the list, marked ``Selected`` in the
        table and ``✓`` on a success-styled button; every other engine
        reads ``Not selected`` with a plain button. A configured engine
        that discovery no longer finds stays listed, marked
        ``(not found)``, so the page never hides the current value.
        """
        state["control_action"] = "compression-engine"
        state["control_page"] = 0
        options, current, current_found = self._compression_engine_options(state["home"])
        names = [current, *(name for name in options if name != current)]
        state["compression_engine_names"] = names
        from plugins.platforms.telegram.mtproto_rich import rich_button
        from plugins.platforms.telegram.rich_ui import settings_page_html

        def label(name: str) -> str:
            return name if current_found or name != current else f"{name} (not found)"

        def engine_pill(index: int, name: str) -> str:
            selected = name == current
            return rich_button(label(name) + (" ✓" if selected else ""), kind="callback",
                               value=f"ps:{state['id']}:compression-engine-set:{index}",
                               style="success" if selected else None)

        rows = [
            (label(name), "Selected" if name == current else "Not selected",
             engine_pill(index, name))
            for index, name in enumerate(names)
        ]
        if note:
            rows.append(("Status", note, ""))
        text = settings_page_html(
            "Compression engine",
            "This setting applies to this profile. A change takes effect on the next message.",
            rows,
        )
        action = lambda value: f"ps:{state['id']}:{value}"
        choice_rows = [[
            (label(name) + (" ✓" if name == current else ""),
             action(f"compression-engine-set:{index}"),
             "success" if name == current else None),
        ] for index, name in enumerate(names)]
        choice_rows.extend([
            [("‹ Personal settings", action("home"), "primary")],
            [("Close", action("close"), "danger")],
        ])
        await self._edit(state, text, inline_markup(choice_rows))

    async def _set_compression_engine_from_callback(self, state: dict[str, Any], raw_index: str) -> None:
        """Owner-only engine switch: validate against fresh discovery, persist, re-render."""
        if not state.get("is_owner"):
            await self._render_home(state, note="Only the profile owner can change compression engine.")
            return
        try:
            name = state["compression_engine_names"][int(raw_index)]
        except (TypeError, ValueError, IndexError, KeyError):
            await self._show_compression_engine(state, "That compression engine is unavailable.")
            return
        options, current, _current_found = self._compression_engine_options(state["home"])
        if name == current:
            await self._show_compression_engine(state, f"Compression engine is {name}.")
            return
        if name not in options:
            await self._show_compression_engine(state, "That compression engine is unavailable.")
            return
        self._set_compression_engine(state["home"], name)
        await self._show_compression_engine(
            state, f"Compression engine set to {name}. It takes effect on the next message.")

    async def _open_compression_engine(self, state: dict[str, Any], source: Any) -> None:
        """Owner-only entry from the home row into the picker page."""
        if not state.get("is_owner"):
            await self._render_home(state, note="Only the profile owner can change compression engine.")
            return
        self._push_control_frame(source, state)
        await self._show_compression_engine(state)
