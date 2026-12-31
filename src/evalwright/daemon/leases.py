"""Leases: starting and watching runners, the heartbeat, lease expiry and the retry rule.

SPEC.md#leases-retries-and-caps.
"""

import contextlib
import itertools
import os
import signal
import sqlite3
from collections.abc import Iterator
from dataclasses import fields
from pathlib import Path
from typing import NamedTuple, Protocol

from evalwright.adapters.base import open_run_file
from evalwright.config.load import Config
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import (
    TERMINAL_TO_ATTEMPT_STATE,
    Attempt,
    FailReason,
    Lease,
    Task,
    TaskState,
    TerminalReason,
)
from evalwright.daemon.log import log
from evalwright.daemon.replays import REPLAY
from evalwright.daemon.selftests import record_sandbox_off_in
from evalwright.store.repo import (
    SqliteStore,
    append_audit,
    apply_transition,
    revoke_identity_rows,
    transaction,
)

# Both count from ``stop_started_at``.
_KILL_AFTER_S = 30
_STUCK_AFTER_S = 90

# The largest ID of a process or process group that the system's type for them holds.
MAX_PID = 2**31 - 1
_MAX_PGID_FILE_BYTES = 4096  # far more than the launcher writes

_LEASE_COLUMNS = ", ".join(field.name for field in fields(Lease))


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

    def group_has_tmpdir(self, pgid: int, tmpdir: Path) -> bool:
        """Whether a process in this group was started with ``tmpdir`` as its ``TMPDIR``.

        One whose environment can't be read doesn't count. Raises if the group can't be looked at.
        """
        ...

    def restarted_since(self, at: int) -> bool:
        """Whether the computer was started after ``at``, in Unix seconds.

        A clock that was set forward since then can look like a restart. Raises if the time of the
        boot can't be found out.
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
    ``group_gone``, which a test must set before a group is asked about. ``tmpdirs`` maps a group
    to the ``TMPDIR`` of each process in it that has a known one. ``booted_at`` is the time of the
    boot.
    """

    def __init__(self, clock: Clock) -> None:
        self.processes: dict[int, int] = {}
        self.groups_gone: dict[int, bool] = {}
        self.tmpdirs: dict[int, list[Path]] = {}
        self.booted_at = 0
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

    def group_has_tmpdir(self, pgid: int, tmpdir: Path) -> bool:
        return tmpdir in self.tmpdirs.get(pgid, [])

    def restarted_since(self, at: int) -> bool:
        return at < self.booted_at

    def signal(self, pid_or_pgid: int, sig: int, group: bool) -> None:
        self.signals.append(Signalled(pid_or_pgid, sig, group))


