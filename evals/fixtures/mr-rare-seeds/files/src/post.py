"""Seeds that go out by post."""

from src.house import House
from src.jars import take

LETTER_GRAMS = 40


def send(house: House, number: int, grams: int, name: str, address: str) -> str:
    """Take ``grams`` of a jar for a letter, and return the text for its envelope."""
    if grams > LETTER_GRAMS:
        raise ValueError(f"a letter takes {LETTER_GRAMS} g at most")
    jar = house.store.jar(number)
    left = take(jar, grams)
    house.rare.check(number, grams, house.keeper)
    house.store.put(left)
    house.store.save()
    house.rare.use(number)
    house.ledger.write(jar, grams, f"{name} by post", house.keeper)
    return f"{name}\n{address}\n\n{jar.variety} {jar.year}, {grams} g"
