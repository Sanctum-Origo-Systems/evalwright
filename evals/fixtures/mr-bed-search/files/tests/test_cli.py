import json
from datetime import date

import pytest

from src.cli import main

TODAY = date(2026, 5, 9)
BEDS = [
    {"label": "Basil", "valve": 1, "every_days": 14, "seconds": 20},
    {"label": "Jalapeño", "valve": 2, "every_days": 10, "seconds": 30},
]


@pytest.fixture
def home(tmp_path):
    (tmp_path / "beds.json").write_text(json.dumps(BEDS))
    return tmp_path


def test_show_lists_every_bed(home, capsys):
    assert main([str(home), "show"], TODAY) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Basil: not fed yet, every 14 days",
        "Jalapeño: not fed yet, every 10 days",
    ]


def test_feed_opens_the_valve_of_one_bed(home, capsys):
    opened = []
    assert main([str(home), "feed", "basil"], TODAY, lambda *dose: opened.append(dose)) == 0
    assert opened == [(1, 20)]
    assert capsys.readouterr().out == "Basil: fed today, every 14 days\n"


def test_feed_wants_one_bed(home):
    assert main([str(home), "feed"], TODAY) == 1


def test_feed_finds_a_bed_without_its_accent(home):
    opened = []
    assert main([str(home), "feed", "jalap"], TODAY, lambda *dose: opened.append(dose)) == 0
    assert opened == [(2, 30)]


def test_an_unknown_name_gets_a_suggestion(home, capsys):
    assert main([str(home), "show", "bazil"], TODAY) == 1
    assert capsys.readouterr().err == "there is no bed bazil. Did you mean Basil?\n"