class _Group(NamedTuple):
    """What a look at an attempt's harness group has found. By default, that there is none."""

    pgid: int | None = None  # of a group that is there
    may_signal: bool = False  # whether that group is known to be the harness's
    seen_gone: bool = False  # just now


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
        self._home = config.home
        self._ttl_s = 60 * scheduler["lease_ttl_minutes"]
        # The delay after attempt 1, after attempt 2 and so on. The config may list spare ones.
        delays = scheduler["backoff_minutes"][: scheduler["retries"]]
        self._backoff_s = {n: 60 * minutes for n, minutes in enumerate(delays, start=1)}
        # By attempt ID, the type of the failure logged last, until its lease can be checked again.
        self._logged: dict[int, type[Exception]] = {}

    def heartbeat(
        self,
        attempt_id: int,
        harness_pgid: int | None = None,
        harness_started_at: int | None = None,
        sandbox_off: bool = False,
    ) -> bool:
        """Extend the attempt's lease from now, and return whether its task is ``cancelled``.

        Both happen in one transaction of its own. The attempt of a cancelled task still holds its
        lease, and needs it to finish.

        The first call that names the harness process group stores it with its leader's start
        time. Later ones don't change either. Raises ``ValueError`` for one without the other.

        ``sandbox_off`` says that the harness runs without the sandbox it needs. That is stored as
        the attempt's ``error_code``, which ``expire`` goes by if no finish follows.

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
            if sandbox_off:
                self._conn.execute(
                    "UPDATE attempts SET error_code = ? WHERE id = ?",
                    (ErrorCode.SANDBOX_OFF.name, attempt_id),
                )
            [state] = self._conn.execute(
                "SELECT tasks.state FROM leases JOIN tasks ON tasks.id = leases.task_id "
                "WHERE leases.attempt_id = ?",
                (attempt_id,),
            ).fetchone()
        return state == TaskState.CANCELLED

    def expire(self, now: int, spawner: Spawner) -> None:
        """End every attempt whose lease has expired or whose runner is dead, and go on with stops.

        If it can't tell whether a runner is alive, the lease waits for its expiry.

        Call it on every tick and at daemon start, outside a transaction. It never waits: what is
        still alive gets a signal, and a later call looks again. How far a stop has come is only
        in the store, so a restarted daemon goes on with it.

        What the spawner or the harness's file raises for one lease is logged, and the others are
        still handled. That lease isn't released on such a call, as its processes may still run.
        A lease that fails in the same way on every call is logged once. An error from the store
        is raised.
        """
        for lease in self._select("stop_started_at IS NULL"):
            self._end_attempt(lease, now, spawner)
        for lease in self._select("stop_started_at IS NOT NULL"):
            self._stop(lease, now, spawner)

    def _select(self, where: str) -> list[Lease]:
        rows = self._conn.execute(f"SELECT {_LEASE_COLUMNS} FROM leases WHERE {where}")
        return [Lease(*row) for row in rows.fetchall()]

    def _end_attempt(self, lease: Lease, now: int, spawner: Spawner) -> None:
        """End the attempt and start its stop, if its runner is dead or its lease has expired.

        Changes nothing if the attempt was ended in the meantime, or if the lease of a live runner
        was extended.
        """
        failures = []
        with _collect(failures):
            alive = spawner.process_alive(lease.holder_pid, lease.holder_started_at)
        self._report(lease, failures)
        if failures:  # the terminal reason isn't known, so a later call ends the attempt
            return
        if alive and lease.expires_at > now:
            return
        reason = TerminalReason.LEASE_LOST if alive else TerminalReason.WORKER_LOST
        with transaction(self._conn):
            updated = self._conn.execute(
                "UPDATE leases SET stop_started_at = :now WHERE attempt_id = :attempt_id "
                "AND (expires_at <= :now OR NOT :alive) AND stop_started_at IS NULL",
                {"now": now, "attempt_id": lease.attempt_id, "alive": alive},
            ).rowcount
            if not updated:
                return
            revoke_identity_rows(self._conn, lease.attempt_id, at=now)
            attempt, error_code = self._conn.execute(
                "SELECT n, error_code FROM attempts WHERE id = ?", (lease.attempt_id,)
            ).fetchone()
            if error_code == ErrorCode.SANDBOX_OFF.name:  # from a heartbeat
                reason = TerminalReason.ERROR
                record_sandbox_off_in(self._conn, lease.attempt_id, at=now)
            self._conn.execute(
                "UPDATE attempts SET terminal_reason = ?, state = ?, ended_at = ? WHERE id = ?",
                (reason, TERMINAL_TO_ATTEMPT_STATE[reason], now, lease.attempt_id),
            )
            append_audit(
                self._conn,
                at=now,
                task_id=lease.task_id,
                actor="core",
                action="attempt_ended",
                meta={"attempt": attempt, "terminal_reason": reason},
            )

    def _attempt(self, lease: Lease) -> tuple[int, FailReason]:
        """The number of the attempt that ``_end_attempt`` ended, and why it failed."""
        attempt, reason = self._conn.execute(
            "SELECT n, terminal_reason FROM attempts WHERE id = ?", (lease.attempt_id,)
        ).fetchone()
        # Lease expiry ends an attempt as an ``error`` only if its sandbox was off.
        sandbox_off = reason == TerminalReason.ERROR
        return attempt, FailReason.SANDBOX_OFF if sandbox_off else FailReason(reason)

    def _stop(self, lease: Lease, now: int, spawner: Spawner) -> None:
        """Signal what is left of an ended attempt, or release its lease if nothing is.

        If a check fails, what is left isn't known. The lease then stays, and becomes stuck as if
        something were. So does the lease of a group that may not be the harness's, which gets no
        signal.
        """
        failures = []
        pid = None
        group = _Group()
        [attempt_started_at] = self._conn.execute(
            "SELECT started_at FROM attempts WHERE id = ?", (lease.attempt_id,)
        ).fetchone()
        # The runner is checked first, so a harness it started just before it died is still seen.
        with _collect(failures):
            if spawner.process_alive(lease.holder_pid, lease.holder_started_at):
                pid = lease.holder_pid
        with _collect(failures):
            group = self._look_at_group(lease, attempt_started_at, spawner)
        if group.seen_gone:
            self._record_group_gone(lease, now)
        if pid is None and group.pgid is None and not failures:
            self._report(lease, failures)
            self._release(lease)
            return
        stopping_s = now - lease.stop_started_at
        # SIGTERM is sent on every call until then: the store doesn't say whether one was sent
        # before the daemon restarted.
        sig = signal.SIGTERM if stopping_s < _KILL_AFTER_S else signal.SIGKILL
        for target, is_group in ((pid, False), (group.pgid if group.may_signal else None, True)):
            if target is not None:
                # ProcessLookupError: it has just exited.
                with _collect(failures), contextlib.suppress(ProcessLookupError):
                    spawner.signal(target, sig, is_group)
        self._report(lease, failures)
        if stopping_s >= _STUCK_AFTER_S:
            self._mark_stuck(lease, now, pid, group.pgid)

    def _report(self, lease: Lease, failures: list[Exception]) -> None:
        """Log one line with the first failure's type, unless it is the one logged last.

        Without a failure the lease could be checked, so the next one is logged again.
        """
        if not failures:
            self._logged.pop(lease.attempt_id, None)
            return
        kind = type(failures[0])
        if self._logged.get(lease.attempt_id) is not kind:
            self._logged[lease.attempt_id] = kind
            # Only the type: the message may hold a path.
            log(f"lease of attempt {lease.attempt_id} failed: {kind.__name__}")

    def _look_at_group(self, lease: Lease, attempt_started_at: int, spawner: Spawner) -> _Group:
        """Whether the attempt's harness group is there, and whether it may be signalled.

        An empty ``_Group`` means that no group is recorded, or that it was seen gone before: then
        it isn't looked for again.
        """
        if lease.harness_gone_at is not None:
            return _Group()
        recorded = self._recorded_group(lease)
        if recorded is None:
            return _Group()
        pgid, started_at = recorded
        leader = spawner.process_started_at(pgid)
        if leader == started_at:
            return _Group(pgid, may_signal=True)
        # An ID isn't reused while its group exists, so another leader means the group is gone.
        if leader is not None or spawner.group_gone(pgid):
            return _Group(seen_gone=True)
        # Without a leader, this is what is left of the harness, or of a later group whose leader
        # has ended too.
        tmpdir = self._home / "tasks" / str(lease.task_id) / "work" / "tmp"
        has_tmpdir = spawner.group_has_tmpdir(pgid, tmpdir)
        restarted = spawner.restarted_since(attempt_started_at)
        # No process survives a restart. But a clock that was set forward can look like one, so a
        # process with the TMPDIR rules out that the group is gone.
        if restarted and not has_tmpdir:
            return _Group(seen_gone=True)
        return _Group(pgid, may_signal=has_tmpdir and not restarted)

    def _record_group_gone(self, lease: Lease, now: int) -> None:
        """Set ``harness_gone_at``, so that no group is looked for again.

        Having no group on record isn't enough for it: a live runner may still start one.
        """
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE leases SET harness_gone_at = ? WHERE attempt_id = ?",
                (now, lease.attempt_id),
            )

    def _recorded_group(self, lease: Lease) -> tuple[int, int] | None:
        """The harness group's ID and its leader's start time, from the lease or else the file.

        Raises ``OSError`` or ``UnicodeDecodeError`` if there is a file that can't be read, or
        something else in its place: a harness may have started, so it doesn't count as missing.
        """
        if lease.harness_pgid is not None and _may_be_harness(lease.harness_pgid):
            return lease.harness_pgid, lease.harness_started_at
        path = self._home / "tasks" / str(lease.task_id) / "run" / "harness.pgid"
        data = _read_if_short(path)
        recorded = None if data is None else _parse_pgid(data.decode("utf-8"))
        return recorded if recorded and _may_be_harness(recorded[0]) else None

    def _release(self, lease: Lease) -> None:
        """Delete the lease of a stopped attempt and apply the retry rule."""
        with transaction(self._conn):
            deleted = self._conn.execute(
                "DELETE FROM leases WHERE attempt_id = ?", (lease.attempt_id,)
            ).rowcount
            task = SqliteStore(self._conn, self._clock).get_task(lease.task_id)
            # A cancelled task stays so, and one whose lease was stuck has already failed.
            if deleted and task.state is TaskState.RUNNING:
                _, reason = self._attempt(lease)
                self.retry_or_fail(task, reason)
                if reason is FailReason.SANDBOX_OFF:
                    self._conn.execute(
                        "UPDATE tasks SET fail_code = ? WHERE id = ?",
                        (ErrorCode.SANDBOX_OFF.name, task.id),
                    )

    def _mark_stuck(self, lease: Lease, now: int, pid: int | None, pgid: int | None) -> None:
        """Fail the task and record what survives, the first time only. The lease stays.

        Changes nothing if the lease was released after it was read: the task may already have a
        new attempt.
        """
        with transaction(self._conn):
            if not self._conn.execute(
                "SELECT 1 FROM leases WHERE attempt_id = ? AND stop_started_at = ?",
                (lease.attempt_id, lease.stop_started_at),
            ).fetchone():
                return
            # A stuck attempt is its task's last one, so a task has at most one such event.
            if self._conn.execute(
                "SELECT 1 FROM audit WHERE task_id = ? AND action = 'lease_stuck'",
                (lease.task_id,),
            ).fetchone():
                return
            attempt, reason = self._attempt(lease)
            event = {
                "at": now,
                "task_id": lease.task_id,
                "actor": "core",
                "action": "lease_stuck",
                "meta": {"attempt": attempt, "pid": pid, "pgid": pgid},
            }
            state = SqliteStore(self._conn, self._clock).get_task(lease.task_id).state
            if state is TaskState.CANCELLED:
                append_audit(self._conn, **event)
                return
            apply_transition(self._conn, expected=state, new=TaskState.FAILED, **event)
            self._conn.execute(
                "UPDATE tasks SET fail_code = ?, fail_reason = ? WHERE id = ?",
                (ErrorCode.LEASE_LOST.name, reason, lease.task_id),
            )

    def retry_or_fail(self, task: Task, reason: FailReason) -> TaskState:
        """Requeue a task whose latest attempt failed, or fail it, and return its new state.

        A task that fails gets ``reason`` as its ``fail_reason``. A task of a live eval run is
        never requeued: each attempt is paid for, and the user named how many there may be.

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
        if task.eval_run_id is None:
            retryable = _RETRYABLE
        else:
            retryable = _LOST if self._is_replay(task.eval_run_id) else frozenset()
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
        if delay is None:
            self._conn.execute("UPDATE tasks SET fail_reason = ? WHERE id = ?", (reason, task.id))
        else:
            self._conn.execute(
                "UPDATE tasks SET not_before = ? WHERE id = ?", (now + delay, task.id)
            )
        return new

    def _is_replay(self, eval_run_id: int) -> bool:
        """Whether the eval run replays recordings, so that its attempts cost nothing."""
        [mode] = self._conn.execute(
            "SELECT mode FROM eval_runs WHERE id = ?", (eval_run_id,)
        ).fetchone()
        return mode == REPLAY


