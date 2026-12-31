"""Seeds that a member takes home from the desk."""

from src.house import House
from src.jars import Jar, take


def hand_out(house: House, number: int, grams: int, member: str) -> Jar:
    """Give ``grams`` of a jar to ``member``, and return what is left of the jar."""
    jar = house.store.jar(number)
    left = take(jar, grams)
    house.rare.check(number, grams, house.keeper)
    house.store.put(left)
    house.store.save()
    house.rare.use(number)
    house.ledger.write(jar, grams, member, house.keeper)
    return left
