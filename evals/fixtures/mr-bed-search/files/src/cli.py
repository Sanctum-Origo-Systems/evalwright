"""The commands for the panel at the door."""

import argparse
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from src.beds import load_beds
from src.feeding import OpenValve, feed
from src.history import History
from src.panel import table
from src.search import find, not_found
from src.valves import open_valve


def main(argv: Sequence[str], today: date, valve: OpenValve = open_valve) -> int:
    parser = argparse.ArgumentParser(prog="greenfeed")
    parser.add_argument("home", type=Path)
    parser.add_argument("command", choices=["show", "feed"])
    parser.add_argument("name", nargs="?", default="")
    args = parser.parse_args(argv)
    known, history = load_beds(args.home), History(args.home)
    beds = find(known, args.name)
    if args.name and not beds:
        print(not_found(known, args.name), file=sys.stderr)
        return 1
    if args.command == "feed":
        if len(beds) != 1:
            labels = ", ".join(bed.label for bed in beds)
            print(f"name one bed to feed: {labels}", file=sys.stderr)
            return 1
        feed(beds[0], history, today, valve)
    print("\n".join(table(beds, history, today)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], date.today()))
