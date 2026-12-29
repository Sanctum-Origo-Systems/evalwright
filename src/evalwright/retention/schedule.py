"""When the daemon sweeps by itself: after its first tick, then once a day. SPEC.md#retention."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, time, timedelta, tzinfo

from evalwright.core.clock import Clock
from evalwright.daemon.log import log
from evalwright.retention.sweep import Sweep


def last_due(now: int, sweep_time: str, tz: tzinfo | None = None) -> int:
    """The newest moment at or before ``now`` when a clock in ``tz`` showed ``sweep_time``.

    ``sweep_time`` is "HH:MM", and None is the local zone. Each day has one such moment, also if a
    change of the clock gives it the time twice or not at all: ``fold=0`` decides which.
    """
    at = time.fromisoformat(sweep_time)
    day = datetime.fromtimestamp(now, tz).date()
    # Mostly today or yesterday. A zone that has moved across the date line has skipped a day.
    while (due := int(datetime.combine(day, at, tz).timestamp())) > now:
        day -= timedelta(days=1)
    return due


class SweepSchedule:
    """Runs ``sweep`` at the first call, and then at the first one after each ``sweep_time``.

    ``open_database`` returns a new connection, which is closed after the sweep: a SQLite connection
    works only in the thread that opened it. ``sweep_time`` and ``tz`` are those of ``last_due``.

    When the last sweep began is kept in memory only. Call it from one thread.
    """

    def __init__(
        self,
        sweep: Sweep,
        open_database: Callable[[], sqlite3.Connection],
        clock: Clock,
        sweep_time: str,
        tz: tzinfo | None = None,
        log: Callable[[str], None] = log,
    ) -> None:
        self._sweep = sweep
        self._open_database = open_database
        self._clock = clock
        self._sweep_time = sweep_time
        self._tz = tz
        self._log = log
        self._last: int | None = None  # when the last sweep began

    def __call__(self) -> None:
        """Sweep if it's time. A sweep that fails is logged, and counts as the one of its day."""
        now = self._clock.now()
        # A last sweep in the future means that the clock was set back since.
        if (
            self._last is not None
            and last_due(now, self._sweep_time, self._tz) <= self._last <= now
        ):
            return
        self._last = now
        try:
            with closing(self._open_database()) as conn:
                result = self._sweep.run(conn)
        except Exception as error:
            # Only the type: the message may hold a path.
            self._log(f"sweep failed: {type(error).__name__}")
            return
        failed = [path_failed for swept in result.swept for path_failed in swept.failed]
        if failed:
            self._log(f"sweep: {failed.count(False)} deleted, {failed.count(True)} failed")
