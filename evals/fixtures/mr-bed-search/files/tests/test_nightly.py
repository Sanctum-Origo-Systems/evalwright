import json
from datetime import date

from src.nightly import run

BEDS = [
    {"label": "Basil", "valve": 1, "every_days": 14, "seconds": 20},
    {"label": "Mint", "valve": 2, "every_days": 10, "seconds": 30},
]


def test_each_bed_is_fed_when_its_turn_comes(tmp_path):
    (tmp_path / "beds.json").write_text(json.dumps(BEDS))
    opened = []

    def valve(number, seconds):
        opened.append((number, seconds))

    assert run(tmp_path, date(2026, 5, 1), valve) == 2
    assert run(tmp_path, date(2026, 5, 10), valve) == 0
    assert run(tmp_path, date(2026, 5, 11), valve) == 1
    assert opened == [(1, 20), (2, 30), (2, 30)]
