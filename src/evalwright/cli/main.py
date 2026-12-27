"""``evalwright`` entry point: argument parsing and dispatch to one function per command."""

import argparse
import json
import os
import sys
import traceback
from collections.abc import Sequence
from pathlib import Path

from evalwright import API_VERSION, SCHEMA_VERSION, __version__
from evalwright.cli.init import InitError, init_home
from evalwright.core.errors import EvalwrightError, exit_code
from evalwright.security.keystore import KeyStoreError
from evalwright.security.tty import NoTerminalError


def _versions() -> dict[str, object]:
    return {"version": __version__, "api": API_VERSION, "schema_version": SCHEMA_VERSION}


def _cmd_version(args: argparse.Namespace) -> int:
    versions = _versions()
    if args.json:
        print(json.dumps(versions, sort_keys=True))
    else:
        print(
            f"evalwright {versions['version']} "
            f"(api {versions['api']}, schema {versions['schema_version']})"
        )
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    for line in init_home(args.home, sys.platform):
        print(_one_line(line))
    return 0


def _one_line(text: str) -> str:
    # A path may hold anything: escape line breaks, and bytes that aren't UTF-8 and can't print.
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def _failure(error: Exception) -> tuple[int, str]:
    """The exit code for an error, and what to print: what failed, then a hint."""
    if isinstance(error, EvalwrightError):
        return exit_code(error.code), error.message
    if isinstance(error, NoTerminalError):
        return 5, str(error)
    if isinstance(error, (InitError, KeyStoreError)):
        return 1, str(error)
    if isinstance(error, OSError) and error.filename is not None:
        return 1, f"{error.filename}: {error.strerror}: check that path and its permissions"
    return 1, f"{type(error).__name__}: {error}: run again with --debug for the stack trace"


def _home(text: str) -> Path:
    """The value of ``--home``, absolute. An empty one would mean the current folder: refused."""
    if not text:
        raise argparse.ArgumentTypeError("the path is empty")
    # expanduser, because a shell may leave the ~ in --home=~/x as it is.
    return Path(os.path.expanduser(text)).absolute()


def _global_flags(parser: argparse.ArgumentParser, top: bool) -> None:
    """Add the global flags.

    On a command's parser they default to "not given", so a flag works before or after the
    command name and one position never resets the other.
    """
    default = False if top else argparse.SUPPRESS
    parser.add_argument("--json", action="store_true", default=default, help="machine output")
    parser.add_argument(
        "--debug", action="store_true", default=default, help="show the stack trace of a failure"
    )
    parser.add_argument(
        "--home",
        type=_home,  # argparse applies it to the default too
        default="~/evalwright" if top else argparse.SUPPRESS,
        metavar="<path>",
        help="the evalwright home folder (default: ~/evalwright)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="evalwright", description="A local agent runtime with built-in evals."
    )
    _global_flags(parser, top=True)
    commands = parser.add_subparsers(dest="command", metavar="<command>")
    commands.required = True
    init = commands.add_parser("init", help="set up the home folder; safe to run again")
    _global_flags(init, top=False)
    init.set_defaults(func=_cmd_init)
    version = commands.add_parser("version", help="print package, API and schema versions")
    _global_flags(version, top=False)
    version.set_defaults(func=_cmd_version)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code (SPEC.md#versions-and-the-cli)."""
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except Exception as error:  # every failure is one line; --debug adds the stack trace
        if args.debug:
            traceback.print_exc()
        code, message = _failure(error)
        print(f"evalwright: {_one_line(message)}", file=sys.stderr)
        return code


if __name__ == "__main__":
    sys.exit(main())
