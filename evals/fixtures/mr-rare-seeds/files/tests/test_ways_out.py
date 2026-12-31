import pytest

from src.desk import hand_out
from src.house import open_house
from src.jars import Jar
from src.post import send
from src.swaps import swap


@pytest.fixture
def house(tmp_path):
    house = open_house(tmp_path, "mika", "2026-03-01")
    house.store.add(Jar(0, "Blue pea", 2024, 300, "cellar"))
    return house


def test_a_member_takes_seeds_home(house):
    assert hand_out(house, 1, 20, "Ola").grams == 280
    assert house.ledger.lines() == ["2026-03-01  jar 1  Blue pea  20 g  to Ola  by mika"]


def test_a_letter_has_a_limit(house):
    assert send(house, 1, 40, "Ola", "Mill Lane 3").endswith("Blue pea 2024, 40 g")
    with pytest.raises(ValueError):
        send(house, 1, 41, "Ola", "Mill Lane 3")


def test_a_swap_brings_a_new_jar(house):
    arrived = swap(house, 1, 50, "Hill library", Jar(0, "Red oat", 2025, 60, "new arrivals"))
    assert arrived.number == 2
    assert house.store.jar(1).grams == 250


def test_nobody_takes_more_than_there_is(house):
    with pytest.raises(ValueError):
        hand_out(house, 1, 301, "Ola")
    assert house.ledger.lines() == []
