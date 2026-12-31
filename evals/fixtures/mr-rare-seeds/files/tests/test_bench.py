from src.bench import decant, move
from src.house import open_house
from src.jars import Jar


def test_a_jar_moves_to_another_shelf(tmp_path):
    house = open_house(tmp_path, "mika", "2026-03-01")
    jar = house.store.add(Jar(0, "Blue pea", 2024, 300, "cellar"))
    move(house, jar.number, "window")
    assert open_house(tmp_path, "mika", "2026-03-01").store.jar(jar.number).shelf == "window"


def test_decanting_fills_a_packet_from_a_jar(tmp_path):
    house = open_house(tmp_path, "mika", "2026-03-01")
    jar = house.store.add(Jar(0, "Blue pea", 2024, 300, "cellar"))
    packet = decant(house, jar.number, 20, "desk")
    assert (packet.variety, packet.grams, packet.shelf) == ("Blue pea", 20, "desk")
    assert house.store.jar(jar.number).grams == 280
    assert house.ledger.lines() == []
