"""The daemon's scheduler loop: when ``Scheduler.tick`` runs, and what the scheduler is made of.

SPEC.md#leases-retries-and-caps.
"""

import secrets
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, closing, contextmanager
from functools import partial
from pathlib import Path

from evalwright.adapters.base import Harness
from evalwright.config.load import Config
from evalwright.core.clock import Clock
from evalwright.daemon.leases import Spawner
from evalwright.daemon.listener import _lock
from evalwright.daemon.log import log
from evalwright.daemon.preflight import Preflight, fetch_source, no_git_in_work, selftest_present
from evalwright.daemon.scheduler import Scheduler
from evalwright.drivers.base import SourceDriver
from evalwright.drivers.registry import DRIVERS
from evalwright.store import db
from evalwright.store.repo import SqliteStore


class SchedulerLoop:
    """Ticks at once, then every ``tick_seconds`` and after each ``wake``, until ``stop``.

    ``run`` does the work, in the thread that calls it. ``wake`` and ``stop`` only set flags and
    never wait, so any thread may call them.

    ``open_scheduler`` returns a context manager over a new ``Scheduler``. ``run`` enters it itself,
    because a SQLite connection works only in the thread that opened it. ``wait(event, seconds)``
    returns once the event is set or the time is over.

    With a ``db_path``, no tick starts before the loop holds an exclusive lock on the file
    ``<db_path>.lock``. It keeps that until the process ends, and never deletes the file. A
    stopping daemon's socket is gone before its process is, so without the lock a new daemon could
    requeue a task that the old one is still checking.

    ``after_tick`` is called after each tick.
    """

    def __init__(
        self,
        open_scheduler: Callable[[], AbstractContextManager[Scheduler]],
        tick_seconds: float,
        wait: Callable[[threading.Event, float], object] = threading.Event.wait,
        *,
        db_path: Path | None = None,
        after_tick: Callable[[], None] | None = None,
    ) -> None:
        self._open_scheduler = open_scheduler
        self._tick_seconds = tick_seconds
        self._wait = wait
        self._db_path = db_path
        self._after_tick = after_tick
        self._lock_fd: int | None = None  # never closed: that would release the lock
        self._wake = threading.Event()
        self._stopped = threading.Event()

    def run(self) -> None:
        """Tick until ``stop``. What a round raises is logged, and the next one starts afresh.

        That next round opens a new ``Scheduler``, whose first tick requeues a task that the
        failed one left in ``preflight``.
        """
        self._wake.clear()
        while not self._stopped.is_set():
            try:
                self._take_lock()
                with self._open_scheduler() as scheduler:
                    scheduler.stops_within = self._stopped.wait
                    while not self._stopped.is_set():
                        scheduler.tick()
                        if self._after_tick is not None:
                            self._after_tick()
                        self._rest()
            except Exception as error:
                # Only the type: the message may hold a path.
                log(f"scheduler failed: {type(error).__name__}")
                self._rest()

    def wake(self) -> None:
        """Start a round now, or right after the one in progress."""
        self._wake.set()

    def stop(self) -> None:
        """Let no further tick start, and make ``run`` return. Doesn't wait for it."""
        self._stopped.set()
        self._wake.set()

    def _rest(self) -> None:
        """Wait for the next round, and clear the event before that starts.

        So a ``wake`` during its tick isn't lost.
        """
        self._wait(self._wake, self._tick_seconds)
        self._wake.clear()

    def _take_lock(self) -> None:
        """Take the lock, however long another process holds it, unless the loop has it."""
        if self._db_path is not None and self._lock_fd is None:
            self._lock_fd = _lock(self._db_path)


@contextmanager
def open_scheduler(
    config: Config,
    clock: Clock,
    harness: Harness,
    spawner: Spawner,
    *,
    drivers: Sequence[SourceDriver] = DRIVERS,
) -> Iterator[Scheduler]:
    """A ``Scheduler`` on a database connection of its own, which is closed when the block ends.

    Tasks run on the first endpoint of ``config``, which must have one, and in ``harness``.
    ``drivers`` fetch their sources. Until a fetch returns, no other task starts and no lease
    expires, so a driver must limit its own fetch time.
    """
    endpoint = config.data["endpoints"][0]
    with closing(db.connect(config.db_path())) as conn:
        store = SqliteStore(conn, clock)
        checks = [
            partial(selftest_present, store=store, endpoint=endpoint, harness=harness),
            partial(fetch_source, drivers=drivers),
            no_git_in_work,
        ]
        yield Scheduler(
            conn,
            clock,
            config,
            Preflight(checks),
            spawner,
            endpoint=endpoint["id"],
            harness=harness.name,
            harness_version=harness.version,
            rng=secrets.token_bytes,
        )
