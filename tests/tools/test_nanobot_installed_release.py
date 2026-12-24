"""Clean-install release gate: real AIAgent initializer + schema resolver, no provider traffic."""
import socket
from types import SimpleNamespace


def test_installed_nanobot_constructs_without_changing_parent_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    def no_connect(*args, **kwargs):
        raise AssertionError("This constructor gate must not use the network")
    monkeypatch.setattr(socket.socket, "connect", no_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", no_connect)
    from tools import nanobot_tool as nano, schemas
    from run_agent import AIAgent

    # Use an inert configured client; the actual selection/constructor is not replaced.
    monkeypatch.setattr(nano.delegate_tool_config, "_resolve_child_runtime",
                        lambda *a, **kw: dict(model="offline-fixture", provider="openai",
                                              api_key="unused-test-value", base_url="http://127.0.0.1:9/v1"))
    parent = SimpleNamespace(valid_tool_names={"read_file", "search_files", "nanobot"})
    before = list(schemas._last_resolved_tool_names)
    child = nano._build_nanobot_child(parent, {"allow_web": False})
    try:
        assert isinstance(child, AIAgent)
        assert "read_file" in child.valid_tool_names
        assert child.valid_tool_names <= {"read_file", "search_files"}
        assert parent.valid_tool_names == {"read_file", "search_files", "nanobot"}
        assert schemas._last_resolved_tool_names == before
    finally:
        child.close()
