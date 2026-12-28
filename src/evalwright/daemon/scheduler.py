"""The scheduler: each tick handles expired leases and starts queued tasks in the free slots.

SPEC.md#task-lifecycle and SPEC.md#leases-retries-and-caps.
"""

import contextlib
import signal
import sqlite3
from collections.abc import Callable
from dataclasses import fields, replace
from typing import NamedTuple

from evalwright.config.load import Config
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.ids import new_ulid
from evalwright.core.types import (
    TERMINAL_TO_ATTEMPT_STATE,
    Attempt,
    AttemptState,
    Task,
    TaskState,
    TerminalReason,
)
from evalwright.daemon.identities import issue_tokens_in
from evalwright.daemon.leases import FailReason, Leases, Spawner
from evalwright.daemon.preflight import Preflight
from evalwright.store.repo import (
    SqliteStore,
    append_audit,
    apply_transition,
    revoke_identity_rows,
    transaction,
)

_ATTEMPT_COLUMNS = ", ".join(field.name for field in fields(Attempt))

# Ctrl-C or a closed terminal may end a check's process this long before the daemon is stopping.
_STOP_WAIT_S = 1


class _Failure(NamedTuple):
    """Why a task didn't pass preflight. It never holds an exception's message."""

    code: ErrorCode
    check: str | None  # None if the error doesn't name its check


def _bug(error: Exception) -> _Failure:
    """The failure for an error that isn't a check's own refusal.

    If it were raised, the task would be requeued, picked first again and block every other one.
    Its message is dropped, because it may hold a path.
    """
    return _Failure(ErrorCode.PREFLIGHT_FAILED, type(error).__name__)


