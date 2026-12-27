"""``evalwright`` entry point: argument parsing and dispatch to one function per command."""

import argparse
import json
import sys
from collections.abc import Sequence

from evalwright import API_VERSION, SCHEMA_VERSION, __version__


def _versions() -> dict[str, object]:
    return {"version": __version__, "api": API_VERSION, "schema_version": SCHEMA_VERSION}


def _cmd_version(args: argparse.Namespace) -> int:
    versions = _versions()
    if args.json:
        print(json.dumps(versions, sort_keys=True))
    else:
        print(f"evalwright {versions['version']} (api {API_VERSION}, schema {SCHEMA_VERSION})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="evalwright", description=__doc__)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    commands = parser.add_subparsers(dest="command", metavar="<command>")
    commands.required = True
    version = commands.add_parser("version", help="print package, API and schema versions")
    version.set_defaults(func=_cmd_version)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code (SPEC.md exit codes: 0 OK, 2 usage error)."""
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
