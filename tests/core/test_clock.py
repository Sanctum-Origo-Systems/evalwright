"""The fake clock's own behavior, and the system clock against patched time sources."""

import time

import pytest

from evalwright.core.clock import FakeClock, SystemClock

# Both have a fraction above one half, so rounding instead of truncating would show.
# The monotonic value is about two weeks, long enough that a slightly wrong divisor shows too.
WALL_NS = 1_800_000_000_900_000_000
MONOTONIC_NS = 1_234_567_890_900_000


def _patch_wall(monkeypatch: pytest.MonkeyPatch, ns: int) -> None:
    monkeypatch.setattr(time, "time_ns", lambda: ns)
    monkeypatch.setattr(time, "time", lambda: ns / 1e9)


def _patch_monotonic(monkeypatch: pytest.MonkeyPatch, ns: int) -> None:
    monkeypatch.setattr(time, "monotonic_ns", lambda: ns)
    monkeypatch.setattr(time, "monotonic", lambda: ns / 1e9)


def test_a_fake_clock_starts_its_monotonic_reading_at_zero():
    assert FakeClock(1000).monotonic_ms() == 0


def test_a_fake_clock_stands_still_until_advanced():
    clock = FakeClock(1000)
    first_ms = clock.monotonic_ms()
    assert [clock.now() for _ in range(5)] == [1000] * 5
    assert [clock.monotonic_ms() for _ in range(5)] == [first_ms] * 5


def test_advance_moves_both_readings_and_adds_up():
    clock = FakeClock(1000)
    start_ms = clock.monotonic_ms()
    assert clock.advance(5) is None
    assert clock.now() == 1005
    assert clock.monotonic_ms() == start_ms + 5000
    clock.advance(3)
    assert clock.now() == 1008
    assert clock.monotonic_ms() == start_ms + 8000


def test_fake_clocks_do_not_share_state():
    advanced, other = FakeClock(1000), FakeClock(1000)
    before = (other.now(), other.monotonic_ms())
    advanced.advance(5)
    assert (other.now(), other.monotonic_ms()) == before


def test_system_now_is_the_wall_clock_in_whole_seconds(monkeypatch):
    _patch_wall(monkeypatch, WALL_NS)
    _patch_monotonic(monkeypatch, MONOTONIC_NS)
    now = SystemClock().now()
    assert type(now) is int
    assert now == 1_800_000_000


def test_system_monotonic_ms_is_the_monotonic_clock_in_milliseconds(monkeypatch):
    _patch_wall(monkeypatch, WALL_NS)
    _patch_monotonic(monkeypatch, MONOTONIC_NS)
    reading = SystemClock().monotonic_ms()
    assert type(reading) is int
    assert reading == 1_234_567_890


def test_a_wall_clock_change_leaves_system_monotonic_ms_unchanged(monkeypatch):
    _patch_wall(monkeypatch, WALL_NS)
    _patch_monotonic(monkeypatch, MONOTONIC_NS)
    clock = SystemClock()
    now, reading = clock.now(), clock.monotonic_ms()
    _patch_wall(monkeypatch, WALL_NS - 3600 * 1_000_000_000)
    assert clock.now() == now - 3600
    assert clock.monotonic_ms() == reading
