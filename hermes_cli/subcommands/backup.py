"""``hermes backup`` subcommand parser."""

from __future__ import annotations

from argparse import ArgumentTypeError
from typing import Callable


def _non_negative_keep(value: str) -> int:
    # A negative keep would slice away the NEWEST archives instead of the oldest.
    if not value.isdecimal():
        raise ArgumentTypeError("must be a non-negative integer (0 keeps everything)")
    return int(value)


def build_backup_parser(subparsers, *, cmd_backup: Callable) -> None:
    """Attach the ``backup`` subcommand to ``subparsers``."""
    # Imported here, not at module top: the registry pulls in the backup engine,
    # and parser modules stay light for the fast `--version` path.
    from hermes_cli.backup_backends import BACKENDS

    backends = tuple(BACKENDS)
    backup_parser = subparsers.add_parser(
        "backup", help="Back up Hermes home directory to a zip file",
        description="Create a zip archive of your entire Hermes configuration, "
        "skills, sessions, and data (excludes the hermes-agent codebase). "
        "Use --quick for a fast snapshot of just critical state files.")
    backup_parser.add_argument(
        "-o",
        "--output", help="Output path for the zip file (default: ~/hermes-backup-<timestamp>.zip)")
    backup_parser.add_argument(
        "-q", "--quick", action="store_true",
        help="Quick snapshot: only critical state files (config, state.db, .env, auth, cron)")
    backup_parser.add_argument(
        "-l", "--label", help="Label for the snapshot (only used with --quick)")
    backup_parser.add_argument(
        "-k", "--keep", type=_non_negative_keep, default=3, metavar="N",
        help="After a full backup, delete older hermes-backup-*.zip files in the output "
             "directory beyond the newest N (default 3; 0 keeps everything)")
    backup_parser.add_argument(
        "--upload", choices=backends, default=None, metavar="BACKEND",
        help="After creating the backup, upload it to a remote backend. "
        "Configure it first with `hermes backup setup`")
    backup_parser.add_argument(
        "--list", choices=backends, default=None, metavar="BACKEND",
        help="List backups stored on a remote backend instead of creating one")
    backup_parser.add_argument(
        "--routines-paused", action="store_true",
        help="Every scheduled job in the archive is paused (this machine's own jobs keep running), so "
        "the agent it is restored on never runs a routine this machine also runs. The Hermes Cloud "
        "transfer passes it")
    action_parsers = backup_parser.add_subparsers(dest="backup_action")
    setup_parser = action_parsers.add_parser(
        "setup", help="Set up a remote backup backend",
        description="Ask for one backend's own settings, verify the connection "
        "with a real backup+restore test cycle, then save it. Nothing is saved "
        "until the test cycle passes.")
    setup_parser.add_argument("backend", choices=backends, metavar="BACKEND",
                              help="Backend to set up")
    setup_parser.set_defaults(func=cmd_backup)
    backup_parser.set_defaults(func=cmd_backup)
