"""The scheduler: each tick picks one queued task, checks it and starts its next attempt.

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
from evalwright.core.types import Attempt, AttemptState, Task, TaskState
from evalwright.daemon.identities import issue_tokens_in
from evalwright.daemon.leases import Leases, Spawner
from evalwright.daemon.preflight import Preflight
from evalwright.store.repo import SqliteStore, apply_transition, transaction

_ATTEMPT_COLUMNS = ", ".join(field.name for field in fields(Attempt))


class _Failure(NamedTuple):
    """Why a task didn't pass preflight. It never holds an exception's message."""

    code: ErrorCode
    check: str | None  # None if the error doesn't name its check


class Scheduler:
    """Starts attempts, on a connection from ``db.connect``, already migrated.

    It works only while ``tick`` runs. The number of worker slots, the lease TTL and the home
    folder are those of ``config``. ``rng(n)`` returns ``n`` random bytes. It makes the tokens as
    well as the attempt's ``uid``, so outside tests it must be ``secrets.token_bytes``.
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
        harness_version: str,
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
        self._leases = Leases(conn, clock, config)  # for lease expiry (#123)

    def tick(self) -> None:
        """Pick the first runnable task, if a slot is free, and start its attempt or fail it.

        Call it outside a transaction. What a check raises fails the task and is not raised here.
        An error while the attempt is being started is: it leaves no attempt, and the task stays
        in ``preflight`` until the next daemon start.
        """
        task = self._pick()
        if task is None:
            return
        failure = self._run_preflight(task)
        if failure is None:
            self._start_attempt(task.id)
        else:
            self._fail(task.id, failure)

    def _pick(self) -> Task | None:
        """Move the first runnable task to ``preflight``. None if there is none, or no free slot."""
        with transaction(self._conn):
            now = self._clock.now()  # read under the write lock, which may take a while to get
            [leases] = self._conn.execute("SELECT count(*) FROM leases").fetchone()
            if leases >= self._slots:
                return None
            row = self._conn.execute(
                "SELECT id FROM tasks WHERE state = ? AND not_before <= ? ORDER BY id LIMIT 1",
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

    def _run_preflight(self, task: Task) -> _Failure | None:
        """Run the checks, outside a transaction, and return why they failed, or None."""
        try:
            self._preflight.run(task, self._home / "tasks" / str(task.id))
        except EvalwrightError as error:
            check = (error.data or {}).get("check")
            return _Failure(error.code, check if isinstance(check, str) else None)
        except Exception as error:
            # A bug in a check. If it were raised, the task would be requeued, picked first again
            # and block every other one. Its message is dropped, because it may hold a path.
            return _Failure(ErrorCode.PREFLIGHT_FAILED, type(error).__name__)
        return None

    def _fail(self, task_id: int, failure: _Failure) -> None:
        with transaction(self._conn):
            if self._cancelled(task_id):
                return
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

    def _start_attempt(self, task_id: int) -> None:
        """Add the attempt with its tokens and lease, and spawn its runner.

        This is one transaction, so a daemon that dies in it leaves a task in ``preflight``
        without an attempt, which is what the next start expects. The runner's tokens are unknown
        until the commit. If there is none, the runner is told to stop.
        """
        pid = None
        try:
            with transaction(self._conn):
                if self._cancelled(task_id):
                    return
                now = self._clock.now()
                attempt = self._add_attempt(task_id, now)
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
                pid = self._spawner.spawn(task, attempt, runner_token, bridge_token)
                self._add_lease(task, attempt, pid, now)
        except BaseException:
            if pid is not None:
                with contextlib.suppress(ProcessLookupError):  # it has already exited
                    self._spawner.signal(pid, signal.SIGTERM, False)
            raise

    def _cancelled(self, task_id: int) -> bool:
        """Whether the user cancelled the task while its checks ran."""
        return self._store.get_task(task_id).state is TaskState.CANCELLED

    def _add_attempt(self, task_id: int, now: int) -> Attempt:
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
                "harness_version": self._harness_version,
                "state": AttemptState.RUNNING,
                "started_at": now,
                "evidence_dir": str(self._home / "evidence" / uid),
            },
        ).fetchall()
        attempt = Attempt(*row)
        return replace(attempt, state=AttemptState(attempt.state))

    def _add_lease(self, task: Task, attempt: Attempt, pid: int, now: int) -> None:
        started_at = self._spawner.process_started_at(pid)
        if started_at is None:
            raise RuntimeError("the runner exited before its start time could be read")
        self._conn.execute(
            "INSERT INTO leases (attempt_id, task_id, source_key, holder_pid, holder_started_at, "
            "expires_at, heartbeat_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (attempt.id, task.id, task.source_key, pid, started_at, now + self._ttl_s, now),
        )
