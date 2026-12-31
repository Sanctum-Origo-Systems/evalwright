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
from evalwright.adapters.claude_settings import needs_sandbox
from evalwright.classes.loader import class_spec
from evalwright.config.load import Config
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Task, TaskLabel
from evalwright.daemon.earlier import earlier_review
from evalwright.daemon.evals import LIVE
from evalwright.daemon.leases import Spawner
from evalwright.daemon.listener import _lock
from evalwright.daemon.log import log
from evalwright.daemon.preflight import Preflight, fetch_source, no_git_in_work
from evalwright.daemon.replays import REPLAY_DIR, replayed_version
from evalwright.daemon.scheduler import Scheduler
from evalwright.daemon.selftests import SelfTestKey, endpoint_sha256, passing_id
from evalwright.drivers.base import SourceDriver
from evalwright.drivers.registry import DRIVERS
from evalwright.security.endpoints import Endpoint, allows, choose, endpoints
from evalwright.store import db
from evalwright.store.repo import SqliteStore

_HARNESS_INSTALLED = "harness_installed"  # data.check if the harness can't be started
_HARNESS_HINT = (
    "the daemon can't start claude: install it, or put it on the PATH that the daemon is "
    "started with"
)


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

    ``after_tick`` is called after each tick, in the same thread: no tick starts before it returns.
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

    def stopping(self) -> bool:
        """Whether ``stop`` was called. Any thread may ask."""
        return self._stopped.is_set()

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


class EndpointChooser:
    """Picks the endpoint of each task from those of ``config``, by the self-tests in ``store``.

    Its public methods are the arguments of ``Scheduler`` with the same names, and ``choose`` and
    ``choose_named``, which ``eval.run`` asks before there is a task.
    """

    def __init__(self, config: Config, store: SqliteStore, harness: Harness) -> None:
        self._endpoints = endpoints(config)
        self._store = store
        self._harness = harness
        self._tested_version: str | None = None
        self._selftest_id: int | None = None

    def choose_endpoint(self, task: Task) -> str:
        """The ID of the endpoint for the task. Raises what ``choose`` does.

        A task of a live eval run gets the run's endpoint or none, whatever else would fit.
        """
        if task.eval_run_id is not None:
            [mode, endpoint_id] = self._store.conn.execute(
                "SELECT mode, endpoint FROM eval_runs WHERE id = ?", (task.eval_run_id,)
            ).fetchone()
            if mode == LIVE:
                return self.choose_named(endpoint_id, task.label, task.class_)
        return self.choose(task.label, task.class_)

    def choose(self, label: TaskLabel, class_: str) -> str:
        """The ID of the endpoint for a task with this label and class.

        Raises what ``security.endpoints.choose`` does, and ``PREFLIGHT_FAILED`` if the harness
        can't be started.
        """
        return choose(self._endpoints, label, class_, partial(self._passed, class_)).id

    def choose_named(self, endpoint_id: str, label: TaskLabel, class_: str) -> str:
        """The same ID, if ``choose`` would return it with no other endpoint in the config.

        Raises what ``choose`` does: ``LABEL_BLOCKED`` also if the config has no such endpoint.
        """
        named = [endpoint for endpoint in self._endpoints if endpoint.id == endpoint_id]
        try:
            return choose(named, label, class_, partial(self._passed, class_)).id
        except EvalwrightError as error:
            if error.code is not ErrorCode.LABEL_BLOCKED:
                raise
            # Its own hint speaks of every endpoint in the config, and another one may fit.
            problem = f"doesn't allow {label} for {class_}" if named else "isn't in the config"
            raise EvalwrightError(
                error.code,
                "the named endpoint can't run the task",
                {**(error.data or {}), "hint": f"the endpoint {endpoint_id} {problem}"},
            ) from None

    def endpoint_allows(self, endpoint_id: str, task: Task) -> bool:
        """Whether the endpoint allows the task's label and class. It reads no database."""
        return any(
            endpoint.id == endpoint_id and allows(endpoint, task.label, task.class_)
            for endpoint in self._endpoints
        )

    def tested_version(self) -> str | None:
        """The harness version of the last self-test that was looked up.

        Right after a ``choose_endpoint`` that returned, that self-test is the chosen endpoint's.
        """
        return self._tested_version

    def selftest_id(self) -> int | None:
        """The ID of that self-test's row, or None if there is none that passed."""
        return self._selftest_id

    def _passed(self, class_: str, endpoint: Endpoint) -> bool:
        """Whether the newest self-test passed for what a task of the class would run with."""
        tools = class_spec(class_).allowed_tools
        policy_hash = self._harness.policy_hash(tools, needs_sandbox(tools))
        try:
            version = self._harness.version()
        except RuntimeError:  # its message is dropped, as it may hold a path
            raise EvalwrightError(
                ErrorCode.PREFLIGHT_FAILED,
                "the harness can't be started",
                {"check": _HARNESS_INSTALLED, "hint": _HARNESS_HINT},
            ) from None
        self._tested_version = version
        settings = endpoint_sha256(endpoint.harness, endpoint.env)
        key = SelfTestKey(endpoint.id, version, policy_hash, endpoint.auth, settings)
        self._selftest_id = passing_id(self._store, key)
        return self._selftest_id is not None


@contextmanager
def open_scheduler(
    config: Config,
    clock: Clock,
    harness: Harness,
    spawner: Spawner,
    *,
    drivers: Sequence[SourceDriver] = DRIVERS,
    installation_changed: Callable[[], bool] = lambda: False,
    replay_dir: Path = REPLAY_DIR,
) -> Iterator[Scheduler]:
    """A ``Scheduler`` on a database connection of its own, which is closed when the block ends.

    Tasks run in ``harness``, each on the endpoint of ``config`` that an ``EndpointChooser`` picks.
    Only those of an eval run with the mode ``replay`` don't: they replay what is in ``replay_dir``.
    ``drivers`` fetch their sources. Until a fetch returns, no other task starts and no lease
    expires, so a driver must limit its own fetch time. ``installation_changed`` is the argument of
    ``Scheduler`` with that name.
    """
    with closing(db.connect(config.db_path())) as conn:
        store = SqliteStore(conn, clock)
        chooser = EndpointChooser(config, store, harness)
        key = config.data["signing"]["public_key"]
        checks = [
            partial(fetch_source, drivers=drivers),
            no_git_in_work,
            partial(earlier_review, conn=conn, public_key=key, home=config.home),
        ]
        yield Scheduler(
            conn,
            clock,
            config,
            Preflight(checks),
            spawner,
            choose_endpoint=chooser.choose_endpoint,
            endpoint_allows=chooser.endpoint_allows,
            harness=harness.name,
            harness_version=harness.version,
            tested_version=chooser.tested_version,
            selftest_id=chooser.selftest_id,
            replayed_version=partial(replayed_version, store, replay_dir=replay_dir),
            installation_changed=installation_changed,
            rng=secrets.token_bytes,
        )
