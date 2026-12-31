from src.jars import Jar
from src.listing import listing


def test_rare_jars_have_a_star():
    jars = [Jar(1, "Blue pea", 2024, 300, "cellar"), Jar(2, "Red oat", 2025, 0, "window")]
    assert listing(jars, {1}.__contains__) == [
        "*   1  Blue pea 2024  300 g  cellar",
        "    2  Red oat 2025  empty  window",
    ]
