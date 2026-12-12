"""Fork: the in-tree MCP catalog is RETAINED (upstream removed it in
a789234d31). Its CLI entry points stay as the module-absent stubs upstream
added (they fire only when the catalog module itself is missing), while the
REST routes serve the real manifests — see
``test_rest_catalog_routes_serve_the_retained_catalog``."""

from __future__ import annotations

import argparse
import sys

import hermes_yaml as yaml
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def no_catalog(monkeypatch):
    """Import of either catalog module fails, as it will once the modules are deleted."""
    monkeypatch.setitem(sys.modules, "hermes_cli.mcp_catalog", None)
    monkeypatch.setitem(sys.modules, "hermes_cli.mcp_picker", None)


def _run_cli(argv: list[str]):
    from hermes_cli.mcp_config import mcp_command
    from hermes_cli.subcommands.mcp import build_mcp_parser

    parser = argparse.ArgumentParser(prog="hermes")
    build_mcp_parser(parser.add_subparsers(dest="command"), cmd_mcp=mcp_command)
    args = parser.parse_args(["mcp", *argv])
    return args.func(args)


@pytest.mark.parametrize("argv", [
    ["install", "deepwiki"],
    ["catalog"],
    ["picker"],
])
def test_catalog_cli_commands_are_removed(no_catalog, argv):
    with pytest.raises(SystemExit):
        _run_cli(argv)


def test_bare_mcp_lists_configured_servers_and_usage(no_catalog, capsys):
    from hermes_constants import get_hermes_home

    (get_hermes_home() / "config.yaml").write_text(
        yaml.safe_dump({"mcp_servers": {"linear": {"url": "https://mcp.linear.app/mcp", "auth": "oauth"}}}),
        encoding="utf-8",
    )
    assert _run_cli([]) is None
    out = capsys.readouterr().out
    assert "linear" in out
    assert "hermes mcp add <name> <url>" in out
    assert "catalog" not in out


def test_rest_catalog_routes_serve_the_retained_catalog():
    # Fork: the in-tree MCP catalog is retained (upstream removed it in
    # a789234d31), so the dashboard routes serve the real manifests — the
    # 410/empty removal stubs upstream asserts here do not apply. An
    # unknown entry installs nothing and writes no env.
    from hermes_cli.web_server import _SESSION_TOKEN, app
    from hermes_constants import get_hermes_home

    headers = {"X-Hermes-Session-Token": _SESSION_TOKEN}
    with TestClient(app) as client:
        listed = client.get("/api/mcp/catalog", headers=headers, params={"profile": "default"})
        install = client.post("/api/mcp/catalog/install", headers=headers,
                              json={"name": "demo", "env": {"DEMO_API_KEY": "must-not-land"}})

    assert listed.status_code == 200
    entries = listed.json()["entries"]
    assert entries, "the retained catalog must list its manifests"
    assert any(e["name"] == "linear" for e in entries)
    assert install.status_code == 404  # unknown entry, nothing installed
    env_path = get_hermes_home() / ".env"
    assert not env_path.exists() or "must-not-land" not in env_path.read_text(encoding="utf-8")
