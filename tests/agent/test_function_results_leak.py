"""Raw tool-result markup must never reach the user (live 2026-12-11).

Emilia's reply began with a literal <function_results> block wrapping the
terminal tool's JSON, then normal prose. The model mimicked tool-result
markup as assistant text; the final-response stripper knew <tool_call> /
<function_calls> but not <function_results>, so it rendered verbatim.
"""
from agent.agent_runtime_helpers import strip_think_blocks
from agent.think_scrubber import StreamingThinkScrubber

LEAK = (
    '<function_results> <result>{"output": "Cloning into \'claude-red\'...\\n'
    'remote: Enumerating objects: 1459, done.", "exit_code": 0, '
    '"error": null}</result> </function_results>\n'
    "All offensive security skills from Claude-Red are installed."
)


def test_function_results_block_stripped_from_final_text():
    out = strip_think_blocks(None, LEAK)
    assert "function_results" not in out
    assert "Cloning into" not in out
    assert out.strip().startswith("All offensive security skills")


def test_two_function_results_blocks_stripped():
    text = (
        '<function_results><result>{"ok": true, "elapsed": 0.03}</result>'
        "</function_results>\n"
        '<function_results><result>{"state": "live", "schedules": []}</result>'
        "</function_results>\n"
        "VC pe wapas aa gayi hoon."
    )
    out = strip_think_blocks(None, text)
    assert "function_results" not in out
    assert "elapsed" not in out
    assert out.strip() == "VC pe wapas aa gayi hoon."


def test_invoke_block_stripped():
    text = '<invoke name="live_voice"><parameter name="action">join</parameter></invoke>\nJoined.'
    out = strip_think_blocks(None, text)
    assert "invoke" not in out
    assert out.strip() == "Joined."


def test_standalone_json_result_block_stripped():
    text = '<result>{"output": "secret-ish tool output"}</result>\nDone.'
    out = strip_think_blocks(None, text)
    assert "tool output" not in out
    assert out.strip() == "Done."


def test_prose_result_mention_survives():
    text = "The <result> element in HTML shows calculation output."
    assert strip_think_blocks(None, text) == text


def test_streaming_scrubber_hides_function_results():
    scrubber = StreamingThinkScrubber()
    chunks = [
        "<function_res",
        'ults> <result>{"output": "Cloning"}</result> </function_results>\n',
        "Installed.",
    ]
    out = "".join(scrubber.feed(c) for c in chunks) + scrubber.flush()
    assert "function_results" not in out
    assert "Cloning" not in out
    assert "Installed." in out
