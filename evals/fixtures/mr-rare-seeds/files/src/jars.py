"""A jar of seeds."""

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Jar:
    number: int
    variety: str
    year: int
    grams: int
    shelf: str


def take(jar: Jar, grams: int) -> Jar:
    """``jar`` with ``grams`` less in it. Raises ``ValueError`` if it doesn't hold that much."""
    if not 0 < grams <= jar.grams:
        raise ValueError(f"jar {jar.number} holds {jar.grams} g, so {grams} g can't be taken")
    return replace(jar, grams=jar.grams - grams)
