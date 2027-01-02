"""Fork-only remainder of the compaction-status suite.

Upstream replaced this file with
``tests/agent/compaction/test_compaction_r5_tui_cli_properties/test_tui_server_properties.py``
(progress re-tag, warnings keep lifecycle, manual compacting text). What
upstream does not cover is the fork's overflow-blocked warning wording. Only
that test is kept here.
"""


def test_overflow_blocked_warning_uses_fork_wording():
    """Fork wording: the blocked-compression warning says /compress runs when the
    run ends and /new clears chat history, not prompts, skills, or schemas."""
    from agent.compaction.conversation_compression import CONTEXT_OVERFLOW_BLOCKED_WARNING_TEMPLATE

    text = CONTEXT_OVERFLOW_BLOCKED_WARNING_TEMPLATE.format(
        tokens=85_000, threshold=72_000, reason="cooldown:30"
    )
    assert "When this run ends, use /compress" in text
    assert "/new clears chat history" in text
    assert "auto-loaded skills, or tool schemas" in text
