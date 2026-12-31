"""The commands of the seed library."""

import argparse
import os
import pwd
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from src import bench, desk, market, post, swaps
from src.house import House, open_house
from src.jars import Jar
from src.listing import listing


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="seedbank")
    parser.add_argument("--home", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    commands.add_parser("market").add_argument("grams", type=int)
    for name, texts in {
        "rare": [],
        "agree": [],
        "move": ["shelf"],
        "decant": ["shelf"],
        "hand-out": ["member"],
        "post": ["name", "address"],
        "swap": ["library", "variety"],
    }.items():
        command = commands.add_parser(name)
        command.add_argument("jar", type=int)
        if name not in ("rare", "move"):
            command.add_argument("grams", type=int)
        for text in texts:
            command.add_argument(text)
        if name == "swap":
            command.add_argument("year", type=int)
            command.add_argument("their_grams", type=int)
    return parser


def run(house: House, args: argparse.Namespace) -> list[str]:
    match args.command:
        case "rare":
            # One keeper is enough here: a mark only ever makes the rules stricter.
            house.rare.mark(house.store.jar(args.jar).number)
        case "agree":
            jar = house.store.jar(args.jar)
            house.rare.agree(jar.number, args.grams, house.keeper)
            return [f"another keeper may now let {args.grams} g of {jar.variety} go"]
        case "move":
            bench.move(house, args.jar, args.shelf)
        case "decant":
            packet = bench.decant(house, args.jar, args.grams, args.shelf)
            return [f"filled jar {packet.number}"]
        case "market":
            packets = market.pack(house, args.grams)
            return [f"filled {len(packets)} packets"]
        case "hand-out":
            desk.hand_out(house, args.jar, args.grams, args.member)
        case "post":
            return post.send(house, args.jar, args.grams, args.name, args.address).splitlines()
        case "swap":
            theirs = Jar(0, args.variety, args.year, args.their_grams, "new arrivals")
            arrived = swaps.swap(house, args.jar, args.grams, args.library, theirs)
            return [f"their seeds are in jar {arrived.number}"]
        case "list":
            return listing(house.store.jars(), house.rare.is_rare)
    return ["done"]


def main(argv: Sequence[str]) -> int:
    args = _parser().parse_args(argv)
    keeper = pwd.getpwuid(os.getuid()).pw_name
    try:
        lines = run(open_house(args.home, keeper, date.today().isoformat()), args)
    except (LookupError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
