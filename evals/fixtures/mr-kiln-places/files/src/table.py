"""The list of firings, as the desk and the tablet show it."""

from collections.abc import Iterable

from src.firings import Firing


def table(firings: Iterable[Firing]) -> list[str]:
    lines = []
    for firing in firings:
        places = f"{firing.free} of {firing.shelves} free" if firing.free else "full"
        lines.append(f"{firing.number}  {firing.day}  {places}")
    return lines
