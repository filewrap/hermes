"""Model-picker filters for the Telegram provider-management UI.

A Filter button on one provider's model list narrows the visible models to
free models, stealth models, or a context-window bucket. The filter is
scoped to the provider currently open — it can only ever restrict that
provider's list, never show models from another provider.

The free filter reuses the same data as the green free markers
(``_is_free_model``); the stealth filter matches "stealth" in the model
ID; the context buckets resolve through the local
models.dev cache (``agent.models_dev.lookup_models_dev_context``, no
network), which is the published plugin seam for "context window for a
model".
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable, Optional

from plugins.platforms.telegram.provider_management_ui_text import _is_free_model

logger = logging.getLogger(__name__)

_K = 1024

# (key, button label, catalog label), in the order the buttons render.
FILTERS: tuple[tuple[str, str, str], ...] = (
    ("free", "Free", "Free"),
    ("stealth", "Stealth", "Stealth"),
    ("ctx-256k", "256k", "256k context"),
    ("ctx-512k", "512k", "512k context"),
    ("ctx-512k-plus", "512k+", "512k+ context"),
    ("ctx-1m", "1M", "1M context"),
    ("ctx-2m", "2M", "2M context"),
    ("ctx-4m", "4M", "4M context"),
)

FILTER_KEYS = frozenset(key for key, _button_label, _catalog_label in FILTERS)


def bucket_for_context(context: Optional[int]) -> Optional[str]:
    """Context-window bucket for a model, or None when unknown.

    The buckets partition (0, infinity): 256k holds up to 256k tokens,
    512k up to 512k, 512k+ up to (not including) 1M, 1M up to (not
    including) 2M, 2M up to (not including) 4M, 4M everything at or
    above 4M.
    """
    if context is None or context <= 0:
        return None
    if context <= 256 * _K:
        return "ctx-256k"
    if context <= 512 * _K:
        return "ctx-512k"
    if context < 1024 * _K:
        return "ctx-512k-plus"
    if context < 2048 * _K:
        return "ctx-1m"
    if context < 4096 * _K:
        return "ctx-2m"
    return "ctx-4m"


def filter_button_label(filter_key: str) -> str:
    """Short label for a filter key (filter buttons, Filter button)."""
    for key, button_label, _catalog_label in FILTERS:
        if key == filter_key:
            return button_label
    return ""


def filter_catalog_label(filter_key: str) -> str:
    """Catalog-text label for a filter key ("- Filter: 256k context")."""
    for key, _button_label, catalog_label in FILTERS:
        if key == filter_key:
            return catalog_label
    return ""


def _default_context(provider_slug: str, model_id: str) -> Optional[int]:
    """Context window from the local models.dev cache; None when unknown.

    No network: the lookup reads the disk cache only
    (``allow_network=False``), so a render loop stays cheap once the
    registry cache is warm. A lookup failure reads as "unknown", never
    as an error the picker has to surface.
    """
    try:
        from agent.models_dev import lookup_models_dev_context

        return lookup_models_dev_context(provider_slug, model_id, allow_network=False)
    except Exception:
        logger.debug("Could not read models.dev context for %s", model_id, exc_info=True)
        return None


def model_matches_filter(
    model_id: str, *, provider_slug: str, filter_key: Optional[str],
    context_fn: Optional[Callable[[str, str], Optional[int]]] = None,
) -> bool:
    """True when a model passes the active filter; no filter matches all.

    ``context_fn`` resolves (provider_slug, model_id) -> context tokens;
    the models.dev lookup is the default. Unknown filter keys match
    nothing — the callback only ever stores a validated key.
    """
    if filter_key is None:
        return True
    if filter_key == "free":
        return _is_free_model(model_id)
    if filter_key == "stealth":
        return "stealth" in str(model_id or "").casefold()
    if filter_key in FILTER_KEYS:
        resolve = context_fn or _default_context
        return bucket_for_context(resolve(provider_slug, model_id)) == filter_key
    return False


def active_model_filter(state: dict, provider_slug: str) -> Optional[str]:
    """The active model filter key, or None.

    A filter binds to the provider it was set on (``model_filter_provider``);
    opening another provider drops it by construction, so a filter can never
    leak across providers.
    """
    filter_key = state.get("model_filter")
    if filter_key not in FILTER_KEYS:
        return None
    if state.get("model_filter_provider") != provider_slug:
        return None
    return filter_key


def apply_model_filter(
    state: dict, provider: dict, models: list, filtered_indices: list, *,
    enabled: bool,
    context_fn: Optional[Callable[[str, str], Optional[int]]] = None,
) -> tuple[Optional[str], list]:
    """Restrict the search-matched indices to the active filter.

    Returns (active filter key or None, restricted indices). Filters off or
    no active filter returns the indices unchanged.
    """
    if not enabled:
        return None, filtered_indices
    active = active_model_filter(state, provider["slug"])
    if active is None:
        return None, filtered_indices
    return active, [
        index for index in filtered_indices
        if model_matches_filter(
            models[index], provider_slug=provider["slug"], filter_key=active,
            context_fn=context_fn,
        )
    ]


def model_filter_button(
    state_id: int, *, panel_open: bool, active_key: Optional[str],
) -> tuple[str, str, Optional[str]]:
    """The Filter context button for the bottom of the models card.

    One button does both jobs: Filter opens the panel, and pressing it
    again while a filter is active clears the filter and closes the
    panel — there is no separate Clear filter button. The caller packs
    it dynamically with Search, Recent and Refresh.
    """
    label = "Filter" if active_key is None else f"Filter: {filter_button_label(active_key)}"
    return (label, f"pv:{state_id}:model-filter", "primary" if panel_open else None)


def model_filter_panel_rows(
    state_id: int, *, active_key: Optional[str],
) -> list[list[tuple[str, str, Optional[str]]]]:
    """Open Filter panel rows: filter buttons in rows of three (short
    labels, never cut) with the active one marked primary."""
    rows: list[list[tuple[str, str, Optional[str]]]] = []
    button_row: list[tuple[str, str, Optional[str]]] = []
    for key, button_label, _catalog_label in FILTERS:
        button_row.append((
            button_label,
            f"pv:{state_id}:model-filter-value:{key}",
            "primary" if key == active_key else None,
        ))
        if len(button_row) == 3:
            rows.append(button_row)
            button_row = []
    if button_row:
        rows.append(button_row)
    return rows


def handle_model_filter_callback(
    state: dict, provider: Optional[dict], action: str, value: str,
) -> None:
    """Apply a model-filter callback to the card state.

    ``model-filter`` is the one button: it opens the panel, and pressing
    it again while a filter is active clears the filter AND closes the
    panel. ``model-filter-value:<key>`` applies a filter with a
    ``Filter applied: X`` notice (a repeat tap, or the legacy ``clear``
    value from an old card, clears it). One filter at a time; a second
    value replaces the first. Raises ValueError on misuse (wrong view,
    filters off, unknown key) — the caller renders the safe error card.
    """
    if state.get("view") != "models" or provider is None:
        raise ValueError("Model filters are only available on a provider model list")
    active = active_model_filter(state, provider["slug"])
    if action == "model-filter":
        if active is not None:
            state["model_filter"] = None
            state.pop("model_filter_provider", None)
            state["show_model_filters"] = False
            state["page"] = 0
            state["notice"] = "Filter cleared."
        else:
            state["show_model_filters"] = not state.get("show_model_filters", False)
        return
    if action != "model-filter-value":
        raise ValueError("unsupported model filter action")
    if not model_picker_filters_enabled(str(state.get("profile_home") or "")):
        raise ValueError("Model picker filters are off for this profile")
    selected = value.casefold()
    if selected == "clear" or selected == active:
        state["model_filter"] = None
        state.pop("model_filter_provider", None)
        state["show_model_filters"] = False
        state["page"] = 0
        state["notice"] = "Filter cleared."
    elif selected in FILTER_KEYS:
        state["model_filter"] = selected
        state["model_filter_provider"] = provider["slug"]
        state["page"] = 0
        state["notice"] = f"Filter applied: {filter_catalog_label(selected)}"
    else:
        raise ValueError("unsupported model filter")


def model_picker_filters_enabled(home: str) -> bool:
    """Whether the model-picker Filter shows for a profile; on by default.

    Only an explicit ``platforms.telegram.model_picker_filters: false``
    in that profile's config.yaml turns it off. Default-on is load-bearing
    for groups: a group card runs under the group's own (allowgc) profile
    home, whose config never received the toggle the owner flipped in DM
    under the main profile, so an opt-in read hid the Filter in every
    group while DM showed it. Same raw-config read as the other Telegram
    toggles (no merged-config dependency).
    """
    if not str(home or "").strip():
        return True
    try:
        from hermes_cli.config import read_user_config_raw

        config = read_user_config_raw(Path(home) / "config.yaml")
        platforms = config.get("platforms") if isinstance(config, dict) else None
        telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
        if not isinstance(telegram, dict) or "model_picker_filters" not in telegram:
            return True
        return bool(telegram.get("model_picker_filters"))
    except Exception:
        logger.debug("Could not read model-picker-filters setting", exc_info=True)
        return True
