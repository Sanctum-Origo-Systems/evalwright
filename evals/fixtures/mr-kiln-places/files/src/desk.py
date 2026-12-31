"""The commands for the desk."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from src.bookings import book, cancel, move
from src.firings import Refused
from src.store import Store
from src.table import table


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kilnbook")
    parser.add_argument("file", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    for name, number in {"book": "shelves", "cancel": None, "move": "goal"}.items():
        command = commands.add_parser(name)
        command.add_argument("firing", type=int)
        command.add_argument("name")
        if number:
            command.add_argument(number, type=int)
    return parser


def main(argv: Sequence[str]) -> int:
    args = _parser().parse_args(argv)
    store = Store(args.file)
    try:
        if args.command == "book":
            book(store, store.firing(args.firing), args.name, args.shelves)
        elif args.command == "cancel":
            cancel(store, args.firing, args.name)
        elif args.command == "move":
            move(store, args.name, args.firing, args.goal)
    except Refused as reason:
        print(reason, file=sys.stderr)
        return 1
    print("\n".join(table(store.firings())))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
