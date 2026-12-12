"""Fork invariant: upstream moved ``load_env_file`` to ``hermes_cli.profile_env``;
the fork's Mongo credential overlay must live there too, or every direct
``profile_env`` caller bypasses the credential store. The mongo modules also
import ``_decode_env_bytes``/``_parse_env_text`` from ``agent.secret_scope`` —
those names must survive the upstream tokenizer move."""
from pathlib import Path

import hermes_constants
from agent import mongo_credentials, secret_scope
from gateway import mongo_multiuser
from hermes_cli import profile_env


def test_profile_env_load_applies_mongo_overlay_for_own_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text(
        "LOCAL_SETTING=local\nMY_API_KEY=local-value\nMONGODB_URI=mongodb://example.invalid/db\n",
        encoding="utf-8",
    )
    (home / ".mongo-primary.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: home)
    monkeypatch.setattr(mongo_credentials, "enabled", lambda path: True)
    monkeypatch.setattr(
        mongo_credentials, "get_record",
        lambda path, name: {"MY_API_KEY": "store-value"} if name == "env" else None,
    )
    monkeypatch.setattr(mongo_multiuser, "enabled", lambda path: False)
    profile_env.invalidate_env_file_cache()

    values = profile_env.load_env_file(home / ".env")

    assert values["MY_API_KEY"] == "store-value"
    assert values["LOCAL_SETTING"] == "local"
    assert values["MONGODB_URI"] == "mongodb://example.invalid/db"
    # The secret_scope name is the same function surface.
    assert secret_scope.load_env_file(home / ".env")["MY_API_KEY"] == "store-value"


def test_secret_scope_env_text_helpers_survive_tokenizer_move():
    assert secret_scope._parse_env_text("A=1\nB='two'\n") == {"A": "1", "B": "two"}
    assert secret_scope._decode_env_bytes(b"\xef\xbb\xbfA=1\n") == "A=1\n"
    assert Path(secret_scope.__file__).name == "secret_scope.py"
