"""The contract every ``Clock`` keeps. A new implementation joins by adding a line to FACTORIES."""

import pytest

from evalwright.core.clock import Clock, FakeClock, SystemClock

FACTORIES = [
    pytest.param(lambda: FakeClock(1000), id="FakeClock"),
    pytest.param(SystemClock, id="SystemClock"),
]


@pytest.fixture(params=FACTORIES)
def clock(request: pytest.FixtureRequest) -> Clock:
    return request.param()


def test_both_readings_are_ints(clock):
    assert type(clock.now()) is int
    assert type(clock.monotonic_ms()) is int


def test_monotonic_ms_never_decreases(clock):
    first = clock.monotonic_ms()
    second = clock.monotonic_ms()
    assert second >= first
