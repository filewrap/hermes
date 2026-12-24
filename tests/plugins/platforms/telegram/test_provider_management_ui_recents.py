"""Recent providers and models in the Telegram provider-management UI.

A Recent filter on the providers screen lists recently used providers,
newest first; a Recent toggle on a provider's model list lists only
that provider's recent models. Recents come from the profile config
(`_recent_providers` / `_recent_models`), written by every durable model
switch. A removed provider or model never appears as a dead entry.
"""

import pytest

from plugins.platforms.telegram.provider_management_ui import TelegramProviderManagementUI
from tests.plugins.platforms.telegram.test_provider_management_ui import (
    CallbackEvent, FakeAdapter, Source, _provider,
)


def _recent_buttons(markup):
    """(label, callback data) pairs for every keyboard button, in render order."""
    return [
        (button.text, button.type.data.decode("utf-8"))
        for row in markup.rows for button in row.buttons
    ]


def _write_recents(tmp_path, providers=None, models=None):
    lines = []
    if providers is not None:
        lines.append("_recent_providers:")
        lines += [f"  - {slug}" for slug in providers]
    if models is not None:
        lines.append("_recent_models:")
        for slug, names in models.items():
            lines.append(f"  {slug}:")
            lines += [f"    - {name}" for name in names]
    (tmp_path / "config.yaml").write_text("\n".join(lines) + "\n")


def _button_rows(markup):
    """Button labels per keyboard row, in render order."""
    return [[button.text for button in row.buttons] for row in markup.rows]


def _providers_state(ui, tmp_path, providers=None):
    """Providers-screen state: one api_key, one OAuth/login, one virtual/other."""
    if providers is None:
        providers = [
            _provider(),
            _provider(slug="nous", name="Nous", is_current=False,
                      is_profile_default=False, auth_type="oauth",
                      models=["model-x"], total_models=1,
                      default_model="model-x", profile_default_model="model-x"),
            _provider(slug="lmstudio", name="LM Studio", is_current=False,
                      is_profile_default=False, auth_type="virtual",
                      models=["m1"], total_models=1, default_model="m1",
                      profile_default_model="m1"),
        ]
    state = ui._new_state(
        Source(), providers, current_model="vendor/model-a",
        current_provider="openrouter", session_key="s", profile_home=tmp_path,
        view="providers",
    )
    state["message_id"] = "55"
    return state


@pytest.mark.asyncio
async def test_clear_search_hidden_until_a_query_is_active(tmp_path):
    """Clear search only appears once a search query is active; with no query
    the providers screen has no Clear search button at all."""
    ui = TelegramProviderManagementUI(FakeAdapter())
    state = _providers_state(ui, tmp_path)
    _, markup = ui._render(state)
    assert not any(label == "Clear search"
                   for row in _button_rows(markup) for label in row)
    state["search_query"] = "open"
    _, markup = ui._render(state)
    rows = _button_rows(markup)
    assert any(label == "Clear search" for row in rows for label in row)
    # Hybrid: Search keeps its full-width row, Clear search sits under it.
    assert ["Search providers"] in rows
    assert ["Clear search"] in rows


@pytest.mark.asyncio
async def test_providers_screen_rows_are_filters_first_search_last(tmp_path):
    """The control rows run All/API keys, then OAuth/Host-virtual, then the
    search row at the bottom."""
    ui = TelegramProviderManagementUI(FakeAdapter())
    state = _providers_state(ui, tmp_path)
    _, markup = ui._render(state)
    rows = _button_rows(markup)
    assert rows[0] == ["All", "API keys · 1"]
    # Hybrid: long filter labels stand full-width instead of pairing.
    assert rows[1] == ["OAuth / login · 1"]
    assert rows[2] == ["Host / virtual · 1"]
    assert rows[3] == ["Search providers"]


@pytest.mark.asyncio
async def test_recent_button_moves_to_search_row_when_recents_exist(tmp_path):
    """Recent leaves the filter row and rides under the search row; with an
    active query Clear search pairs with Recent under the big Search row."""
    ui = TelegramProviderManagementUI(FakeAdapter())
    state = _providers_state(ui, tmp_path)
    _write_recents(tmp_path, providers=["nous", "openrouter"])
    _, markup = ui._render(state)
    rows = _button_rows(markup)
    assert rows[0] == ["All", "API keys · 1"]
    assert ["Search providers"] in rows
    assert ["Recent"] in rows
    state["search_query"] = "nous"
    _, markup = ui._render(state)
    rows = _button_rows(markup)
    assert ["Search providers"] in rows
    assert ["Clear search", "Recent"] in rows


