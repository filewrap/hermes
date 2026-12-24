"""Model-change notice line: one compact line from the exact catalog entry.

Provider/model are the route in effect; window/price/capabilities come only
from that model's catalog row. Unknown fields are omitted, never guessed —
including the synthesized unknown-model template behind override-only
records (``catalog_known=False``).
"""

from unittest.mock import patch

from agent.models_dev import (
    ModelInfo,
    format_model_notice_line,
    get_model_info,
    split_model_notice_line,
)

REGISTRY = {
    "anthropic": {
        "id": "anthropic",
        "name": "Anthropic",
        "models": {
            "claude-sonnet-4-6": {
                "id": "claude-sonnet-4-6",
                "limit": {"context": 1_000_000, "output": 64_000},
                "cost": {"input": 3, "output": 15},
                "reasoning": True,
                "tool_call": True,
                "attachment": True,
                "modalities": {"input": ["text", "image", "pdf"], "output": ["text"]},
            },
            "claude-haiku-4-5": {
                "id": "claude-haiku-4-5",
                "limit": {"context": 200_000, "output": 64_000},
                "cost": {"input": 1, "output": 5},
                "reasoning": True,
                "tool_call": True,
                "attachment": True,
                "modalities": {"input": ["text", "image", "pdf"], "output": ["text"]},
            },
        },
    },
}


def _info(model_id):
    with patch("agent.models_dev.fetch_models_dev", return_value=REGISTRY):
        return get_model_info("anthropic", model_id)


def test_notice_line_exact_for_known_catalog_model():
    info = _info("claude-sonnet-4-6")
    assert info is not None and info.catalog_known
    assert format_model_notice_line("Anthropic", "claude-sonnet-4-6", info) == (
        "Anthropic · `claude-sonnet-4-6` · 1M context · $3/$15 per 1M · "
        "reasoning, tools, vision, PDF"
    )


def test_notice_line_shows_the_new_model_not_its_neighbour():
    line_a = format_model_notice_line("Anthropic", "claude-sonnet-4-6", _info("claude-sonnet-4-6"))
    line_b = format_model_notice_line("Anthropic", "claude-haiku-4-5", _info("claude-haiku-4-5"))
    assert "200k context" in line_b and "$1/$5 per 1M" in line_b
    assert "claude-sonnet-4-6" not in line_b and "1M context" not in line_b
    assert line_a != line_b


def test_unknown_model_omits_window_price_and_capabilities():
    assert format_model_notice_line("Custom", "mystery-model", None) == (
        "Custom · `mystery-model`"
    )


def test_override_only_record_never_shows_synthesized_template():
    """An override-only model parses over the unknown template (200k/tools);
    the notice must not present those defaults as catalog facts."""
    overrides = {"925llm": {"deepseek-v4.1-flash": {"context_window": 1_000_000}}}
    with patch("agent.models_dev._load_model_overrides", return_value=overrides), \
            patch("agent.models_dev.fetch_models_dev", return_value={}):
        info = get_model_info("925llm", "deepseek-v4.1-flash")
    assert info is not None and not info.catalog_known
    assert format_model_notice_line("925llm", "deepseek-v4.1-flash", info) == (
        "925llm · `deepseek-v4.1-flash`"
    )


def test_known_model_with_unknown_fields_omits_them():
    info = ModelInfo(id="m", name="M", family="f", provider_id="p")
    line = format_model_notice_line("Provider", "m", info)
    assert line == "Provider · `m` · basic"
    assert "$" not in line and "context" not in line


def test_zero_price_is_omitted_not_shown_as_free():
    info = ModelInfo(
        id="m", name="M", family="f", provider_id="p",
        context_window=128_000, tool_call=True, cost_input=0.0, cost_output=0.0,
    )
    assert format_model_notice_line("Provider", "m", info) == (
        "Provider · `m` · 128k context · tools"
    )


def test_one_sided_price_omits_the_unknown_zero_side():
    """A zero rate is unknown, not free: never render '$0/$15'."""
    out_only = ModelInfo(
        id="m", name="M", family="f", provider_id="p",
        tool_call=True, cost_input=0.0, cost_output=15.0,
    )
    line = format_model_notice_line("Provider", "m", out_only)
    assert "$15 out per 1M" in line and "$0" not in line
    in_only = ModelInfo(
        id="m", name="M", family="f", provider_id="p",
        tool_call=True, cost_input=3.0, cost_output=0.0,
    )
    line = format_model_notice_line("Provider", "m", in_only)
    assert "$3 in per 1M" in line and "$0" not in line


def test_tiered_only_price_shows_lowest_tier_as_floor():
    info = ModelInfo(
        id="m", name="M", family="f", provider_id="p", tool_call=True,
        cost_tiered_pricing=(
            {"input": 6, "output": 22.5, "range": (200_000,)},
            {"input": 3, "output": 15, "range": (0, 200_000)},
        ),
    )
    assert "from $3/$15 per 1M" in format_model_notice_line("Provider", "m", info)


def test_effective_and_pinned_windows_outrank_catalog():
    info = _info("claude-sonnet-4-6")
    capped = format_model_notice_line(
        "Anthropic", "claude-sonnet-4-6", info, context_window=272_000)
    assert "272k context" in capped and "1M context" not in capped
    pinned = format_model_notice_line(
        "Anthropic", "claude-sonnet-4-6", info,
        context_window=128_000, context_pinned=True)
    assert "128k context (pinned)" in pinned


def test_split_lifts_the_one_blockquote_line():
    confirmation = (
        "Model switched to `claude-sonnet-4-6`\n"
        "> Anthropic · `claude-sonnet-4-6` · 1M context\n"
        "_(session only)_"
    )
    line, rest = split_model_notice_line(confirmation)
    assert line == "Anthropic · `claude-sonnet-4-6` · 1M context"
    assert rest == "Model switched to `claude-sonnet-4-6`\n_(session only)_"
    assert split_model_notice_line("Error: no such model") == (None, "Error: no such model")
