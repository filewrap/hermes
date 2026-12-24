"""Gateway plain commands: every listed name resolves to a handler.

Behaviour contract: ``_command_handler_table`` builds the busy/idle dispatch
eagerly (``getattr`` per name), so a name in ``_PLAIN_COMMANDS`` without a
handler crashes dispatch construction outright. A sync that lists a name
whose handler the fork removed (upstream's ``/commands``) would break every
busy dispatch — the list may only name commands that resolve.
"""

from gateway.run import GatewayRunner
from gateway.run_busy import GatewayBusySessionMixin


def _table(names):
    runner = object.__new__(GatewayRunner)
    return runner, runner._command_handler_table(names)


def test_every_plain_command_resolves_to_a_handler():
    runner, table = _table(GatewayBusySessionMixin._PLAIN_COMMANDS)
    assert set(table) == set(GatewayBusySessionMixin._PLAIN_COMMANDS)


def test_mute_is_a_plain_command_with_handler():
    assert "mute" in GatewayBusySessionMixin._PLAIN_COMMANDS
    runner, table = _table(("mute",))
    assert table["mute"] == runner._handle_mute_command