class Scheduler:
    """Starts attempts, on a connection from ``db.connect``, already migrated.

    It works only while ``tick`` runs. The number of worker slots, the lease TTL and the home
    folder are those of ``config``. ``harness_version`` is called once for each dispatch, because
    the harness may be updated between two of them. If the self-test check looked up another
    version, the task fails as if that check had failed. ``rng(n)`` returns ``n`` random bytes. It
    makes the tokens as well as the attempt's ``uid``, so outside tests it must be
    ``secrets.token_bytes``.

    ``stops_within(seconds)`` waits until the daemon is stopping, but no longer than that, and
    returns whether it is. The loop sets it. By default it says no at once.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        clock: Clock,
        config: Config,
        preflight: Preflight,
        spawner: Spawner,
        *,
        endpoint: str,
        harness: str,
        harness_version: Callable[[], str],
        rng: Callable[[int], bytes],
    ) -> None:
        scheduler = config.data["scheduler"]
        self._conn = conn
        self._clock = clock
        self._home = config.home
        self._slots = scheduler["workers"]
        self._ttl_s = 60 * scheduler["lease_ttl_minutes"]
        self._preflight = preflight
        self._spawner = spawner
        self._endpoint = endpoint
        self._harness = harness
        self._harness_version = harness_version
        self._rng = rng
        self._store = SqliteStore(conn, clock)
        self._leases = Leases(conn, clock, config)  # the retry rule, and lease expiry
        self._preflight_reset = False
        self.stops_within: Callable[[float], bool] = lambda seconds: False

    def tick(self) -> None:
        """Handle the leases that ran out, then start runnable tasks while a slot is free.

        The first tick begins by requeuing the tasks that an earlier daemon left in ``preflight``.
        A tick ends early after a task that fails its checks or whose runner can't be started.
        The next one goes on with the next task.

        Call it outside a transaction. What a check or ``harness_version`` raises fails the task,
        unless the daemon is stopping, and is not raised here. Nor is what the spawner raises when
        it starts a runner: one that can't be started is a lost worker, so its attempt has ended
        and the retry rule applies.
        What it raises while a lease is handled is logged. An error from the database is raised.
        One while an attempt is being started leaves no attempt, and the task stays in
        ``preflight`` until the first tick of a new ``Scheduler``.
        """
        if not self._preflight_reset:
            self._reset_preflight()
            self._preflight_reset = True  # only now, so that a reset that failed is tried again
        self._leases.expire(self._clock.now(), self._spawner)
        while (task := self._pick()) is not None:
            if not self._dispatch(task):
                break

    def _reset_preflight(self) -> None:
        """Requeue every task in ``preflight``: the daemon that was checking it has died."""
        with transaction(self._conn):
            now = self._clock.now()
            rows = self._conn.execute(
                "SELECT id FROM tasks WHERE state = ? ORDER BY id", (TaskState.PREFLIGHT,)
            ).fetchall()
            for [task_id] in rows:
                apply_transition(
                    self._conn,
                    at=now,
                    task_id=task_id,
                    expected=TaskState.PREFLIGHT,
                    new=TaskState.QUEUED,
                    actor="core",
                    action="preflight_reset",
                    meta={},
                )

    def _dispatch(self, task: Task) -> bool:
        """Check a picked task, then start its attempt or fail it.

        Returns whether the tick goes on: the attempt has started, or the task was cancelled.
        """
        result = self._run_preflight(task)
        # Not in one of its handlers: an error raised there would carry the dropped one with it.
        if isinstance(result, _Failure):
            return self._fail(task.id, result)
        return self._start_attempt(task.id, result)

    def _pick(self) -> Task | None:
        """Move the first runnable task to ``preflight``. None if there is none, or no free slot.

        Every lease takes a slot and locks its ``source_key`` until its row is deleted, also while
        its attempt is being stopped.
        """
        with transaction(self._conn):
            now = self._clock.now()  # read under the write lock, which may take a while to get
            [leases] = self._conn.execute("SELECT count(*) FROM leases").fetchone()
            if leases >= self._slots:
                return None
            row = self._conn.execute(
                # A NULL source_key equals nothing, so it neither locks nor is locked.
                "SELECT id FROM tasks WHERE state = ? AND not_before <= ? AND NOT EXISTS "
                "(SELECT 1 FROM leases WHERE leases.source_key = tasks.source_key) "
                "ORDER BY id LIMIT 1",
                (TaskState.QUEUED, now),
            ).fetchone()
            if row is None:
                return None
            [task_id] = row
            apply_transition(
                self._conn,
                at=now,
                task_id=task_id,
                expected=TaskState.QUEUED,
                new=TaskState.PREFLIGHT,
                actor="core",
                action="preflight_started",
                meta={},
            )
            return self._store.get_task(task_id)

    def _run_preflight(self, task: Task) -> str | _Failure:
        """Run the checks and then read the harness version, outside a transaction.

        Returns the version, or why the task can't run with it.
        """
        try:
            self_test = self._preflight.run(task, self._home / "tasks" / str(task.id))
        except EvalwrightError as error:
            check = (error.data or {}).get("check")
            return _Failure(error.code, check if isinstance(check, str) else None)
        except Exception as error:
            return _bug(error)
        try:
            version = self._harness_version()  # it starts a process
        except Exception as error:
            return _bug(error)
        # The harness may have updated itself since the check, such as during a slow fetch.
        if self_test is not None and version != self_test.harness_version:
            return _Failure(ErrorCode.SELFTEST_REQUIRED, self_test.name)
        return version

    def _fail(self, task_id: int, failure: _Failure) -> bool:
        """Fail the task. Returns False, or True if it was cancelled and so is left alone.

        If the daemon is stopping, the task stays in ``preflight``, and the next start requeues it:
        what stops the daemon may also have ended the check's process, so the failure says nothing
        about the task.
        """
        if self.stops_within(_STOP_WAIT_S):  # outside a transaction: it waits
            return False
        with transaction(self._conn):
            if self._cancelled(task_id):
                return True
            apply_transition(
                self._conn,
                at=self._clock.now(),
                task_id=task_id,
                expected=TaskState.PREFLIGHT,
                new=TaskState.FAILED,
                actor="core",
                action="preflight_failed",
                meta={"check": failure.check, "code": failure.code.name},
            )
            self._conn.execute(
                "UPDATE tasks SET fail_code = ?, fail_reason = ? WHERE id = ?",
                (failure.code.name, failure.check, task_id),
            )
        return False

    def _start_attempt(self, task_id: int, harness_version: str) -> bool:
        """Add the attempt with its tokens and lease, and spawn its runner.

        Returns False if the runner can't be started, and True if it has been or if the task was
        cancelled, which leaves it alone.

        This is one transaction. If the runner can't be started, or its start time can't be read,
        the same transaction ends the attempt as ``worker_lost``, without a lease. After any other
        error, a failed commit included, nothing of the attempt is left, the runner is told to
        stop and the error is raised.

        A daemon that is killed in the transaction also leaves a task in ``preflight`` without an
        attempt, which is what the next start expects. But if that happens between the spawn and
        the commit, the runner is still alive, and nobody sends it SIGTERM. Its tokens were never
        stored, so the daemon refuses its every call.
        """
        pid = None
        try:
            with transaction(self._conn):
                if self._cancelled(task_id):
                    return True
                now = self._clock.now()
                attempt = self._add_attempt(task_id, harness_version, now)
                runner_token, bridge_token = issue_tokens_in(
                    self._conn, task_id, attempt.id, at=now, rng=self._rng
                )
                apply_transition(
                    self._conn,
                    at=now,
                    task_id=task_id,
                    expected=TaskState.PREFLIGHT,
                    new=TaskState.RUNNING,
                    actor="core",
                    action="attempt_started",
                    meta={"attempt": attempt.n},
                )
                task = self._store.get_task(task_id)
                lost = None
                try:
                    pid = self._spawner.spawn(task, attempt, runner_token, bridge_token)
                    started_at = self._spawner.process_started_at(pid)
                    if started_at is None:
                        raise RuntimeError("the runner exited before its start time could be read")
                except Exception as error:
                    lost = type(error).__name__  # its message is dropped, as it may hold a path
                # Not in the handler: an error raised there would carry the dropped one with it.
                if lost is None:
                    self._add_lease(task, attempt, pid, started_at, now)
                else:
                    if pid is not None:
                        self._terminate(pid)
                        pid = None  # so a failure from here on doesn't signal it again
                    self._end_lost_attempt(task, attempt, lost)
        except BaseException:
            if pid is not None:
                self._terminate(pid)
            raise
        return lost is None

    def _terminate(self, pid: int) -> None:
        with contextlib.suppress(ProcessLookupError):  # it has already exited
            self._spawner.signal(pid, signal.SIGTERM, False)

    def _end_lost_attempt(self, task: Task, attempt: Attempt, error: str) -> None:
        """End an attempt whose runner didn't start, and requeue or fail its task.

        ``error`` is the name of an exception's type. Committing is up to the caller.
        """
        now = self._clock.now()  # a spawn may take a while to fail
        reason = TerminalReason.WORKER_LOST
        revoke_identity_rows(self._conn, attempt.id, at=now)
        self._conn.execute(
            "UPDATE attempts SET terminal_reason = ?, state = ?, ended_at = ? WHERE id = ?",
            (reason, TERMINAL_TO_ATTEMPT_STATE[reason], now, attempt.id),
        )
        append_audit(
            self._conn,
            at=now,
            task_id=task.id,
            actor="core",
            action="attempt_ended",
            meta={"attempt": attempt.n, "terminal_reason": reason, "error": error},
        )
        self._leases.retry_or_fail(task, FailReason.WORKER_LOST)

    def _cancelled(self, task_id: int) -> bool:
        """Whether the user cancelled the task while its checks ran."""
        return self._store.get_task(task_id).state is TaskState.CANCELLED

    def _add_attempt(self, task_id: int, harness_version: str, now: int) -> Attempt:
        uid = new_ulid(now * 1000, self._rng)
        [row] = self._conn.execute(
            "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) VALUES (:uid, :task_id, "
            "(SELECT coalesce(max(n), 0) + 1 FROM attempts WHERE task_id = :task_id), "
            ":endpoint, :harness, :harness_version, :state, :started_at, :evidence_dir) "
            f"RETURNING {_ATTEMPT_COLUMNS}",
            {
                "uid": uid,
                "task_id": task_id,
                "endpoint": self._endpoint,
                "harness": self._harness,
                "harness_version": harness_version,
                "state": AttemptState.RUNNING,
                "started_at": now,
                "evidence_dir": str(self._home / "evidence" / uid),
            },
        ).fetchall()
        attempt = Attempt(*row)
        return replace(attempt, state=AttemptState(attempt.state))

    def _add_lease(self, task: Task, attempt: Attempt, pid: int, started_at: int, now: int) -> None:
        self._conn.execute(
            "INSERT INTO leases (attempt_id, task_id, source_key, holder_pid, holder_started_at, "
            "expires_at, heartbeat_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (attempt.id, task.id, task.source_key, pid, started_at, now + self._ttl_s, now),
        )
