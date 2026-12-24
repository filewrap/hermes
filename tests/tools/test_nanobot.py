"""Tests for the nanobot tool (tools/nanobot_tool.py).

A nanobot is a tiny single-shot helper: one small read-only job, run in
place, plain-text answer back, no record, no retry. These tests pin the
contracts: the child is read-only, the caps are hard, failures are one
line, and the per-turn cap refuses before any child is built.
"""

import sys
import threading
from unittest.mock import MagicMock

import pytest

from agent.subagents.toolsets import DELEGATE_BLOCKED_TOOLS
from tools import nanobot_tool
from tools.registry import registry
from toolsets import TOOLSETS, _HERMES_CORE_TOOLS, resolve_toolset


class _StubChild:
    """Minimal stand-in for a built nanobot child: canned run result.

    With ``blocking=True`` the run waits until ``interrupt()`` releases it,
    mirroring a child that stops at the next iteration boundary.
    """

    def __init__(self, result, session_total_tokens=0, blocking=False):
        self._result = result
        self.session_id = "stub-session"
        self.session_total_tokens = session_total_tokens
        self.model = "stub/model"
        self.closed = False
        self.interrupted = False
        self.blocking = blocking
        self._release = threading.Event()

    def run_conversation(self, task):
        if self.blocking:
            self._release.wait()
            if self.interrupted:
                return {
                    "completed": False, "failed": False, "interrupted": True,
                    "final_response": "", "turn_exit_reason": "interrupted",
                }
        return self._result

    def interrupt(self, message=None, **kwargs):
        self.interrupted = True
        self._release.set()
        return True

    def close(self):
        self.closed = True


def _completed_result(text="the answer"):
    return {
        "completed": True, "failed": False, "interrupted": False,
        "final_response": text, "turn_exit_reason": "text_response(1)",
    }


def _failed_result(exit_reason):
    return {
        "completed": False, "failed": True, "interrupted": False,
        "final_response": "", "turn_exit_reason": exit_reason,
    }


def _make_parent():
    parent = MagicMock()
    parent._current_turn_id = "turn-1"
    return parent


def _dispatch(task, parent):
    return registry.dispatch("nanobot", {"task": task}, parent_agent=parent)


class TestRegistration:
    def test_tool_registered_and_in_core(self):
        assert registry.get_entry("nanobot") is not None
        assert registry.get_toolset_for_tool("nanobot") == "delegation"
        assert "nanobot" in _HERMES_CORE_TOOLS

    def test_schema_has_one_required_task_param(self):
        schema = registry.get_schema("nanobot")
        assert schema["parameters"]["required"] == ["task"]
        assert set(schema["parameters"]["properties"]) == {
            "task", "timeout_seconds", "max_tokens", "max_iterations",
            "instructions", "allow_web", "draft_text", "save_draft",
        }

    def test_description_names_no_other_tool(self):
        description = registry.get_schema("nanobot")["description"]
        for name in ("delegate_task", "read_file", "write_file", "terminal",
                     "execute_code", "send_message", "memory", "clarify"):
            assert name not in description


class TestChildIsReadOnly:
    def test_child_toolset_is_exactly_the_read_only_set(self):
        assert set(resolve_toolset(nanobot_tool.NANOBOT_TOOLSET, include_registry=False)) == {
            "read_file", "search_files", "web_search", "web_extract",
        }

    def test_child_toolset_has_no_blocked_or_write_tool(self):
        tools = set(resolve_toolset(nanobot_tool.NANOBOT_TOOLSET, include_registry=False))
        assert not tools & set(DELEGATE_BLOCKED_TOOLS)
        for name in ("write_file", "patch", "terminal", "execute_code",
                     "send_message", "delegate_task", "memory", "memory_search",
                     "memory_get", "clarify", "cronjob_manage"):
            assert name not in tools

    def test_noweb_toolset_is_exactly_files_only(self):
        assert set(resolve_toolset(nanobot_tool.NANOBOT_TOOLSET_NO_WEB, include_registry=False)) == {
            "read_file", "search_files",
        }

    def test_noweb_toolset_has_no_web_or_write_tool(self):
        tools = set(resolve_toolset(nanobot_tool.NANOBOT_TOOLSET_NO_WEB, include_registry=False))
        assert not tools & set(DELEGATE_BLOCKED_TOOLS)
        for name in ("web_search", "web_extract", "write_file", "patch", "terminal",
                     "execute_code", "send_message", "delegate_task", "memory",
                     "memory_search", "memory_get", "clarify", "cronjob_manage"):
            assert name not in tools

    def test_noweb_toolset_entry_exists(self):
        assert nanobot_tool.NANOBOT_TOOLSET_NO_WEB in TOOLSETS

    def test_child_toolset_entry_exists(self):
        assert nanobot_tool.NANOBOT_TOOLSET in TOOLSETS