@pytest.mark.asyncio
async def test_clear_search_tap_clears_query_and_hides_again(tmp_path):
    """Tapping Clear search clears the query, and the button is gone on the
    next render."""
    ui = TelegramProviderManagementUI(FakeAdapter())
    state = _providers_state(ui, tmp_path)
    state["search_query"] = "open"
    _, markup = ui._render(state)
    clear = next(data for label, data in _recent_buttons(markup)
                 if label == "Clear search")
    assert await ui.handle_callback(CallbackEvent(55), Source(), clear)
    _, markup = ui._render(state)
    assert not any(label == "Clear search"
                   for row in _button_rows(markup) for label in row)


@pytest.mark.asyncio
async def test_recent_filter_lists_recent_providers_newest_first(tmp_path):
    """The providers screen offers a Recent filter listing recently used
    providers newest first; a removed provider never appears as a dead row,
    and the full list is unchanged."""
    ui = TelegramProviderManagementUI(FakeAdapter())
    providers = [
        _provider(),
        _provider(slug="nous", name="Nous", is_current=False, is_profile_default=False,
                  models=["model-x"], total_models=1, default_model="model-x",
                  profile_default_model="model-x"),
        _provider(slug="nvidia", name="Nvidia", is_current=False, is_profile_default=False,
                  models=["n1"], total_models=1, default_model="n1",
                  profile_default_model="n1"),
    ]
    state = ui._new_state(
        Source(), providers, current_model="vendor/model-a",
        current_provider="openrouter", session_key="s", profile_home=tmp_path,
        view="providers",
    )
    state["message_id"] = "55"
    _, markup = ui._render(state)
    assert not any(label.startswith("Recent") for label, _ in _recent_buttons(markup))
    _write_recents(tmp_path, providers=["nvidia", "openrouter", "gone-provider"])
    _, markup = ui._render(state)
    recent = next(data for label, data in _recent_buttons(markup)
                  if label.startswith("Recent"))
    assert recent.endswith(":filter:recent")
    assert await ui.handle_callback(CallbackEvent(55), Source(), recent)
    assert state["filter"] == "recent"
    _, markup = ui._render(state)
    listed = [(label, data) for label, data in _recent_buttons(markup)
              if ":provider:" in data]
    assert [label for label, _ in listed] == ["Nvidia · Missing", "Current · OpenRouter · Missing"]
    assert listed[0][1].endswith(":provider:2")
    assert listed[1][1].endswith(":provider:0")
    # Every callback rotates the state id, so the All button must be read
    # fresh from the re-rendered card, like a real second tap.
    all_data = next(data for label, data in _recent_buttons(markup) if label == "All")
    assert await ui.handle_callback(CallbackEvent(55), Source(), all_data)
    assert state["filter"] == "all"
    _, markup = ui._render(state)
    listed = [(label, data) for label, data in _recent_buttons(markup)
              if ":provider:" in data]
    assert [label for label, _ in listed] == [
        "Current · OpenRouter · Missing", "Nous · Missing", "Nvidia · Missing"]


@pytest.mark.asyncio
async def test_recent_models_toggle_lists_only_that_providers_recents(tmp_path):
    """A provider's model list offers a Recent toggle listing only that
    provider's recent models, newest first; other providers' recents never
    leak in, and tapping one routes through the existing select action."""
    ui = TelegramProviderManagementUI(FakeAdapter())
    providers = [
        _provider(slug="nvidia", name="Nvidia", is_current=False, is_profile_default=False,
                  models=["n1", "n2", "n3"], total_models=3, default_model="n1",
                  profile_default_model="n1"),
        _provider(slug="nous", name="Nous", is_current=True,
                  models=["nx"], total_models=1, default_model="nx",
                  profile_default_model="nx"),
    ]
    state = ui._new_state(
        Source(), providers, current_model="nx",
        current_provider="nous", session_key="s", profile_home=tmp_path,
        view="models", selected_provider="nvidia",
    )
    state["message_id"] = "55"
    _, markup = ui._render(state)
    assert not any(label == "Recent" for label, _ in _recent_buttons(markup))
    _write_recents(tmp_path, models={"nvidia": ["n3", "n1"], "nous": ["nx"]})
    _, markup = ui._render(state)
    recent = next(data for label, data in _recent_buttons(markup) if label == "Recent")
    assert recent.endswith(":recent-models")
    assert await ui.handle_callback(CallbackEvent(55), Source(), recent)
    assert state.get("recent_models_only") == {"nvidia": True}
    _, markup = ui._render(state)
    selects = [(label, data) for label, data in _recent_buttons(markup)
               if ":select:" in data]
    assert [label for label, _ in selects] == ["n3", "n1"]
    assert selects[0][1].endswith(":select:2")
    assert selects[1][1].endswith(":select:0")
    # Every callback rotates the state id, so the Recent button must be read
    # fresh from the re-rendered card, like a real second tap.
    recent = next(data for label, data in _recent_buttons(markup) if label == "Recent")
    assert await ui.handle_callback(CallbackEvent(55), Source(), recent)
    assert state.get("recent_models_only") == {}
    _, markup = ui._render(state)
    selects = [(label, data) for label, data in _recent_buttons(markup)
               if ":select:" in data]
    assert [label for label, _ in selects] == ["n1", "n2", "n3"]


