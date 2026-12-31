import pytest

from src.bench import decant
from src.desk import hand_out
from src.house import open_house
from src.jars import Jar
from src.post import send
from src.rare import NotAgreed
from src.swaps import swap

THEIRS = Jar(0, "Red oat", 2025, 60, "new arrivals")

WAYS_OUT = {
    "desk": lambda house, grams: hand_out(house, 1, grams, "Ola"),
    "post": lambda house, grams: send(house, 1, grams, "Ola", "Mill Lane 3"),
    "swap": lambda house, grams: swap(house, 1, grams, "Hill library", THEIRS),
}


def _as(home, keeper):
    return open_house(home, keeper, "2026-03-01")


@pytest.fixture
def home(tmp_path):
    house = _as(tmp_path, "mika")
    house.store.add(Jar(0, "Blue pea", 2024, 300, "cellar"))
    house.store.save()
    house.rare.mark(1)
    return tmp_path


@pytest.mark.parametrize("way", WAYS_OUT)
def test_one_keeper_alone_lets_nothing_rare_out(home, way):
    with pytest.raises(NotAgreed):
        WAYS_OUT[way](_as(home, "mika"), 20)
    house = _as(home, "mika")
    assert house.store.jar(1).grams == 300
    assert house.ledger.lines() == []


@pytest.mark.parametrize("way", WAYS_OUT)
def test_a_second_keeper_agrees_once(home, way):
    _as(home, "ines").rare.agree(1, 20, "ines")
    WAYS_OUT[way](_as(home, "mika"), 20)
    assert _as(home, "mika").store.jar(1).grams == 280
    with pytest.raises(NotAgreed):
        WAYS_OUT[way](_as(home, "mika"), 20)


def test_nobody_agrees_with_themselves(home):
    house = _as(home, "mika")
    house.rare.agree(1, 20, "mika")
    with pytest.raises(NotAgreed):
        hand_out(house, 1, 20, "Ola")


def test_no_more_leaves_than_was_agreed(home):
    _as(home, "ines").rare.agree(1, 20, "ines")
    with pytest.raises(NotAgreed):
        hand_out(_as(home, "mika"), 1, 21, "Ola")


def test_what_is_agreed_stays_after_a_mistake(home):
    _as(home, "ines").rare.agree(1, 400, "ines")
    with pytest.raises(ValueError):
        hand_out(_as(home, "mika"), 1, 301, "Ola")
    assert hand_out(_as(home, "mika"), 1, 300, "Ola").grams == 0


def test_a_packet_from_a_rare_jar_is_rare(home):
    packet = decant(_as(home, "mika"), 1, 20, "desk")
    with pytest.raises(NotAgreed):
        hand_out(_as(home, "mika"), packet.number, 5, "Ola")


def test_other_jars_need_nobody(home):
    house = _as(home, "mika")
    other = house.store.add(Jar(0, "Red oat", 2025, 60, "window"))
    assert hand_out(house, other.number, 10, "Ola").grams == 50
