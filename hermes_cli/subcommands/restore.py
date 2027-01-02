"""``hermes restore`` subcommand parser."""

from __future__ import annotations

from typing import Callable


def build_restore_parser(subparsers, *, cmd_restore: Callable) -> None:
    """Attach the ``restore`` subcommand to ``subparsers``."""
    # Imported here, not at module top: the registry pulls in the backup engine,
    # and parser modules stay light for the fast `--version` path.
    from hermes_cli.backup_backends import BACKENDS

    restore_parser = subparsers.add_parser(
        "restore", help="Restore a Hermes backup from a remote backend",
        description="Download a backup snapshot from a remote backend "
        "and import it into your Hermes home directory, "
        "the same way `hermes import` restores a local zip. Configure the "
        "backend first with `hermes backup setup`")
    restore_parser.add_argument(
        "--from", dest="backend", choices=tuple(BACKENDS), required=True,
        metavar="BACKEND", help="Backend to restore from")
    restore_parser.add_argument(
        "--snapshot", default="latest",
        help="Snapshot to restore: an id from `hermes backup --list <backend>`, "
        "or 'latest' (default)")
    restore_parser.add_argument(
        "--force", "-f", action="store_true", help="Overwrite existing files without confirmation")
    restore_parser.add_argument(
        "--keep-host", action="store_true",
        help="Replace this agent with the backup but keep what its host set up: "
        "its Nous Portal sign-in, model/provider, tool-gateway, dashboard and "
        "scheduler settings, and NOUS_*/HERMES_* keys")
    restore_parser.add_argument(
        "--messaging-off", action="store_true",
        help="With --keep-host: every messaging bot the backup runs arrives "
        "switched off, token and settings kept")
    restore_parser.set_defaults(func=cmd_restore)
