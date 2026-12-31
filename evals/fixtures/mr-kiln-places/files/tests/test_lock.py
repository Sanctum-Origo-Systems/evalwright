import pytest

from src.lock import PAUSE, Busy, locked


class Clock:
    """Time that passes only while somebody sleeps."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_the_lock_is_free_again_afterwards(tmp_path):
    path = tmp_path / "firings.json"
    for _ in range(2):
        with locked(path, wait=0):
            pass


def test_the_lock_is_free_again_after_an_error(tmp_path):
    path = tmp_path / "firings.json"
    with pytest.raises(ValueError), locked(path):
        raise ValueError
    with locked(path, wait=0):
        pass


def test_a_second_program_waits_and_then_gives_up(tmp_path):
    path, clock = tmp_path / "firings.json", Clock()
    with locked(path), pytest.raises(Busy):
        with locked(path, wait=1, clock=clock, sleep=clock.sleep):
            raise AssertionError("both have the lock")
    assert 1 <= clock.now <= 1 + PAUSE


def test_a_second_program_gets_the_lock_once_it_is_free(tmp_path):
    path, clock = tmp_path / "firings.json", Clock()
    first = locked(path)
    first.__enter__()

    def sleep(seconds):
        clock.sleep(seconds)
        if clock.now >= 0.2:
            first.__exit__(None, None, None)

    with locked(path, wait=1, clock=clock, sleep=sleep):
        assert clock.now < 1
