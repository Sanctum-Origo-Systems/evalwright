"""Leases: starting and watching runners, the heartbeat and the retry rule.

SPEC.md#leases-retries-and-caps. Ending an attempt whose lease has expired isn't here yet.
"""

import itertools
import sqlite3
from enum import StrEnum
from typing import NamedTuple, Protocol

from evalwright.config.load import Config
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Attempt, Task, TaskState
from evalwright.store.repo import SqliteStore, apply_transition, transaction


class Spawner(Protocol):
    """Starts runners, and looks at and signals the processes a lease names.

    A process start time is an integer that tells a reused PID apart. Its unit is up to the
    platform, so compare it only with another one from the same machine.
    """

    def spawn(self, task: Task, attempt: Attempt, runner_token: str, bridge_token: str) -> int:
        """Start the attempt's runner and return its PID."""
        ...

    def process_started_at(self, pid: int) -> int | None:
        """The start time of the process with this PID, or None if there is none.

        Called right after ``spawn``, it gives the lease its ``holder_started_at``.
        """
        ...

    def process_alive(self, pid: int, started_at: int) -> bool:
        """Whether a process with this PID exists and has this start time."""
        ...

    def group_gone(self, pgid: int) -> bool:
        """Whether no process is left in this process group.

        A later group may have reused the ID, so this doesn't tell whose group it is.
        """
        ...

    def signal(self, pid_or_pgid: int, sig: int, group: bool) -> None:
        """Send ``sig`` to a process or, if ``group``, to a whole process group."""
        ...


class Spawned(NamedTuple):
    """One call of ``FakeSpawner.spawn``."""

    task: Task
    attempt: Attempt
    runner_token: str
    bridge_token: str


class Signalled(NamedTuple):
    """One call of ``FakeSpawner.signal``."""

    target: int
    sig: int
    group: bool


class FakeSpawner:
    """A spawner for tests. It starts nothing, and a signal is only recorded.

    ``processes`` maps the PID of each live process to its start time. ``spawn`` adds to it, and a
    test changes it to end a process or to reuse its PID. ``groups_gone`` holds the answers of
    ``group_gone``, which a test must set before a group is asked about.
    """

    def __init__(self, clock: Clock) -> None:
        self.processes: dict[int, int] = {}
        self.groups_gone: dict[int, bool] = {}
        self.spawns: list[Spawned] = []
        self.signals: list[Signalled] = []
        self._clock = clock
        self._pids = itertools.count(1001)

    def spawn(self, task: Task, attempt: Attempt, runner_token: str, bridge_token: str) -> int:
        self.spawns.append(Spawned(task, attempt, runner_token, bridge_token))
        pid = next(self._pids)
        self.processes[pid] = self._clock.now()
        return pid

    def process_started_at(self, pid: int) -> int | None:
        return self.processes.get(pid)

    def process_alive(self, pid: int, started_at: int) -> bool:
        return self.processes.get(pid) == started_at

    def group_gone(self, pgid: int) -> bool:
        return self.groups_gone[pgid]

    def signal(self, pid_or_pgid: int, sig: int, group: bool) -> None:
        self.signals.append(Signalled(pid_or_pgid, sig, group))


class FailReason(StrEnum):
    """Why an attempt, or the preflight before it, failed."""

    HARNESS_EXIT = "harness_exit"  # a non-zero exit
    WORKER_LOST = "worker_lost"
    LEASE_LOST = "lease_lost"
    PROVIDER_ERROR = "provider_error"  # a transient one
    OUTPUT_CHECK = "output_check"
    PREFLIGHT_FAILED = "preflight_failed"
    LABEL_BLOCKED = "label_blocked"
    INVALID_SPEC = "invalid_spec"
    WALL_CLOCK_CAP = "wall_clock_cap"
    TURN_CAP = "turn_cap"
    CANCELLED = "cancelled"
    EVIDENCE_MISSING = "evidence_missing"
    SANDBOX_OFF = "sandbox_off"