@pytest.mark.asyncio
async def test_recent_toggle_never_leaks_to_another_provider_and_back_clears_it(tmp_path):
    """A Recent toggle on one provider's list never filters another provider's
    list, and Back drops the filter: reopening the first provider lists
    everything again. Before this fix the toggle was one global flag, so a
    provider with no recent models showed an empty list with no Recent
    button to turn it off."""
    ui = TelegramProviderManagementUI(FakeAdapter())
    providers = [
        _provider(slug="nvidia", name="Nvidia", is_current=True,
                  models=["n1", "n2", "n3"], total_models=3, default_model="n1",
                  profile_default_model="n1"),
        _provider(slug="kilo", name="Kilo Gateway", is_current=False,
                  is_profile_default=False,
                  models=["k1", "k2"], total_models=2, default_model="k1",
                  profile_default_model="k1"),
    ]
    state = ui._new_state(
        Source(), providers, current_model="n0",
        current_provider="nvidia", session_key="s", profile_home=tmp_path,
        view="models", selected_provider="nvidia",
    )
    # n0 is not in the catalog, so no label carries the "Current · " prefix
    # and the assertions below read the recents filter, not the prefix rule.
    state["message_id"] = "55"
    _write_recents(tmp_path, models={"nvidia": ["n3", "n1"]})
    _, markup = ui._render(state)
    recent = next(data for label, data in _recent_buttons(markup) if label == "Recent")
    assert await ui.handle_callback(CallbackEvent(55), Source(), recent)
    assert state.get("recent_models_only") == {"nvidia": True}
    _, markup = ui._render(state)
    selects = [label for label, data in _recent_buttons(markup) if ":select:" in data]
    assert selects == ["n3", "n1"]
    # Kilo has no recent models: its list is whole, with no Recent button
    # and no misleading "no match for the search" line.
    state.update(view="models", selected_provider="kilo", page=0)
    content, markup = ui._render(state)
    selects = [label for label, data in _recent_buttons(markup) if ":select:" in data]
    assert selects == ["k1", "k2"]
    assert "No model IDs match the search." not in content
    assert not any(label == "Recent" for label, _ in _recent_buttons(markup))
    # Back on nvidia: the toggle is still on for nvidia alone.
    state.update(view="models", selected_provider="nvidia", page=0)
    _, markup = ui._render(state)
    selects = [label for label, data in _recent_buttons(markup) if ":select:" in data]
    assert selects == ["n3", "n1"]
    # Back drops the filter: reopening nvidia lists everything.
    back = next(data for label, data in _recent_buttons(markup) if label == "Back")
    assert await ui.handle_callback(CallbackEvent(55), Source(), back)
    assert state.get("recent_models_only") == {}
    assert state["view"] == "providers"
    state.update(view="models", selected_provider="nvidia", page=0)
    _, markup = ui._render(state)
    selects = [label for label, data in _recent_buttons(markup) if ":select:" in data]
    assert selects == ["n1", "n2", "n3"]


@pytest.mark.asyncio
async def test_recent_empty_list_names_recents_not_the_search(tmp_path):
    """When the recents-only filter leaves nothing — the provider's recent
    models are all gone from the catalog — the empty line names the recents
    filter instead of claiming no model IDs match a search nobody typed."""
    (tmp_path / "config.yaml").write_text(
        "_recent_models:\n  openrouter:\n    - gone-model\n")
    ui = TelegramProviderManagementUI(FakeAdapter())
    state = ui._new_state(
        Source(), [_provider(models=["vendor/model-a", "vendor/model-b"], total_models=2)],
        current_model="vendor/model-a", current_provider="openrouter",
        session_key="s", profile_home=tmp_path, view="models", selected_provider="openrouter",
    )
    state["message_id"] = "55"
    _, markup = ui._render(state)
    recent = next(data for label, data in _recent_buttons(markup) if label == "Recent")
    assert await ui.handle_callback(CallbackEvent(55), Source(), recent)
    content, markup = ui._render(state)
    selects = [label for label, data in _recent_buttons(markup) if ":select:" in data]
    assert selects == []
    assert "No recent models for this provider." in content
    assert "No model IDs match the search." not in content
