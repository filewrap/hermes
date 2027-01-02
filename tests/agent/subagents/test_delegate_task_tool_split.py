"""``delegate_task`` schema/registration lives in ``tools.delegate_task_tool`` (upstream split);
``agent.subagents.spawn`` holds only the work.

Regression: the rename follow-through duplicated the schema block in ``spawn.py`` and
dropped ``check_delegate_requirements``, so importing ``agent.subagents.spawn`` raised
``NameError`` at the ``registry.register`` call and the delegate tool never loaded.
"""

from agent.subagents import spawn
from tools import delegate_task_tool as dtt


def test_spawn_imports_and_keeps_work_entry_points():
    assert callable(spawn.delegate_task)
    assert callable(spawn._effective_worker_max_iterations)
    assert callable(spawn._apply_worker_model_routing)
    # The schema/registration block moved out: spawn must not define it anymore.
    assert not hasattr(spawn, "DELEGATE_TASK_SCHEMA")
    assert not hasattr(spawn, "check_delegate_requirements")


def test_schema_and_registration_live_in_delegate_task_tool():
    assert dtt.check_delegate_requirements() is True
    assert dtt.DELEGATE_TASK_SCHEMA["name"] == "delegate_task"
    # Static schema carries placeholders; the live text is built per call.
    tasks = dtt.DELEGATE_TASK_SCHEMA["parameters"]["properties"]["tasks"]
    assert tasks["description"] == "(rebuilt at get_definitions() time)"
    assert "model" not in tasks["items"]["properties"]


def test_dynamic_overrides_carry_live_limit_and_hide_model_by_default():
    from agent.subagents.config import _get_max_concurrent_children

    overrides = dtt._build_dynamic_schema_overrides()
    tasks = overrides["parameters"]["properties"]["tasks"]
    # The live text is built from the user's actual limit, not the placeholder.
    assert tasks["description"] != "(rebuilt at get_definitions() time)"
    assert f"up to {_get_max_concurrent_children()} for this user" in tasks["description"]
    assert "model" not in tasks["items"]["properties"]
    assert "model" not in overrides["parameters"]["properties"]


def test_dynamic_overrides_advertise_model_when_opted_in(monkeypatch):
    monkeypatch.setattr(dtt, "_get_allow_model_selection", lambda: True)
    overrides = dtt._build_dynamic_schema_overrides()
    tasks = overrides["parameters"]["properties"]["tasks"]
    assert "model" in tasks["items"]["properties"]
    assert "model" in overrides["parameters"]["properties"]