# The attempt never finished, so a fixture task has no graded run from it.
_LOST = frozenset({FailReason.WORKER_LOST, FailReason.LEASE_LOST})
_RETRYABLE = _LOST | {
    FailReason.HARNESS_EXIT,
    FailReason.PROVIDER_ERROR,
    FailReason.OUTPUT_CHECK,
}


class Leases:
    """The lease and retry rules, on a connection from ``db.connect``, already migrated.

    The lease TTL, the number of retries and their delays are those of ``config``.
    """

    def __init__(self, conn: sqlite3.Connection, clock: Clock, config: Config) -> None:
        scheduler = config.data["scheduler"]
        self._conn = conn
        self._clock = clock
        self._ttl_s = 60 * scheduler["lease_ttl_minutes"]
        # The delay after attempt 1, after attempt 2 and so on. The config may list spare ones.
        delays = scheduler["backoff_minutes"][: scheduler["retries"]]
        self._backoff_s = {n: 60 * minutes for n, minutes in enumerate(delays, start=1)}

    def heartbeat(
        self,
        attempt_id: int,
        harness_pgid: int | None = None,
        harness_started_at: int | None = None,
    ) -> None:
        """Extend the attempt's lease from now, in a transaction of its own.

        The first call that names the harness process group stores it with its leader's start
        time. Later ones don't change either. Raises ``ValueError`` for one without the other.

        Raises ``LEASE_LOST``, changing nothing, if the attempt has no lease, the lease has
        expired or the attempt is already being stopped.
        """
        if (harness_pgid is None) != (harness_started_at is None):
            raise ValueError("harness_pgid and harness_started_at go together")
        with transaction(self._conn):
            now = self._clock.now()  # read under the write lock, which may take a while to get
            updated = self._conn.execute(
                # Every expression sees the row as it was, so the CASE sees the old harness_pgid.
                "UPDATE leases SET heartbeat_at = :now, expires_at = :expires_at, "
                "harness_pgid = coalesce(harness_pgid, :pgid), harness_started_at = "
                "CASE WHEN harness_pgid IS NULL THEN :started_at ELSE harness_started_at END "
                "WHERE attempt_id = :attempt_id AND expires_at > :now AND stop_started_at IS NULL",
                {
                    "now": now,
                    "expires_at": now + self._ttl_s,
                    "pgid": harness_pgid,
                    "started_at": harness_started_at,
                    "attempt_id": attempt_id,
                },
            ).rowcount
            if not updated:
                message = f"attempt {attempt_id} no longer holds its lease"
                raise EvalwrightError(ErrorCode.LEASE_LOST, message)

    def retry_or_fail(self, task: Task, reason: FailReason) -> TaskState:
        """Requeue a task whose latest attempt failed, or fail it, and return its new state.

        Call it inside ``transaction``: it is one step of ending an attempt, and the caller
        commits. The state comes from the store, as ``task`` may be out of date. A task that has
        been cancelled stays so. Raises ``INVALID_STATE``, writing nothing, if the task is in any
        other state that the move isn't allowed from.
        """
        state = SqliteStore(self._conn, self._clock).get_task(task.id).state
        if state is TaskState.CANCELLED:
            return state
        [attempt] = self._conn.execute(
            "SELECT max(n) FROM attempts WHERE task_id = ?", (task.id,)
        ).fetchone()
        retryable = _RETRYABLE if task.eval_run_id is None else _LOST
        # None once the retries are used up, and for a failure before the first attempt.
        delay = self._backoff_s.get(attempt) if reason in retryable else None
        now = self._clock.now()
        new = TaskState.FAILED if delay is None else TaskState.QUEUED
        apply_transition(
            self._conn,
            at=now,
            task_id=task.id,
            # A failed preflight is never requeued, so only a failure can start from there.
            expected=state if delay is None else TaskState.RUNNING,
            new=new,
            actor="core",
            action="failed" if delay is None else "requeued",
            meta={"attempt": attempt, "reason": reason},
        )
        if delay is not None:
            self._conn.execute(
                "UPDATE tasks SET not_before = ? WHERE id = ?", (now + delay, task.id)
            )
        return new
