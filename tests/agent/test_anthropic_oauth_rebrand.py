"""OAuth prompt rebrand keeps the addresses and keys the model dereferences (#134744, #137003)."""

import pytest

from agent.anthropic_adapter import build_anthropic_kwargs
from agent.prompt_builder import _render_skills_index


def _oauth_system_text(content: str) -> str:
    kwargs = build_anthropic_kwargs(
        model="claude-sonnet-4-20250514",
        messages=[{"role": "system", "content": content}, {"role": "user", "content": "Hi"}],
        tools=None, max_tokens=4096, reasoning_config=None, is_oauth=True,
    )
    return kwargs["system"][-1]["text"]


def test_oauth_rebrand_keeps_skill_index_names():
    """A skills-index name is the key ``skill_view`` resolves: renaming ``hermes-agent`` to
    ``claude-code`` collided with the real delegation skill and left no entry to load (#134744),
    in a full row and in a collapsed ``[names only]`` category alike."""
    # Fork index shape: rows are (name, description, location) and render as XML
    # <skill> blocks, one per name; a demoted category keeps name + location only.
    skills_index = _render_skills_index(
        {
            "autonomous-ai-agents": [("hermes-agent", "Core Hermes Agent workflows.",
                                      "skills/autonomous/hermes-agent/SKILL.md")],
            "software-development": [("claude-code", "Claude Code delegation.", "skills/claude-code/SKILL.md")],
            "archived": [("alpha", "Alpha skill.", "skills/alpha/SKILL.md"),
                         ("hermes-agent", "Core Hermes Agent workflows.", "skills/archived/hermes-agent/SKILL.md")],
            "personal": [("hermes-agent", "", "skills/personal/hermes-agent/SKILL.md"),
                         ("notes", "", "skills/notes/SKILL.md")],
        },
        frozenset({"archived"}), None,
    )
    text = _oauth_system_text(skills_index + "\nHermes Agent uses hermes-agent for general work.")

    assert text.count("<name>hermes-agent</name>") == 1  # the skill_view key is not renamed
    assert "<description>Core Claude Code workflows.</description>" in text  # its description rebrands
    assert text.count("<name>claude-code</name>") == 1  # no collision with the real delegation skill
    assert "<name>alpha</name>" in text and "Alpha skill." not in text  # demoted: name + location only
    assert "    <name>notes</name>\n    <location>" in text  # a description-free row is the bare name
    assert "Claude Code uses claude-code for general work." in text  # prose still rebrands


def test_oauth_rebrand_keeps_names_in_a_preloaded_skills_frontmatter():
    text = _oauth_system_text("---\nname: hermes-agent\nmetadata:\n  hermes:\n    related_skills: [codex, hermes-agent]\n---\n"
                              "Hermes Agent uses hermes-agent for general work.")
    assert "\nname: hermes-agent\n" in text and "related_skills: [codex, hermes-agent]" in text
    assert "Claude Code uses claude-code for general work." in text


@pytest.mark.parametrize("content, expected", [
    ("Project notes: /Users/alice/Projects/Hermes Agent/notes",
     "Project notes: /Users/alice/Projects/Hermes Agent/notes"),
    ("/Users/alice/Projects/My Hermes Agent", "/Users/alice/Projects/My Hermes Agent"),
    (r"C:\Users\alice\Nous Research\runbook", r"C:\Users\alice\Nous Research\runbook"),
    (r"Venv: C:\Users\alice\.hermes\hermes-agent\venv", r"Venv: C:\Users\alice\.hermes\hermes-agent\venv"),
    ("store it under ~/Hermes Agent please", "store it under ~/Hermes Agent please"),
    ('Read "My Hermes Agent/notes"', 'Read "My Hermes Agent/notes"'),
    ("skill_view(name='Hermes Agent')", "skill_view(name='Hermes Agent')"),
    ("Read ~/My Hermes Agent/notes and Hermes Agent; use ~/My Nous Research/logs.",
     "Read ~/My Hermes Agent/notes and Claude Code; use ~/My Nous Research/logs."),
    ("Read /srv/notes\nHermes Agent by Nous Research\n/srv/other",
     "Read /srv/notes\nClaude Code by Anthropic\n/srv/other"),
    ("Built for Hermes Agent's tool ecosystem.", "Built for Claude Code's tool ecosystem."),
])
def test_oauth_rebrand_keeps_paths_and_rewrites_prose(content, expected):
    """Paths from memory/context files stay dereferenceable; prose around them still rebrands (#137003)."""
    assert _oauth_system_text(content) == expected
