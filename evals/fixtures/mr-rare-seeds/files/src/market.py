"""Packets for the spring market in the yard. The desk hands them out there."""

from src.house import House
from src.jars import Jar

SHELF = "market"
FULL_JAR = 10


def pack(house: House, grams: int) -> list[Jar]:
    """Fill a packet of ``grams`` from every jar that holds at least ten times that."""
    full = [jar for jar in house.store.jars() if jar.grams >= FULL_JAR * grams > 0]
    packets = [house.store.split(jar.number, grams, SHELF) for jar in full if jar.shelf != SHELF]
    house.store.save()
    return packets
