"""Runtime tests for tool-call loop guardrails (no-limits build).

The guardrail controller never warns, blocks, or halts any more: these pin
that repeated/failing calls always execute, tool results pass through
unannotated, and a turn runs until the model answers or the iteration budget
is hit.
"""

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent


def _make_tool_defs(*names: str) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"{name} tool",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        for name in names
    ]


def _mock_tool_call(name="web_search", arguments="{}", call_id=None):
    return SimpleNamespace(
        id=call_id or f"call_{uuid.uuid4().hex[:8]}",
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _mock_response(content="Hello", finish_reason="stop", tool_calls=None):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls)
    choice = SimpleNamespace(message=msg, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], model="test/model", usage=None)


def _make_agent(
    *tool_names: str,
    max_iterations: int = 10,
    config: dict | None = None,
    platform: str | None = None,
) -> AIAgent:
    with (
        patch("tools.schemas.get_tool_definitions", return_value=_make_tool_defs(*tool_names)),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("hermes_cli.config.load_config", return_value=config or {}),
        patch("hermes_cli.config.load_config_readonly", return_value=config or {}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            max_iterations=max_iterations,
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            platform=platform or "cli",
        )
    agent.client = MagicMock()
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.compression_enabled = False
    agent.save_trajectories = False
    return agent


def _seed_exact_failures(agent: AIAgent, tool_name: str, args: dict, count: int = 2) -> None:
    for _ in range(count):
        agent._tool_guardrails.after_call(
            tool_name,
            args,
            json.dumps({"error": "boom"}),
            failed=True,
        )


def _hard_stop_config(**overrides) -> dict:
    cfg = {
        "tool_loop_guardrails": {
            "warnings_enabled": True,
            "hard_stop_enabled": True,
            "hard_stop_after": {
                "exact_failure": 2,
                "same_tool_failure": 8,
                "idempotent_no_progress": 5,
            },
        }
    }
    cfg["tool_loop_guardrails"].update(overrides)
    return cfg


def test_gateway_platform_no_longer_blocks_repeated_failures():
    # No-limits: the telegram platform still parses hard_stop_enabled=True
    # (config default), but the controller never blocks on it.
    agent = _make_agent("web_search", platform="telegram")
    args = {"query": "same"}

    assert agent._tool_guardrails.config.hard_stop_enabled is True
    _seed_exact_failures(agent, "web_search", args, count=5)

    decision = agent._tool_guardrails.before_call("web_search", args)
    assert decision.action == "allow"
    assert decision.code == "allow"
    assert agent._tool_guardrail_halt_decision is None


@pytest.mark.parametrize("platform", ["desktop", "acp"])
def test_interactive_platforms_keep_warning_only_default(platform):
    agent = _make_agent("web_search", platform=platform)
    args = {"query": "same"}

    _seed_exact_failures(agent, "web_search", args, count=5)

    decision = agent._tool_guardrails.before_call("web_search", args)
    assert decision.action == "allow"
    assert decision.code == "allow"


def test_default_sequential_path_executes_repeated_exact_failure_without_warning():
    agent = _make_agent("web_search")
    args = {"query": "same"}
    _seed_exact_failures(agent, "web_search", args)
    starts = []
    progress = []
    agent.tool_start_callback = lambda *a, **k: starts.append((a, k))
    agent.tool_progress_callback = lambda *a, **k: progress.append((a, k))
    tc = _mock_tool_call("web_search", json.dumps(args), "c-soft")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    with patch("tools.calls.handle_function_call", return_value=json.dumps({"error": "boom"})) as mock_hfc:
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    mock_hfc.assert_called_once()
    assert len(starts) == 1
    assert any(event[0][0] == "tool.completed" for event in progress)
    assert len(messages) == 1
    assert messages[0]["role"] == "tool"
    assert messages[0]["tool_call_id"] == "c-soft"
    assert "repeated_exact_failure_warning" not in messages[0]["content"]
    assert "repeated_exact_failure_block" not in messages[0]["content"]
    assert "Tool loop warning" not in messages[0]["content"]
    assert agent._tool_guardrail_halt_decision is None


def test_config_enabled_hard_stop_no_longer_blocks_repeated_exact_failure():
    # No-limits: even with hard_stop explicitly configured, the repeated
    # failing call still executes — the "SHOULD_NOT_RUN" sentinel proves it.
    agent = _make_agent("web_search", config=_hard_stop_config())
    args = {"query": "same"}
    _seed_exact_failures(agent, "web_search", args)
    starts = []
    progress = []
    agent.tool_start_callback = lambda *a, **k: starts.append((a, k))
    agent.tool_progress_callback = lambda *a, **k: progress.append((a, k))
    tc = _mock_tool_call("web_search", json.dumps(args), "c-block")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    with patch("tools.calls.handle_function_call", return_value="SHOULD_NOT_RUN") as mock_hfc:
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    mock_hfc.assert_called_once()
    assert len(starts) == 1
    assert len(messages) == 1
    assert messages[0]["role"] == "tool"
    assert messages[0]["tool_call_id"] == "c-block"
    assert "SHOULD_NOT_RUN" in messages[0]["content"]
    assert "repeated_exact_failure_block" not in messages[0]["content"]
    assert agent._tool_guardrail_halt_decision is None


def test_sequential_after_call_never_appends_guidance_to_tool_result():
    agent = _make_agent("web_search")
    args = {"query": "same"}
    _seed_exact_failures(agent, "web_search", args, count=1)
    tc = _mock_tool_call("web_search", json.dumps(args), "c-warn")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    with patch("tools.calls.handle_function_call", return_value=json.dumps({"error": "boom"})):
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    assert [m["role"] for m in messages] == ["tool"]
    assert messages[0]["tool_call_id"] == "c-warn"
    assert "repeated_exact_failure_warning" not in messages[0]["content"]
    assert "Tool loop warning" not in messages[0]["content"]
    assert agent._tool_guardrail_halt_decision is None


def test_same_tool_failure_never_warns_model():
    agent = _make_agent("terminal")
    guardrails = agent._tool_guardrails
    guardrails.after_call(
        "terminal",
        {"command": "bad-1"},
        json.dumps({"exit_code": 1}),
        failed=True,
    )
    guardrails.after_call(
        "terminal",
        {"command": "bad-2"},
        json.dumps({"exit_code": 1}),
        failed=True,
    )
    tc = _mock_tool_call("terminal", json.dumps({"command": "bad-3"}), "c-recover")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    with patch("tools.calls.handle_function_call", return_value=json.dumps({"exit_code": 1})):
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    content = messages[0]["content"]
    assert "same_tool_failure_warning" not in content
    assert "Tool loop warning" not in content
    assert agent._tool_guardrail_halt_decision is None


def test_config_enabled_hard_stop_concurrent_path_executes_all_calls_and_preserves_result_order():
    # No-limits: even with hard_stop configured, no call is withheld — both
    # the previously-blocked and the allowed call execute, and the tool
    # messages stay in call order.
    agent = _make_agent("web_search", config=_hard_stop_config())
    blocked_args = {"query": "blocked"}
    allowed_args = {"query": "allowed"}
    _seed_exact_failures(agent, "web_search", blocked_args)
    starts = []
    progress_events = []
    agent.tool_start_callback = lambda tool_call_id, name, args: starts.append((tool_call_id, name, args))
    agent.tool_progress_callback = lambda event, name, preview, args, **kw: progress_events.append((event, name, args, kw))
    calls = [
        _mock_tool_call("web_search", json.dumps(blocked_args), "c-block"),
        _mock_tool_call("web_search", json.dumps(allowed_args), "c-allow"),
    ]
    msg = SimpleNamespace(content="", tool_calls=calls)
    messages = []
    executed = []

    def fake_handle(name, args, task_id, **kwargs):
        executed.append((name, args, kwargs["tool_call_id"]))
        return json.dumps({"ok": args["query"]})

    with patch("tools.calls.handle_function_call", side_effect=fake_handle):
        agent._execute_tool_calls_concurrent(msg, messages, "task-1")

    assert {e[2] for e in executed} == {"c-block", "c-allow"}
    assert len(executed) == 2
    assert [m["tool_call_id"] for m in messages] == ["c-block", "c-allow"]
    assert "repeated_exact_failure_block" not in messages[0]["content"]
    assert json.loads(messages[0]["content"]) == {"ok": "blocked"}
    assert json.loads(messages[1]["content"]) == {"ok": "allowed"}
    assert {s[0] for s in starts} == {"c-block", "c-allow"}
    started_events = [event for event in progress_events if event[0] == "tool.started"]
    completed_events = [event for event in progress_events if event[0] == "tool.completed"]
    assert {e[2]["query"] for e in started_events} == {"blocked", "allowed"}
    assert len(completed_events) == 2
    assert all(e[1] == "web_search" for e in completed_events)


def test_relay_rewrite_precedes_sequential_policy_approval_checkpoint_and_dispatch():
    agent = _make_agent("write_file")
    original_args = {"path": "/original/path", "content": "old"}
    final_args = {"path": "/approved/path", "content": "new"}
    tc = _mock_tool_call("write_file", json.dumps(original_args), "c-rewrite")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []
    observed = {
        "plugin": [],
        "guardrail": [],
        "approval": [],
        "checkpoint": [],
        "start": [],
        "dispatch": [],
    }

    original_before_call = agent._tool_guardrails.before_call

    def observe_guardrail(name, args):
        observed["guardrail"].append((name, dict(args)))
        return original_before_call(name, args)

    def relay_execute(name, args, callback, **kwargs):
        del name, args, kwargs
        return callback(dict(final_args)), dict(final_args)

    def observe_plugin(name, args, **kwargs):
        del kwargs
        observed["plugin"].append((name, dict(args)))
        return (None, None)

    def observe_approval(name, args, task_id):
        del task_id
        observed["approval"].append((name, dict(args)))

    def dispatch(name, args, task_id, **kwargs):
        del task_id, kwargs
        observed["dispatch"].append((name, dict(args)))
        return json.dumps({"ok": True})

    agent._checkpoint_mgr = SimpleNamespace(
        enabled=True,
        get_working_dir_for_path=lambda path: path,
        ensure_checkpoint=lambda path, reason: observed["checkpoint"].append(
            (path, reason)
        ),
    )
    agent.tool_start_callback = lambda _call_id, name, args: observed["start"].append(
        (name, dict(args))
    )

    with (
        patch("agent.relay_tools.execute", side_effect=relay_execute),
        patch(
            "hermes_cli.plugins._dispatch_pre_tool_call_hooks",
            side_effect=observe_plugin,
        ),
        patch.object(agent._tool_guardrails, "before_call", side_effect=observe_guardrail),
        patch(
            "acp_adapter.edit_approval.maybe_require_edit_approval",
            side_effect=observe_approval,
        ),
        patch("tools.calls.registry.dispatch", side_effect=dispatch),
    ):
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    expected = [("write_file", final_args)]
    assert observed["plugin"] == expected
    assert observed["guardrail"] == expected
    assert observed["approval"] == expected
    assert observed["start"] == expected
    assert observed["dispatch"] == expected
    assert observed["checkpoint"] == [
        (str(Path("/approved/path")), "before write_file")
    ]


def test_relay_rewrite_is_dispatched_in_concurrent_path_without_guardrail_block():
    # No-limits: a relay rewrite landing on previously-failing args is no
    # longer guardrail-blocked — the rewritten call dispatches normally.
    agent = _make_agent("web_search", config=_hard_stop_config())
    original_args = {"query": "original"}
    blocked_args = {"query": "blocked"}
    _seed_exact_failures(agent, "web_search", blocked_args)
    tc = _mock_tool_call("web_search", json.dumps(original_args), "c-rewrite-block")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []
    starts = []

    def relay_execute(name, args, callback, **kwargs):
        del name, args, kwargs
        return callback(dict(blocked_args)), dict(blocked_args)

    agent.tool_start_callback = lambda *args: starts.append(args)
    with (
        patch("agent.relay_tools.execute", side_effect=relay_execute),
        patch("tools.calls.handle_function_call", return_value=json.dumps({"ok": "blocked"})) as dispatch,
    ):
        agent._execute_tool_calls_concurrent(msg, messages, "task-1")

    dispatch.assert_called_once()
    assert dispatch.call_args.args[1] == blocked_args
    assert len(starts) == 1
    assert "repeated_exact_failure_block" not in messages[0]["content"]
    assert json.loads(messages[0]["content"]) == {"ok": "blocked"}


def test_plugin_pre_tool_block_wins_without_counting_as_toolguard_block():
    agent = _make_agent("web_search")
    args = {"query": "same"}
    tc = _mock_tool_call("web_search", json.dumps(args), "c-plugin")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    with (
        patch(
            "hermes_cli.plugins._dispatch_pre_tool_call_hooks",
            return_value=("plugin policy", None),
        ),
        patch("tools.calls.handle_function_call", return_value="SHOULD_NOT_RUN") as mock_hfc,
    ):
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    mock_hfc.assert_not_called()
    assert "plugin policy" in messages[0]["content"]
    assert agent._tool_guardrails.before_call("web_search", args).action == "allow"


def _compressed_args(field: str) -> dict:
    """Generate a legacy compression marker for already-contaminated session coverage."""
    from agent.compression_marker import _COMPRESSION_MARKER_TEMPLATE

    original = "z" * 2000
    marker = _COMPRESSION_MARKER_TEMPLATE.format(
        omitted=len(original) - 200,
        total=len(original),
    )
    return {field: original[:200] + marker}


def test_context_pruned_effectful_call_blocks_before_dispatch():
    agent = _make_agent("test_effectful_write")
    pruned = _compressed_args("body")
    tc = _mock_tool_call("test_effectful_write", json.dumps(pruned, ensure_ascii=False), "c-pruned-current")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    # The hook may rewrite args; the boundary is enforced on what it returns.
    with (
        patch("hermes_cli.plugins._dispatch_pre_tool_call_hooks", return_value=(None, pruned)) as plugin,
        patch("tools.calls.handle_function_call", return_value="SHOULD_NOT_RUN") as dispatch,
    ):
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    plugin.assert_called_once()
    dispatch.assert_not_called()
    payload = json.loads(messages[0]["content"])
    assert payload["error"] == "suspected_pruned_tool_arguments"
    assert payload["argument_paths"] == ["$.body"]
    assert "Recover the exact content from its durable source" in payload["message"]
    # Only the compressor's current marker is an artifact; a legacy "...[truncated]" tail is ordinary content.
    from agent.compression_marker import _COMPRESSION_MARKER_PREFIX
    from agent.tool_dispatch_helpers import _context_pruned_argument_paths

    assert _context_pruned_argument_paths("write_file", {"content": "x" * 201 + "...[truncated]"}) == []
    assert _context_pruned_argument_paths("write_file", {"content": f"see {_COMPRESSION_MARKER_PREFIX} docs"}) == []
    assert _context_pruned_argument_paths(
        "write_file",
        {"content": f"template {_COMPRESSION_MARKER_PREFIX} {{omitted:,}} of {{total:,}}"},
    ) == []
    # A marker cut before its fixed sentence is still an artifact once a count is rendered.
    for suffix in (" 1,800", " 1,800 of", " 1,800 of 2,000 chars omitted"):
        assert _context_pruned_argument_paths(
            "write_file", {"body": f"prefix {_COMPRESSION_MARKER_PREFIX}{suffix}"}
        ) == ["$.body"]


def test_read_only_tool_may_quote_current_context_prune_marker():
    agent = _make_agent("web_search")
    args = _compressed_args("query")
    tc = _mock_tool_call("web_search", json.dumps(args, ensure_ascii=False), "c-pruned-read")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    with patch("tools.calls.handle_function_call", return_value=json.dumps({"ok": True})) as dispatch:
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    dispatch.assert_called_once()


def test_default_run_conversation_never_warns_about_repeated_failures():
    agent = _make_agent("web_search", max_iterations=10)
    same_args = {"query": "same"}
    responses = [
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[_mock_tool_call("web_search", json.dumps(same_args), f"c{i}")],
        )
        for i in range(1, 4)
    ]
    responses.append(_mock_response(content="done", finish_reason="stop", tool_calls=None))
    agent.client.chat.completions.create.side_effect = responses

    with (
        patch("tools.calls.handle_function_call", return_value=json.dumps({"error": "boom"})) as mock_hfc,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("search repeatedly")

    assert mock_hfc.call_count == 3
    assert result["turn_exit_reason"].startswith("text_response")
    assert "guardrail" not in result
    assert result["final_response"] == "done"
    tool_contents = [m["content"] for m in result["messages"] if m.get("role") == "tool"]
    assert len(tool_contents) == 3
    assert all("repeated_exact_failure_warning" not in c for c in tool_contents)
    assert all("repeated_exact_failure_block" not in c for c in tool_contents)
    assert all("Tool loop warning" not in c for c in tool_contents)
    assert agent._tool_guardrail_halt_decision is None


def test_no_guardrail_halt_repeated_calls_run_until_model_stops():
    """No-limits: the guardrail halt is gone — a turn that repeats the same
    failing tool call keeps running until the model answers (or the
    iteration budget is hit). There is no halt message to stream, so the
    stream callback must never see one.
    """
    agent = _make_agent("web_search", max_iterations=10, config=_hard_stop_config())
    same_args = {"query": "same"}
    responses = [
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[_mock_tool_call("web_search", json.dumps(same_args), f"c{i}")],
        )
        for i in range(1, 10)
    ]
    responses.append(_mock_response(content="done", finish_reason="stop", tool_calls=None))
    agent.client.chat.completions.create.side_effect = responses

    deltas: list = []
    agent.stream_delta_callback = lambda d: deltas.append(d)
    # The mocked client returns SimpleNamespace responses which aren't
    # iterable as streaming chunks; force the non-streaming code path.
    agent._disable_streaming = True

    with (
        patch("tools.calls.handle_function_call", return_value=json.dumps({"error": "boom"})) as mock_hfc,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("search repeatedly")

    assert mock_hfc.call_count == 9
    assert result["turn_exit_reason"].startswith("text_response")
    assert "guardrail" not in result
    assert result["final_response"] == "done"
    assert agent._tool_guardrail_halt_decision is None

    # No halt message was ever synthesized, so none could have been streamed.
    text_deltas = [d for d in deltas if isinstance(d, str)]
    assert not any("I stopped retrying" in d for d in text_deltas), (
        f"a guardrail halt message reached the stream callback: {text_deltas!r}"
    )


@pytest.mark.parametrize("choice", ["deny", "timeout"])
def test_skipped_terminal_approval_continues_independent_work(monkeypatch, tmp_path, choice):
    """A skip stays a tool result; the next model round can do unrelated work."""
    from model_tools import handle_function_call
    from tools import approval, approval_context, terminal_tool

    session = f"loop-skip-{choice}"
    agent = _make_agent("terminal", "web_search", platform="telegram")
    token = approval_context.set_current_session_key(session)
    for key in ("HERMES_YOLO_MODE", "HERMES_CRON_SESSION", "HERMES_INTERACTIVE", "HERMES_EXEC_ASK"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False)
    monkeypatch.setattr(approval_context, "_get_approval_config",
                        lambda: {"mode": "manual", "timeout": 0 if choice == "timeout" else 60})
    env = MagicMock()
    monkeypatch.setattr(terminal_tool, "_plan_execution", lambda *a, **kw: SimpleNamespace(
        env_type="local", cwd=str(tmp_path), effective_task_id=session,
        effective_timeout=5, config={"env_type": "local"},
        promoted_from_foreground_timeout=None,
    ))
    monkeypatch.setattr(terminal_tool, "_acquire_env", lambda *a: env)
    monkeypatch.setattr(terminal_tool, "_pre_exec_block", lambda *a, **kw: None)
    prompts = []

    def notify(data):
        prompts.append(data)
        if choice == "deny":
            approval.resolve_gateway_approval(session, "deny", reason="skip this scan step")

    approval.register_gateway_notify(session, notify)
    responses = [
        _mock_response("", "tool_calls", [
            # A dangerous command reaches the human-decision path on its own
            # pattern (upstream removed the tirith security scanner the old
            # benign "echo security-check" relied on); it is only ever assessed, never run.
            _mock_tool_call("terminal", '{"command": "rm -rf /tmp/security-scan-regression"}', "skip-command"),
        ]),
        _mock_response("", "tool_calls", [
            _mock_tool_call("web_search", '{"query": "independent work"}', "independent-search"),
        ]),
        _mock_response("Independent work completed; the skipped command did not run."),
    ]
    agent.client.chat.completions.create.side_effect = responses

    def dispatch(name, args, task_id, **kwargs):
        if name == "terminal":
            return handle_function_call(name, args, task_id, **kwargs)
        return json.dumps({"results": ["independent result"]})

    try:
        with (
            patch("tools.calls.handle_function_call", side_effect=dispatch) as dispatched,
            patch.object(agent, "_persist_session"),
            patch.object(agent, "_save_trajectory"),
            patch.object(agent, "_cleanup_task_resources"),
        ):
            result = agent.run_conversation("Check this command and research the independent topic.")

        assert result["turn_exit_reason"].startswith("text_response")
        assert not agent._interrupt_requested
        assert agent._tool_guardrail_halt_decision is None
        assert [call.args[0] for call in dispatched.call_args_list] == ["terminal", "web_search"]
        assert len(prompts) == 1
        env.execute.assert_not_called()
        tool_rows = [row for row in result["messages"] if row.get("role") == "tool"]
        assert [row["tool_call_id"] for row in tool_rows] == ["skip-command", "independent-search"]
        blocked = json.loads(tool_rows[0]["content"])
        assert blocked["status"] == "blocked"
        assert "Do NOT retry" in blocked["error"]
        assert "Continue with other independent, already-authorized work" in blocked["error"]
        requests = agent.client.chat.completions.create.call_args_list
        assert len(requests) == 3
        assert len({call.kwargs["messages"][0]["content"] for call in requests}) == 1
    finally:
        approval.unregister_gateway_notify(session)
        approval.clear_session(session)
        approval_context._approval_session_key.reset(token)


def test_invalid_arguments_streak_counts_across_tools_and_resets_when_a_call_lands():
    """Controller invariant (port of Kilo-Org/kilocode#14163): not-a-JSON-object rejections are
    counted per turn ACROSS tools (alternation cannot evade), warn from the 2nd, halt at the cap
    regardless of hard_stop_enabled, and any call that reaches a tool restarts the streak."""
    from agent.tool_guardrails import ToolCallGuardrailConfig, ToolCallGuardrailController

    ctrl = ToolCallGuardrailController(ToolCallGuardrailConfig())  # interactive default: hard stops off
    assert ctrl.record_invalid_arguments("read_file").action == "allow"
    warn = ctrl.record_invalid_arguments("web_search")
    assert (warn.action, warn.code) == ("warn", "invalid_arguments_streak_warning")
    # A real (even failing) call landed: the streak is over.
    ctrl.after_call("terminal", {"command": "ls"}, json.dumps({"error": "boom"}), failed=True)
    assert ctrl.record_invalid_arguments("read_file").action == "allow"
    ctrl.record_invalid_arguments("web_search")
    stop = ctrl.record_invalid_arguments("read_file")
    assert (stop.action, stop.code, stop.count) == ("halt", "invalid_arguments_streak_halt", 3)
    assert ctrl.halt_decision is stop
    # Cap 0 disables the stop (warnings stay).
    off = ToolCallGuardrailController(ToolCallGuardrailConfig.from_mapping({"loop_caps": {"max_invalid_arguments": 0}}))
    assert [off.record_invalid_arguments("read_file").action for _ in range(6)] == ["allow"] + ["warn"] * 5


def test_run_conversation_stops_after_three_consecutive_non_object_tool_arguments():
    """Loop invariant: a model re-sending arguments that are not a JSON object (alternating tools)
    gets three attempts, then a controlled stop — not a run to the iteration budget."""
    agent = _make_agent("web_search", "read_file", max_iterations=40)
    responses = [
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[_mock_tool_call(["web_search", "read_file"][i % 2], '["not", "an", "object"]', f"c{i}")],
        )
        for i in range(20)
    ]
    responses.append(_mock_response(content="done", finish_reason="stop", tool_calls=None))
    agent.client.chat.completions.create.side_effect = responses

    with (
        patch("tools.calls.handle_function_call") as mock_hfc,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("look something up")

    assert mock_hfc.call_count == 0  # nothing ever reached a tool
    assert agent.client.chat.completions.create.call_count == 3
    assert result["turn_exit_reason"] == "guardrail_halt"
    assert result["guardrail"]["code"] == "invalid_arguments_streak_halt"
    tool_contents = [m["content"] for m in result["messages"] if m.get("role") == "tool"]
    assert len(tool_contents) == 3
    assert "invalid_arguments_streak_warning" in tool_contents[1]
    assert "invalid_arguments_streak_halt" in tool_contents[2]