def _may_be_harness(pgid: int) -> bool:
    """False for an ID that must never be signalled as a group, whoever recorded it.

    To ``kill``, group 0 is the caller's own and group 1 is every process. The runner is in the
    daemon's group, so that one is never a harness's either. No group has an ID above ``MAX_PID``.
    """
    return 1 < pgid <= MAX_PID and pgid != os.getpgrp()


def _read_pgid_file(path: Path) -> tuple[int, int] | None:
    """What ``_parse_pgid`` finds in the file, or None if it is missing, too long or not ASCII.

    Raises ``OSError`` if it can't be read or isn't a regular file.
    """
    data = _read_if_short(path)
    try:
        return None if data is None else _parse_pgid(data.decode("ascii"))
    except UnicodeDecodeError:
        return None


def _read_if_short(path: Path) -> bytes | None:
    """The content of a pgid file, or None if it is missing or too long to be the launcher's.

    Never blocks. Raises ``OSError`` if it can't be read or isn't a regular file.
    """
    try:
        with open_run_file(path) as file:
            data = file.read(_MAX_PGID_FILE_BYTES + 1)  # the extra byte tells that it's too long
    except FileNotFoundError:
        return None
    return data if len(data) <= _MAX_PGID_FILE_BYTES else None


def _parse_pgid(text: str) -> tuple[int, int] | None:
    """The ``<pgid> <started_at>`` that ``evalwright launch`` wrote, or None for any other text.

    The launcher puts the whole file in place in one step before it starts the harness. So a file
    with anything else in it isn't the launcher's, and counts as missing.
    """
    if not text.isascii():  # int() takes the digits of other scripts too
        return None
    try:
        pgid, started_at = text.split()
        return int(pgid), int(started_at)
    except ValueError:
        return None


@contextlib.contextmanager
def _collect(failures: list[Exception]) -> Iterator[None]:
    """Add what the block raises to ``failures`` instead of raising it.

    Only for looking at processes and signalling them. A store error must end the round, so no
    store call goes in the block.
    """
    try:
        yield
    except Exception as error:
        failures.append(error)
