from src.house import open_house
from src.jars import Jar
from src.market import pack


def test_full_jars_fill_a_packet_each(tmp_path):
    house = open_house(tmp_path, "mika", "2026-03-01")
    house.store.add(Jar(0, "Blue pea", 2024, 300, "cellar"))
    house.store.add(Jar(0, "Red oat", 2025, 60, "window"))
    [packet] = pack(house, 20)
    assert (packet.variety, packet.grams, packet.shelf) == ("Blue pea", 20, "market")
    assert [jar.grams for jar in house.store.jars()] == [280, 60, 20]
