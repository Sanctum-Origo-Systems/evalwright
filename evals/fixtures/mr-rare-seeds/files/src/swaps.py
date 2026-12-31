"""Swaps with other seed libraries: one jar's seeds go there, and theirs come here."""

from src.house import House
from src.jars import Jar, take


def swap(house: House, number: int, grams: int, library: str, theirs: Jar) -> Jar:
    """Give ``grams`` of a jar to ``library`` for ``theirs``, and return the new jar."""
    jar = house.store.jar(number)
    left = take(jar, grams)
    house.rare.check(number, grams, house.keeper)
    house.store.put(left)
    arrived = house.store.add(theirs)
    house.store.save()
    house.rare.use(number)
    house.ledger.write(jar, grams, library, house.keeper)
    return arrived