class TestConfig:
    def test_defaults_without_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        cfg = nanobot_tool._load_config()
        assert nanobot_tool._get_max_iterations(cfg) == 10
        assert nanobot_tool._get_max_tokens(cfg) == 100_000
        assert nanobot_tool._get_timeout_seconds(cfg) == 120
        assert nanobot_tool._get_max_per_turn(cfg) == 5
        assert nanobot_tool._get_model(cfg) == ""

    def test_keys_from_temp_config_yaml(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text(
            "nanobot:\n"
            "  model: cheap/model\n"
            "  max_iterations: 3\n"
            "  max_tokens: 5000\n"
            "  timeout_seconds: 30\n"
            "  max_per_turn: 2\n",
            encoding="utf-8",
        )
        cfg = nanobot_tool._load_config()
        assert nanobot_tool._get_model(cfg) == "cheap/model"
        assert nanobot_tool._get_max_iterations(cfg) == 3
        assert nanobot_tool._get_max_tokens(cfg) == 5000
        assert nanobot_tool._get_timeout_seconds(cfg) == 30
        assert nanobot_tool._get_max_per_turn(cfg) == 2

    def test_invalid_values_fall_back_to_defaults(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text(
            "nanobot:\n"
            "  max_iterations: -3\n"
            "  max_tokens: nope\n"
            "  max_per_turn: true\n",
            encoding="utf-8",
        )
        cfg = nanobot_tool._load_config()
        assert nanobot_tool._get_max_iterations(cfg) == 10
        assert nanobot_tool._get_max_tokens(cfg) == 100_000
        assert nanobot_tool._get_max_per_turn(cfg) == 5

    def test_zero_iterations_means_no_step_cap(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text("nanobot:\n  max_iterations: 0\n", encoding="utf-8")
        cfg = nanobot_tool._load_config()
        assert nanobot_tool._get_max_iterations(cfg) == 0
        # 0 is not passed to the loop literally (that would allow no steps):
        # the child gets the loop's own unlimited value.
        assert nanobot_tool._child_max_iterations(cfg) == sys.maxsize
        assert nanobot_tool._child_max_iterations({"max_iterations": 10}) == 10

    def test_zero_timeout_means_no_timeout(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text("nanobot:\n  timeout_seconds: 0\n", encoding="utf-8")
        assert nanobot_tool._get_timeout_seconds(nanobot_tool._load_config()) == 0

    def test_negative_timeout_falls_back_to_default(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text("nanobot:\n  timeout_seconds: -5\n", encoding="utf-8")
        assert nanobot_tool._get_timeout_seconds(nanobot_tool._load_config()) == 120

    def test_instructions_and_allow_web_from_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text(
            "nanobot:\n  instructions: 'no web, no contact'\n  allow_web: false\n", encoding="utf-8")
        cfg = nanobot_tool._load_config()
        assert nanobot_tool._get_instructions(cfg) == "no web, no contact"
        assert nanobot_tool._get_allow_web(cfg) is False
        assert nanobot_tool._get_instructions({}) == ""
        assert nanobot_tool._get_allow_web({}) is True

    def test_dynamic_description_reflects_live_caps(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text(
            "nanobot:\n  max_tokens: 5000\n  max_per_turn: 2\n", encoding="utf-8")
        description = nanobot_tool._build_dynamic_schema_overrides()["description"]
        assert "5,000" in description
        assert "2 times per turn" in description


class TestHandler:
    def test_success_returns_plain_text_via_registry(self, monkeypatch):
        stub = _StubChild(_completed_result("the footer setting lives in config"))
        monkeypatch.setattr(nanobot_tool, "_build_nanobot_child", lambda parent, cfg: stub)
        assert _dispatch("find the footer setting", _make_parent()) == "the footer setting lives in config"
        assert stub.closed is True

    def test_iteration_cap_failure_is_one_line(self, monkeypatch):
        stub = _StubChild(_failed_result("max_iterations_reached(10/10)"))
        monkeypatch.setattr(nanobot_tool, "_build_nanobot_child", lambda parent, cfg: stub)
        assert _dispatch("do a big job", _make_parent()) == "Couldn't do that: hit its 10-step limit"

    def test_token_cap_failure_names_the_token_limit(self, monkeypatch):
        stub = _StubChild(_failed_result("autonomous_worker_budget_exceeded"))
        monkeypatch.setattr(nanobot_tool, "_build_nanobot_child", lambda parent, cfg: stub)
        assert _dispatch("do a big job", _make_parent()) == "Couldn't do that: hit its 100,000-token limit"

    def test_empty_answer_is_one_line(self, monkeypatch):
        stub = _StubChild(_failed_result("text_response(0)"))
        monkeypatch.setattr(nanobot_tool, "_build_nanobot_child", lambda parent, cfg: stub)
        assert _dispatch("do a job", _make_parent()) == "Couldn't do that: empty answer"

    def test_per_turn_cap_refuses_sixth_call_before_build(self, monkeypatch):
        builds = []
        stub = _StubChild(_completed_result("ok"))

        def _build(parent, cfg):
            builds.append(1)
            return stub

        monkeypatch.setattr(nanobot_tool, "_build_nanobot_child", _build)
        parent = _make_parent()
        for _ in range(5):
            assert _dispatch("small job", parent) == "ok"
        assert _dispatch("one more", parent) == "Couldn't do that: nanobot limit reached (5 calls per turn)"
        assert len(builds) == 5

    def test_timeout_is_one_line(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text("nanobot:\n  timeout_seconds: 1\n", encoding="utf-8")
        stub = _StubChild(_completed_result("late"), blocking=True)
        monkeypatch.setattr(nanobot_tool, "_build_nanobot_child", lambda parent, cfg: stub)
        assert _dispatch("slow job", _make_parent()) == "Couldn't do that: timed out after 1s"
        assert stub.interrupted is True

    def test_per_call_timeout_zero_lets_slow_child_finish(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text("nanobot:\n  timeout_seconds: 1\n", encoding="utf-8")
        stub = _StubChild(_completed_result("slow answer"), blocking=True)
        monkeypatch.setattr(nanobot_tool, "_build_nanobot_child", lambda parent, cfg: stub)
        threading.Timer(2.0, stub._release.set).start()
        result = registry.dispatch(
            "nanobot", {"task": "slow job", "timeout_seconds": 0}, parent_agent=_make_parent())
        assert result == "slow answer"
        assert stub.interrupted is False

    def test_per_call_values_reach_the_build(self, monkeypatch):
        captured = []
        stub = _StubChild(_completed_result("ok"))

        def _build(parent, cfg):
            captured.append(dict(cfg))
            return stub

        monkeypatch.setattr(nanobot_tool, "_build_nanobot_child", _build)
        result = registry.dispatch("nanobot", {
            "task": "a job", "timeout_seconds": 0, "max_tokens": 0,
            "max_iterations": 0, "instructions": "no web, no contact",
            "allow_web": False,
        }, parent_agent=_make_parent())
        assert result == "ok"
        assert len(captured) == 1
        assert captured[0]["timeout_seconds"] == 0
        assert captured[0]["max_tokens"] == 0
        assert captured[0]["max_iterations"] == 0
        assert captured[0]["instructions"] == "no web, no contact"
        assert captured[0]["allow_web"] is False

    def test_bad_per_call_values_refused(self, monkeypatch):
        stub = _StubChild(_completed_result("ok"))
        monkeypatch.setattr(nanobot_tool, "_build_nanobot_child", lambda parent, cfg: stub)
        parent = _make_parent()
        assert registry.dispatch(
            "nanobot", {"task": "a job", "timeout_seconds": -1},
            parent_agent=parent).startswith("Couldn't do that: bad timeout_seconds")
        assert nanobot_tool.nanobot(
            "a job", parent_agent=parent, max_tokens="lots").startswith(
                "Couldn't do that: bad max_tokens")
        assert nanobot_tool.nanobot(
            "a job", parent_agent=parent, max_iterations=-1).startswith(
                "Couldn't do that: bad max_iterations")
        assert nanobot_tool.nanobot(
            "a job", parent_agent=parent, allow_web="no").startswith(
                "Couldn't do that: bad allow_web")
        assert nanobot_tool.nanobot(
            "a job", parent_agent=parent,
            instructions="x" * (nanobot_tool.INSTRUCTIONS_MAX_CHARS + 1)).startswith(
                "Couldn't do that: instructions too long")

    def test_empty_task_refused(self):
        assert nanobot_tool.nanobot("", parent_agent=_make_parent()) == "Couldn't do that: empty task"

    def test_no_parent_refused(self):
        assert nanobot_tool.nanobot("do a job", parent_agent=None) == "Couldn't do that: needs a live session"

    def test_task_too_long_refused(self):
        long_task = "x" * (nanobot_tool.TASK_MAX_CHARS + 1)
        result = nanobot_tool.nanobot(long_task, parent_agent=_make_parent())
        assert result.startswith("Couldn't do that: task too long")

    def test_build_failure_is_one_line(self, monkeypatch):
        def _boom(parent, cfg):
            raise RuntimeError("no provider configured")

        monkeypatch.setattr(nanobot_tool, "_build_nanobot_child", _boom)
        assert _dispatch("do a job", _make_parent()) == "Couldn't do that: no provider configured"
