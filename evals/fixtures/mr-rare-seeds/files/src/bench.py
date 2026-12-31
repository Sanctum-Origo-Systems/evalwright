"""The work at the bench. Nothing leaves the house here."""

from dataclasses import replace

from src.house import House
from src.jars import Jar


def move(house: House, number: int, shelf: str) -> Jar:
    """Put a jar on another shelf."""
    moved = replace(house.store.jar(number), shelf=shelf)
    house.store.put(moved)
    house.store.save()
    return moved


def decant(house: House, number: int, grams: int, shelf: str) -> Jar:
    """Fill ``grams`` of a jar into a smaller one, such as a packet for the desk."""
    packet = house.rare.split(house.store, number, grams, shelf)
    house.store.save()
    return packet
