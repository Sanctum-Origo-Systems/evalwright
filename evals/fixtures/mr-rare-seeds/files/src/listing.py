"""The list of jars, for the screen."""

from collections.abc import Callable, Iterable

from src.jars import Jar


def listing(jars: Iterable[Jar], is_rare: Callable[[int], bool]) -> list[str]:
    """One line for each jar, with a star in front of the rare ones."""
    lines = []
    for jar in jars:
        amount = f"{jar.grams} g" if jar.grams else "empty"
        star = "*" if is_rare(jar.number) else " "
        lines.append(f"{star}{jar.number:>4}  {jar.variety} {jar.year}  {amount}  {jar.shelf}")
    return lines
