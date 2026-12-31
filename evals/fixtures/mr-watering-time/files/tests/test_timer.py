import json

from src.timer import water


def test_it_waters_for_ten_minutes_by_default(tmp_path):
    opened = []
    assert water(tmp_path / "settings.json", "06:00", opened.append) is True
    assert opened == [600]


def test_it_waters_at_the_time_in_the_settings(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"start": "05:30", "seconds": 45}))
    opened = []
    assert water(path, "06:00", opened.append) is False
    assert water(path, "05:30", opened.append) is True
    assert opened == [45]


def test_zero_seconds_keep_the_valve_shut(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"seconds": 0}))
    opened = []
    assert water(path, "06:00", opened.append) is True
    assert opened == []
