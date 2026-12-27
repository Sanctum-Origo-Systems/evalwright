"""The clock protocol of SPEC.md#core-types-and-protocols, the system clock and its fake."""

import time
from typing import Protocol


class Clock(Protocol):
    """Where the package reads time. ``now`` is for timestamps, ``monotonic_ms`` for durations."""

    def now(self) -> int:
        """Unix time in whole seconds."""
        ...

    def monotonic_ms(self) -> int:
        """Milliseconds from an arbitrary start. Never decreases."""
        ...


class SystemClock:
    """The machine's clocks. The integer ``_ns`` readings avoid float rounding."""

    def now(self) -> int:
        return time.time_ns() // 1_000_000_000

    def monotonic_ms(self) -> int:
        return time.monotonic_ns() // 1_000_000


class FakeClock:
    """A clock for tests. ``monotonic_ms`` starts at 0. Only ``advance`` moves either reading."""

    def __init__(self, start: int) -> None:
        self._now = start
        self._monotonic_ms = 0

    def now(self) -> int:
        return self._now

    def monotonic_ms(self) -> int:
        return self._monotonic_ms

    def advance(self, seconds: int) -> None:
        """Move both readings forward by ``seconds``."""
        self._now += seconds
        self._monotonic_ms += seconds * 1000
