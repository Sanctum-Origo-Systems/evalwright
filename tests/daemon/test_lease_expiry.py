"""Lease expiry: ending, stopping and releasing an attempt (SPEC.md#leases-retries-and-caps)."""

import hashlib
import json
import os
import re
import signal
import sqlite3
import sys
import threading
from contextlib import closing
from pathlib import Path

import pytest

from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.types import TaskLabel, TaskState
from evalwright.daemon.identities import issue_tokens, resolve
from evalwright.daemon.leases import FakeSpawner, Leases, Signalled, _read_pgid_file
from evalwright.daemon.spawner import ProcessSpawner
from evalwright.store import db
from evalwright.store.repo import SqliteStore, transaction

NOW = 5000  # when the lease expires
EARLY = 10 - 1500  # 10 s into a lease of 25 minutes, counted from ``NOW``
ATTEMPT = 41
RUNNER, RUNNER_STARTED = 1001, 7
GROUP, GROUP_STARTED = 500, 77
OTHER_GROUP = 600
SELFTEST = 8  # the passing self-test that dispatch found
KEY = ("claude-max", "1.2.3", "ab" * 32, "subscription_login", "ef" * 32)  # and its key
# The test process's own group stands in for the daemon's. Its start time is up to the fake.
NEVER_SIGNALLED = [0, 1, os.getpgrp()]
NEVER_SIGNALLED_IDS = ["zero", "one", "own"]

TERM, KILL = signal.SIGTERM, signal.SIGKILL


class Spawner(FakeSpawner):
    """A ``FakeSpawner`` that also records each group ``group_gone`` is asked about."""

    def __init__(self, clock):
        super().__init__(clock)
        self.group_checks = []

    def group_gone(self, pgid):
        self.group_checks.append(pgid)
        return super().group_gone(pgid)


class RealSpawner(ProcessSpawner):
    """A ``ProcessSpawner`` that also records each signal. It starts nothing."""

    def __init__(self):
        super().__init__(lambda *_: None, Path("/example/evalwright.sock"))
        self.signals = []

    def signal(self, pid_or_pgid, sig, group):
        self.signals.append(Signalled(pid_or_pgid, sig, group))
        super().signal(pid_or_pgid, sig, group)


class Daemon:
    """One running attempt whose lease expires at ``NOW``, and the daemon's view of it.

    Runner and harness group are alive and the lease names both, until a test changes that.
    """

    def __init__(self, home):
        self.home = home
        self.clock = FakeClock(NOW)
        self.spawner = Spawner(self.clock)
        self.restart()
        db.migrate(self.conn)
        self.start_task(ATTEMPT, RUNNER, GROUP)
        self.tokens = issue_tokens(self.store, self.task_id, ATTEMPT, self.clock)

    def start_task(self, attempt_id, runner, group):
        """Add a task with a running attempt, and make it the one that the methods are about."""
        self.spawner.processes |= {runner: RUNNER_STARTED, group: GROUP_STARTED}
        self.task_id = self.store.insert_task(
            owner="user",
            class_="research",
            template="research",
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=TaskLabel.PRIVATE,
        )
        self.start_attempt(attempt_id, 1, runner, group)

    def start_attempt(self, attempt_id, n, runner=RUNNER, group=GROUP):
        self.move(TaskState.QUEUED, TaskState.PREFLIGHT, "preflight_started")
        self.move(TaskState.PREFLIGHT, TaskState.RUNNING, "attempt_started")
        self.write(
            "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) VALUES (?, ?, ?, ?, 'fake', 'fake', '1', 'running', 0, 'e')",
            *(attempt_id, f"uid-of-{attempt_id}", self.task_id, n),
        )
        self.insert_lease(attempt_id, runner, group)

    def restart(self):
        """New objects over the same database file, as after a daemon restart."""
        if hasattr(self, "conn"):
            self.conn.close()
        self.conn = db.connect(self.home / "evalwright.db")
        self.store = SqliteStore(self.conn, self.clock)
        self.leases = Leases(self.conn, self.clock, load(self.home))

    def write(self, sql, *values):
        with transaction(self.conn):
            self.conn.execute(sql, values)

    def insert_lease(self, attempt_id, runner=RUNNER, group=GROUP):
        self.write(
            "INSERT INTO leases (attempt_id, task_id, holder_pid, holder_started_at, harness_pgid, "
            "harness_started_at, expires_at, heartbeat_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            *(attempt_id, self.task_id, runner, RUNNER_STARTED, group, GROUP_STARTED, NOW),
        )

    def move(self, expected, new, action, actor="core"):
        self.store.transition(self.task_id, expected, new, actor=actor, action=action, meta={})

    def cancel(self):
        self.move(TaskState.RUNNING, TaskState.CANCELLED, "cancelled", actor="user")

    def name_group(self, pgid, started_at):
        """Put this harness group on the lease."""
        self.write("UPDATE leases SET harness_pgid = ?, harness_started_at = ?", pgid, started_at)

    def pgid_file(self):
        """The path of ``run/harness.pgid``, in a folder that exists."""
        run = self.home / "tasks" / str(self.task_id) / "run"
        run.mkdir(parents=True, exist_ok=True)
        return run / "harness.pgid"

    def write_pgid_file(self, text):
        self.pgid_file().write_text(text, encoding="utf-8")

    def sandbox_was_off(self, *, dispatched_by=SELFTEST):
        """Leave the attempt as its dispatch and a heartbeat with ``sandbox_off`` do."""
        self.write(
            "INSERT INTO selftests (id, endpoint, harness_version, policy_hash, auth_path, "
            "endpoint_sha256, passed, report_sha256, at) VALUES (?, ?, ?, ?, ?, ?, 1, 'r', 0)",
            *(SELFTEST, *KEY),
        )
        self.write(
            "UPDATE attempts SET selftest_id = ?, error_code = 'SANDBOX_OFF' WHERE id = ?",
            *(dispatched_by, ATTEMPT),
        )

    def failed_selftests(self):
        return self.conn.execute(
            "SELECT endpoint, harness_version, policy_hash, auth_path, endpoint_sha256, "
            "report_sha256, cost_usd, at FROM selftests WHERE passed = 0"
        ).fetchall()

    def end_runner(self):
        del self.spawner.processes[RUNNER]

    def end_group(self, pgid=GROUP):
        self.spawner.processes.pop(pgid, None)
        self.spawner.groups_gone[pgid] = True

    def end_leader(self, *tmpdirs, booted_at=0):
        """End the group's leader but not its children, which have these ``TMPDIR``s.

        The attempt has started at 0, so a later ``booted_at`` is a restart since then.
        """
        del self.spawner.processes[GROUP]
        self.spawner.groups_gone[GROUP] = False
        self.spawner.tmpdirs[GROUP] = list(tmpdirs)
        self.spawner.booted_at = booted_at

    def tmpdir(self, task_id=None):
        """The ``TMPDIR`` of a task's harness, by default of this task's."""
        return self.home / "tasks" / str(task_id or self.task_id) / "work" / "tmp"

    def expire(self, after=0):
        """Call ``expire`` at ``NOW + after`` and return the signals it sent."""
        self.clock.advance(NOW + after - self.clock.now())
        before = len(self.spawner.signals)
        self.leases.expire(self.clock.now(), self.spawner)
        assert not self.conn.in_transaction
        return self.spawner.signals[before:]

    @property
    def task(self):
        return self.store.get_task(self.task_id)

    def attempt(self):
        return self.conn.execute(
            "SELECT terminal_reason, state, ended_at FROM attempts WHERE id = ?", (ATTEMPT,)
        ).fetchone()

    def lease(self):
        """``(stop_started_at, harness_gone_at)``, or None if the row is deleted."""
        return self.conn.execute("SELECT stop_started_at, harness_gone_at FROM leases").fetchone()

    def leased(self):
        """The attempts that have a lease."""
        rows = self.conn.execute("SELECT attempt_id FROM leases ORDER BY attempt_id")
        return [attempt_id for [attempt_id] in rows]

    def revoked_at(self):
        return [resolve(self.store, token).revoked_at for token in self.tokens]

    def events(self, action):
        rows = self.conn.execute(
            "SELECT at, task_id, actor, meta FROM audit WHERE action = ?", (action,)
        )
        return [(*row, json.loads(meta)) for *row, meta in rows]

    def contents(self):
        tables = ("leases", "attempts", "tasks", "identities", "audit", "selftests")
        return [self.conn.execute(f"SELECT * FROM {table}").fetchall() for table in tables]


@pytest.fixture
def daemon(tmp_path):
    daemon = Daemon(tmp_path)
    yield daemon
    daemon.conn.close()


def _both(sig):
    return [(RUNNER, sig, False), (GROUP, sig, True)]


# Ending the attempt


def test_an_expired_lease_ends_the_attempt_and_stops_runner_and_group(daemon):
    assert daemon.expire() == _both(TERM)
    assert daemon.attempt() == ("lease_lost", "worker_lost", NOW)
    assert daemon.revoked_at() == [NOW, NOW]
    assert daemon.lease() == (NOW, None)
    assert daemon.task.state is TaskState.RUNNING
    meta = {"attempt": 1, "terminal_reason": "lease_lost"}
    assert daemon.events("attempt_ended") == [(NOW, daemon.task_id, "core", meta)]


def test_a_lease_that_has_not_expired_is_left_alone(daemon):
    before = daemon.contents()
    assert daemon.expire(-1) == []
    assert daemon.contents() == before


@pytest.mark.parametrize("started_at", [None, RUNNER_STARTED + 1], ids=["absent", "reused"])
def test_a_dead_runner_is_worker_lost_and_its_pid_is_never_signalled(daemon, started_at):
    daemon.end_runner()
    if started_at is not None:
        daemon.spawner.processes[RUNNER] = started_at
    assert daemon.expire() == [(GROUP, TERM, True)]
    assert daemon.attempt() == ("worker_lost", "worker_lost", NOW)
    assert daemon.expire(30) == [(GROUP, KILL, True)]


@pytest.mark.parametrize("restart", [False, True])
def test_a_dead_runner_ends_the_attempt_long_before_its_lease_expires(daemon, restart):
    daemon.end_runner()
    if restart:
        daemon.restart()
    assert daemon.expire(EARLY) == [(GROUP, TERM, True)]
    ended = NOW + EARLY
    assert daemon.attempt() == ("worker_lost", "worker_lost", ended)
    assert daemon.revoked_at() == [ended, ended]
    assert daemon.lease() == (ended, None)
    assert daemon.task.state is TaskState.RUNNING
    meta = {"attempt": 1, "terminal_reason": "worker_lost"}
    assert daemon.events("attempt_ended") == [(ended, daemon.task_id, "core", meta)]

    daemon.end_group()
    if restart:
        daemon.restart()
    assert daemon.expire(EARLY + 5) == []
    assert daemon.lease() is None
    task = daemon.task
    assert (task.state, task.not_before) == (TaskState.QUEUED, ended + 5 + 60)
    meta = {"attempt": 1, "reason": "worker_lost"}
    assert daemon.events("requeued") == [(ended + 5, daemon.task_id, "core", meta)]
    assert len(daemon.events("attempt_ended")) == 1


@pytest.mark.parametrize("started_at", [None, RUNNER_STARTED + 1], ids=["absent", "reused"])
def test_a_harness_that_outlives_its_runner_is_stopped_before_the_lease_expires(daemon, started_at):
    daemon.end_runner()
    if started_at is not None:
        daemon.spawner.processes[RUNNER] = started_at  # another process, which gets no signal
    for after, sig in [(0, TERM), (29, TERM), (30, KILL), (60, KILL)]:
        assert daemon.expire(EARLY + after) == [(GROUP, sig, True)]
        assert daemon.lease() == (NOW + EARLY, None)
        assert daemon.task.state is TaskState.RUNNING
    daemon.end_group()
    assert daemon.expire(EARLY + 61) == []
    assert (daemon.lease(), daemon.task.state) == (None, TaskState.QUEUED)


@pytest.mark.parametrize("alive", [True, False])
def test_a_runner_that_cannot_be_checked_keeps_its_lease(daemon, monkeypatch, capsys, alive):
    before = daemon.contents()
    with monkeypatch.context() as patch:
        _break(daemon, patch, "process_alive")
        for after in (EARLY, -1):
            assert daemon.expire(after) == []
            assert daemon.contents() == before
    assert capsys.readouterr().err == "evalwright: lease of attempt 41 failed: PermissionError\n"
    if not alive:
        daemon.end_runner()
    daemon.expire()
    reason = "lease_lost" if alive else "worker_lost"
    assert daemon.attempt() == (reason, "worker_lost", NOW)


def test_a_failure_after_the_revocation_undoes_the_whole_expiry(daemon):
    daemon.write(
        "CREATE TRIGGER fail_late BEFORE UPDATE ON attempts "
        "WHEN (SELECT count(*) FROM identities WHERE revoked_at IS NOT NULL) = 2 "
        "BEGIN SELECT RAISE(ABORT, 'both are revoked'); END"
    )
    before = daemon.contents()
    with pytest.raises(sqlite3.IntegrityError, match="both are revoked"):
        daemon.expire()
    assert daemon.contents() == before
    assert daemon.revoked_at() == [None, None]
    assert daemon.lease() == (None, None)
    assert daemon.attempt() == (None, "running", None)
    assert daemon.spawner.signals == []


@pytest.mark.parametrize("restart", [False, True])
def test_an_attempt_is_ended_only_once(daemon, restart):
    daemon.expire()
    before = daemon.contents()
    daemon.end_runner()  # would make it worker_lost if it were ended again
    for after in (1, 29, 30, 89):
        if restart:
            daemon.restart()
        daemon.expire(after)
        assert daemon.contents() == before


def test_a_heartbeat_that_comes_first_keeps_the_lease(daemon):
    """The lease is extended after ``expire`` has read it, before it takes the write lock."""

    def extend_first(pid, started_at):
        with closing(db.connect(daemon.home / "evalwright.db")) as conn, transaction(conn):
            conn.execute("UPDATE leases SET expires_at = ?", (NOW + 1500,))
        return True

    daemon.spawner.process_alive = extend_first
    assert daemon.expire() == []
    assert daemon.lease() == (None, None)
    assert daemon.attempt() == (None, "running", None)
    assert daemon.revoked_at() == [None, None]


# Stopping


@pytest.mark.parametrize("restart", [False, True])
def test_sigkill_comes_30_seconds_after_the_stop_started(daemon, restart):
    daemon.expire()
    for after, sig in [(29, TERM), (30, KILL), (60, KILL)]:
        if restart:
            daemon.restart()
        assert daemon.expire(after) == _both(sig)


def test_a_process_that_exits_before_its_signal_does_not_end_the_call(daemon):
    record = daemon.spawner.signal

    def exit_first(target, sig, group):
        record(target, sig, group)
        raise ProcessLookupError

    daemon.spawner.signal = exit_first
    assert daemon.expire() == _both(TERM)


def test_a_group_without_its_leader_is_signalled_until_it_is_gone(daemon):
    daemon.end_leader(Path("/example/tmp"), daemon.tmpdir())
    assert daemon.expire() == _both(TERM)
    assert daemon.expire(30) == _both(KILL)
    daemon.end_group()
    assert daemon.expire(31) == [(RUNNER, KILL, False)]
    assert daemon.lease() == (NOW, NOW + 31)


def test_a_group_seen_gone_is_never_looked_at_again(daemon):
    daemon.end_group()
    assert daemon.expire() == [(RUNNER, TERM, False)]
    assert daemon.lease() == (NOW, NOW)
    assert daemon.spawner.group_checks == [GROUP]

    daemon.spawner.processes[GROUP] = GROUP_STARTED
    daemon.spawner.groups_gone[GROUP] = False
    daemon.write_pgid_file(f"{GROUP} {GROUP_STARTED}")
    for after, sig in [(1, TERM), (30, KILL), (90, KILL)]:
        daemon.restart()
        assert daemon.expire(after) == [(RUNNER, sig, False)]
    assert daemon.lease() == (NOW, NOW)
    assert daemon.spawner.group_checks == [GROUP]


# A group without a leader, which may not be the harness's


@pytest.mark.parametrize("whose", ["none", "another-task", "this-task-before-a-restart"])
def test_a_group_that_may_not_be_the_harness_is_never_signalled_but_gets_stuck(daemon, whose):
    if whose == "none":
        daemon.end_leader()
    elif whose == "another-task":
        daemon.end_leader(daemon.tmpdir(daemon.task_id + 1))
    else:
        daemon.end_leader(daemon.tmpdir(), booted_at=1)
    daemon.end_runner()
    for after in (0, 31, 89):
        assert daemon.expire(after) == []
        assert daemon.lease() == (NOW, None)
        assert daemon.task.state is TaskState.RUNNING
    for after in (90, 500):
        assert daemon.expire(after) == []
        assert (daemon.task.state, daemon.task.fail_code) == (TaskState.FAILED, "LEASE_LOST")
        meta = {"attempt": 1, "pid": None, "pgid": GROUP}
        assert daemon.events("lease_stuck") == [(NOW + 90, daemon.task_id, "core", meta)]
        assert daemon.lease() == (NOW, None)
    daemon.end_group()
    assert daemon.expire(501) == []
    assert (daemon.lease(), daemon.task.state) == (None, TaskState.FAILED)


@pytest.mark.parametrize("another_task", [False, True])
def test_after_a_restart_a_group_without_the_tmpdir_is_gone(daemon, another_task):
    tmpdirs = [daemon.tmpdir(daemon.task_id + 1)] if another_task else []
    daemon.end_leader(*tmpdirs, booted_at=1)
    assert daemon.expire() == [(RUNNER, TERM, False)]
    assert daemon.lease() == (NOW, NOW)
    assert daemon.spawner.group_checks == [GROUP]

    # From here on it would get a signal, if it were looked at again.
    daemon.spawner.tmpdirs[GROUP] = [daemon.tmpdir()]
    daemon.spawner.booted_at = 0
    daemon.end_runner()
    assert daemon.expire(10) == []
    assert daemon.spawner.group_checks == [GROUP]
    assert daemon.lease() is None
    assert (daemon.task.state, daemon.task.not_before) == (TaskState.QUEUED, NOW + 10 + 60)


def test_a_group_with_its_leader_is_judged_by_the_start_time_alone(daemon):
    daemon.spawner.booted_at = 1
    assert daemon.expire() == _both(TERM)


@pytest.mark.parametrize("method", ["group_has_tmpdir", "restarted_since"])
@pytest.mark.parametrize("booted_at", [0, 1])
@pytest.mark.parametrize("ours", [False, True])
def test_a_question_that_raises_releases_and_signals_nothing(
    daemon, monkeypatch, capsys, method, booted_at, ours
):
    def fail(*args):
        raise PermissionError(1, "marker", "/marker")

    daemon.end_leader(*([daemon.tmpdir()] if ours else []), booted_at=booted_at)
    daemon.end_runner()
    with monkeypatch.context() as patch:
        patch.setattr(daemon.spawner, method, fail)
        for after in (0, 31, 89):
            assert daemon.expire(after) == []
            assert daemon.lease() == (NOW, None)
            assert daemon.task.state is TaskState.RUNNING
    assert capsys.readouterr().err == "evalwright: lease of attempt 41 failed: PermissionError\n"
    daemon.end_group()
    assert daemon.expire(89) == []
    assert (daemon.lease(), daemon.task.state) == (None, TaskState.QUEUED)


# The process that is left ignores SIGTERM. It is a Python one, since macOS may hide the
# environment of its own programs.
_STUBBORN = (
    "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "print('ready', flush=True); signal.pause()"
)
LEAVES_PYTHON = [
    sys.executable,
    "-c",
    f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {_STUBBORN!r}])",
]
LEAVES_SLEEP = ["sh", "-c", "sleep 120 & echo ready"]


def _use_real_group(daemon, pgid, *, restarted=False):
    """Name a real group on the lease, whose runner is dead, and look at it with a real spawner."""
    daemon.spawner = RealSpawner()
    daemon.name_group(pgid, GROUP_STARTED)
    daemon.write("UPDATE attempts SET started_at = ?", 0 if restarted else 2**40)


def _wait_until_gone(daemon, pgid):
    while not daemon.spawner.group_gone(pgid):  # ``no_hang`` ends it
        threading.Event().wait(0.01)


@pytest.mark.parametrize("command", [LEAVES_SLEEP, LEAVES_PYTHON], ids=["sleep", "another-task"])
def test_a_real_group_of_somebody_else_still_runs(daemon, leaderless_group, no_hang, command):
    pgid = leaderless_group(command, TMPDIR=str(daemon.tmpdir(daemon.task_id + 1)))
    _use_real_group(daemon, pgid)
    for after in (0, 31, 90):
        assert daemon.expire(after) == []
        assert not daemon.spawner.group_gone(pgid)
    assert daemon.task.state is TaskState.FAILED
    assert len(daemon.events("lease_stuck")) == 1
    os.killpg(pgid, KILL)
    _wait_until_gone(daemon, pgid)
    assert daemon.expire(91) == []
    assert daemon.lease() is None


def test_what_is_left_of_a_real_harness_is_stopped(daemon, leaderless_group, no_hang):
    pgid = leaderless_group(LEAVES_PYTHON, TMPDIR=str(daemon.tmpdir()))
    _use_real_group(daemon, pgid)
    assert daemon.expire() == [(pgid, TERM, True)]
    assert daemon.expire(29) == [(pgid, TERM, True)]
    assert daemon.expire(30) == [(pgid, KILL, True)]
    _wait_until_gone(daemon, pgid)
    assert daemon.expire(31) == []
    assert (daemon.lease(), daemon.task.state) == (None, TaskState.QUEUED)


def test_after_a_restart_a_real_group_is_spared_and_the_lease_released(daemon, leaderless_group):
    pgid = leaderless_group(LEAVES_SLEEP)
    _use_real_group(daemon, pgid, restarted=True)
    assert daemon.expire() == []
    assert (daemon.lease(), daemon.task.state) == (None, TaskState.QUEUED)
    assert not daemon.spawner.group_gone(pgid)


# Release


@pytest.mark.parametrize("last", ["runner", "group"])
def test_the_lease_is_released_once_both_are_gone(daemon, last):
    first, second = daemon.end_group, daemon.end_runner
    if last == "group":
        first, second = second, first
    daemon.expire()
    first()
    daemon.expire(10)
    assert daemon.lease() is not None
    assert daemon.task.state is TaskState.RUNNING
    daemon.write(
        "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, state, "
        "started_at, evidence_dir) VALUES (42, 'uid-2', ?, 2, 'fake', 'fake', '1', 'ok', 0, 'e')",
        daemon.task_id,
    )
    with pytest.raises(sqlite3.IntegrityError, match=r"leases\.task_id"):
        daemon.insert_lease(42)
    daemon.write("DELETE FROM attempts WHERE id = 42")

    second()
    assert daemon.expire(20) == []
    assert daemon.lease() is None
    task = daemon.task
    assert (task.state, task.not_before) == (TaskState.QUEUED, NOW + 20 + 60)
    meta = {"attempt": 1, "reason": "lease_lost"}
    assert daemon.events("requeued") == [(NOW + 20, daemon.task_id, "core", meta)]

    after = daemon.contents()
    assert daemon.expire(200) == []
    assert daemon.contents() == after


def test_a_failed_retry_rule_keeps_the_lease(daemon):
    daemon.expire()
    daemon.end_runner()
    daemon.end_group()
    daemon.write(
        "CREATE TRIGGER fail_late BEFORE UPDATE ON tasks "
        "BEGIN SELECT RAISE(ABORT, 'no requeue'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="no requeue"):
        daemon.expire(10)
    assert daemon.lease() is not None
    daemon.write("DROP TRIGGER fail_late")
    daemon.expire(20)
    assert (daemon.lease(), daemon.task.state) == (None, TaskState.QUEUED)


def test_a_cancelled_task_is_stopped_and_stays_cancelled(daemon):
    daemon.cancel()
    cancelled = daemon.task
    assert daemon.expire() == _both(TERM)
    assert daemon.expire(30) == _both(KILL)
    assert daemon.revoked_at() == [NOW, NOW]
    daemon.end_runner()
    daemon.end_group()
    daemon.expire(60)
    assert daemon.lease() is None
    assert daemon.task == cancelled


def test_a_cancelled_task_whose_runner_is_dead_stays_cancelled(daemon):
    daemon.cancel()
    cancelled = daemon.task
    daemon.end_runner()
    assert daemon.expire(EARLY) == [(GROUP, TERM, True)]
    assert daemon.attempt() == ("worker_lost", "worker_lost", NOW + EARLY)
    daemon.end_group()
    assert daemon.expire(EARLY + 30) == []
    assert (daemon.lease(), daemon.task) == (None, cancelled)
    assert daemon.events("requeued") == []


# Stuck


@pytest.mark.parametrize(
    ("survivor", "pid", "pgid"),
    [("both", RUNNER, GROUP), ("runner", RUNNER, None), ("group", None, GROUP)],
)
def test_a_stuck_lease_fails_the_task_and_is_recorded_once(daemon, survivor, pid, pgid):
    daemon.expire()
    if survivor == "runner":
        daemon.end_group()
    if survivor == "group":
        daemon.end_runner()
    daemon.expire(89)
    assert daemon.task.state is TaskState.RUNNING
    assert daemon.events("lease_stuck") == []

    for after in (90, 91, 500):
        daemon.restart()
        assert {sig for _, sig, _ in daemon.expire(after)} == {KILL}
        task = daemon.task
        assert (task.state, task.fail_code) == (TaskState.FAILED, "LEASE_LOST")
        assert (task.finished_at, task.not_before) == (NOW + 90, 0)
        meta = {"attempt": 1, "pid": pid, "pgid": pgid}
        assert daemon.events("lease_stuck") == [(NOW + 90, daemon.task_id, "core", meta)]
        assert daemon.lease() is not None

    failed = daemon.task
    daemon.spawner.processes.pop(RUNNER, None)
    daemon.end_group()
    assert daemon.expire(600) == []
    assert daemon.lease() is None
    assert daemon.task == failed
    assert daemon.events("requeued") == []


def test_a_stuck_lease_of_a_cancelled_task_is_recorded_and_the_task_stays_cancelled(daemon):
    daemon.cancel()
    cancelled = daemon.task
    daemon.expire()
    for after in (90, 120):
        daemon.expire(after)
        assert daemon.task == cancelled
        meta = {"attempt": 1, "pid": RUNNER, "pgid": GROUP}
        assert daemon.events("lease_stuck") == [(NOW + 90, daemon.task_id, "core", meta)]
        assert daemon.lease() is not None
    daemon.end_runner()
    daemon.end_group()
    daemon.expire(130)
    assert (daemon.lease(), daemon.task) == (None, cancelled)


def test_an_attempt_found_gone_after_90_seconds_was_not_stuck(daemon):
    daemon.expire()
    daemon.end_runner()
    daemon.end_group()
    daemon.expire(300)
    assert daemon.lease() is None
    assert daemon.task.state is TaskState.QUEUED
    assert daemon.events("lease_stuck") == []


# A heartbeat said that the sandbox was off


OFF_REPORT = hashlib.sha256(b'{"attempt":41,"reason":"SANDBOX_OFF"}').hexdigest()


def _error_code(daemon):
    return daemon.conn.execute(
        "SELECT error_code FROM attempts WHERE id = ?", (ATTEMPT,)
    ).fetchone()


@pytest.mark.parametrize("fixture", [False, True], ids=["real", "fixture"])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("alive", [False, True], ids=["worker-lost", "lease-lost"])
def test_a_run_without_its_sandbox_fails_its_task_for_good(daemon, alive, restart, fixture):
    daemon.sandbox_was_off()
    if fixture:
        daemon.write(
            "INSERT INTO eval_runs (id, mode, suite, k, endpoint, harness_version, started_at) "
            "VALUES (3, 'replay', 'mvp-v1', 1, 'fake', '1', 0)"
        )
        daemon.write("UPDATE tasks SET eval_run_id = 3")
    if not alive:
        daemon.end_runner()
    if restart:
        daemon.restart()
    daemon.expire()
    assert daemon.attempt() == ("error", "error", NOW)
    assert _error_code(daemon) == ("SANDBOX_OFF",)
    assert daemon.failed_selftests() == [(*KEY, OFF_REPORT, 0.0, NOW)]
    assert daemon.revoked_at() == [NOW, NOW]
    meta = {"attempt": 1, "terminal_reason": "error"}
    assert daemon.events("attempt_ended") == [(NOW, daemon.task_id, "core", meta)]
    assert daemon.task.state is TaskState.RUNNING  # until the group is gone

    if restart:
        daemon.restart()
    daemon.spawner.processes.clear()
    daemon.end_group()
    daemon.expire(10)
    task = daemon.task
    assert daemon.lease() is None
    assert (task.state, task.finished_at) == (TaskState.FAILED, NOW + 10)
    assert (task.fail_code, task.fail_reason) == ("SANDBOX_OFF", "sandbox_off")
    assert daemon.events("requeued") == []
    assert len(daemon.failed_selftests()) == 1


def test_a_cancelled_run_without_its_sandbox_adds_the_row_and_the_task_stays_cancelled(daemon):
    daemon.sandbox_was_off()
    daemon.cancel()
    cancelled = daemon.task
    daemon.end_runner()
    daemon.end_group()
    daemon.expire()
    assert daemon.attempt() == ("error", "error", NOW)
    assert daemon.failed_selftests() == [(*KEY, OFF_REPORT, 0.0, NOW)]
    assert (daemon.lease(), daemon.task) == (None, cancelled)


def test_a_run_without_its_sandbox_whose_group_survives_is_stuck(daemon):
    daemon.sandbox_was_off()
    daemon.end_runner()
    for after in (0, 90, 120):
        daemon.expire(after)
    failed = daemon.task
    assert (failed.state, failed.fail_code) == (TaskState.FAILED, "LEASE_LOST")
    assert failed.fail_reason == "sandbox_off"
    meta = {"attempt": 1, "pid": None, "pgid": GROUP}
    assert daemon.events("lease_stuck") == [(NOW + 90, daemon.task_id, "core", meta)]
    daemon.end_group()
    daemon.expire(130)
    assert (daemon.lease(), daemon.task) == (None, failed)
    assert len(daemon.failed_selftests()) == 1


def test_an_attempt_that_knows_no_self_test_adds_no_row(daemon):
    daemon.sandbox_was_off(dispatched_by=None)
    daemon.end_runner()
    daemon.end_group()
    daemon.expire()
    assert daemon.attempt() == ("error", "error", NOW)
    assert daemon.failed_selftests() == []
    assert (daemon.task.state, daemon.task.fail_code) == (TaskState.FAILED, "SANDBOX_OFF")


def test_a_row_that_cannot_be_added_leaves_the_attempt_running(daemon):
    daemon.sandbox_was_off()
    daemon.write(
        "CREATE TRIGGER fail BEFORE INSERT ON selftests BEGIN SELECT RAISE(ABORT, 'injected'); END"
    )
    before = daemon.contents()
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        daemon.expire()
    assert daemon.contents() == before
    assert daemon.attempt() == (None, "running", None)


def _run_before_marking_stuck(daemon, step):
    """Make the next ``expire`` run ``step`` after its last signal, just before the stuck rule."""
    daemon.end_runner()  # so the group's signal is the only one
    record = daemon.spawner.signal

    def signal_then_step(target, sig, group):
        record(target, sig, group)
        step()

    daemon.spawner.signal = signal_then_step


def test_a_lease_released_by_another_expirer_does_not_fail_the_next_attempt(daemon):
    daemon.expire()
    during = []

    def release_and_start_attempt_2():
        daemon.end_group()
        with closing(db.connect(daemon.home / "evalwright.db")) as conn:
            other = Leases(conn, daemon.clock, load(daemon.home))
            other.expire(daemon.clock.now(), daemon.spawner)
        assert (daemon.lease(), daemon.task.state) == (None, TaskState.QUEUED)
        daemon.start_attempt(42, 2)
        during.append(daemon.contents())

    _run_before_marking_stuck(daemon, release_and_start_attempt_2)
    assert daemon.expire(90) == [(GROUP, KILL, True)]
    assert [daemon.contents()] == during
    assert daemon.task.state is TaskState.RUNNING
    assert daemon.leased() == [42]
    assert daemon.events("lease_stuck") == []


def test_a_lease_whose_stop_started_at_has_changed_is_not_marked_stuck(daemon):
    daemon.expire()
    _run_before_marking_stuck(
        daemon, lambda: daemon.write("UPDATE leases SET stop_started_at = ?", NOW + 1)
    )
    daemon.expire(90)
    assert daemon.task.state is TaskState.RUNNING
    assert daemon.events("lease_stuck") == []


# A lease that can't be checked


def _deny(path):
    path.write_text(f"{OTHER_GROUP} {GROUP_STARTED}")
    path.chmod(0)


def _link(path):
    target = path.with_name("elsewhere")
    target.write_text(f"{OTHER_GROUP} {GROUP_STARTED}")
    path.symlink_to(target)


@pytest.mark.parametrize(
    ("spoil", "error"),
    [
        pytest.param(_deny, "PermissionError", id="denied"),
        pytest.param(lambda path: path.mkdir(), "IsADirectoryError", id="folder"),
        pytest.param(lambda path: path.write_bytes(b"\xff 77"), "UnicodeDecodeError", id="bytes"),
        pytest.param(os.mkfifo, "OSError", id="fifo"),
        pytest.param(_link, "OSError", id="symlink"),
    ],
)
def test_an_unreadable_file_holds_up_only_its_own_lease(daemon, capsys, no_hang, spoil, error):
    line = f"evalwright: lease of attempt 42 failed: {error}\n"
    first = daemon.task_id
    daemon.start_task(42, 1002, OTHER_GROUP)
    second = daemon.task_id
    daemon.write(
        "UPDATE leases SET harness_pgid = NULL, harness_started_at = NULL WHERE attempt_id = 42"
    )
    spoil(daemon.pgid_file())
    daemon.start_task(43, 1003, 700)
    third = daemon.task_id

    def states():
        return [daemon.store.get_task(task_id).state for task_id in (first, second, third)]

    # The second runner is known to live, so it is still told to stop.
    assert daemon.expire() == [
        *_both(TERM),
        (1002, TERM, False),
        (1003, TERM, False),
        (700, TERM, True),
    ]
    assert capsys.readouterr().err == line

    daemon.spawner.processes.clear()
    daemon.spawner.groups_gone |= {GROUP: True, 700: True}
    assert daemon.expire(10) == []
    assert capsys.readouterr().err == ""
    assert daemon.leased() == [42]
    assert states() == [TaskState.QUEUED, TaskState.RUNNING, TaskState.QUEUED]

    daemon.expire(89)
    assert states()[1] is TaskState.RUNNING
    for after in (90, 91):
        daemon.expire(after)
        task = daemon.store.get_task(second)
        assert (task.state, task.fail_code) == (TaskState.FAILED, "LEASE_LOST")
        meta = {"attempt": 1, "pid": None, "pgid": None}
        assert daemon.events("lease_stuck") == [(NOW + 90, second, "core", meta)]
        assert daemon.leased() == [42]


def _break(daemon, monkeypatch, method):
    """Make this method of the spawner raise for the first task's processes."""
    works = getattr(daemon.spawner, method)

    def fail(target, *args):
        if target in (RUNNER, GROUP):
            raise PermissionError(1, "marker", "/marker")
        return works(target, *args)

    monkeypatch.setattr(daemon.spawner, method, fail)


@pytest.mark.parametrize("method", ["process_alive", "process_started_at", "group_gone", "signal"])
def test_a_spawner_error_holds_up_only_its_own_lease(daemon, monkeypatch, capsys, method):
    first = daemon.task_id
    daemon.start_task(42, 1002, OTHER_GROUP)
    daemon.expire()
    daemon.end_group()
    if method in ("process_started_at", "group_gone"):
        daemon.end_runner()  # only the group's check stands in the way of the release
    del daemon.spawner.processes[1002]
    daemon.end_group(OTHER_GROUP)
    _break(daemon, monkeypatch, method)
    assert capsys.readouterr().err == ""

    daemon.expire(10)
    line = "evalwright: lease of attempt 41 failed: PermissionError\n"
    assert capsys.readouterr().err == line
    assert daemon.leased() == [ATTEMPT]
    assert daemon.task.state is TaskState.QUEUED
    assert daemon.store.get_task(first).state is TaskState.RUNNING
    daemon.expire(90)
    assert daemon.store.get_task(first).state is TaskState.FAILED
    assert daemon.leased() == [ATTEMPT]


def test_two_failures_of_one_lease_are_logged_as_one_line(daemon, monkeypatch, capsys):
    _break(daemon, monkeypatch, "signal")
    daemon.expire()
    line = "evalwright: lease of attempt 41 failed: PermissionError\n"
    assert capsys.readouterr().err == line


def test_an_attempt_whose_runner_cannot_be_checked_is_ended_later(daemon, monkeypatch, capsys):
    daemon.start_task(42, 1002, OTHER_GROUP)
    with monkeypatch.context() as patch:
        _break(daemon, patch, "process_alive")
        assert daemon.expire() == [(1002, TERM, False), (OTHER_GROUP, TERM, True)]
    line = "evalwright: lease of attempt 41 failed: PermissionError\n"
    assert capsys.readouterr().err == line
    assert daemon.attempt() == (None, "running", None)
    daemon.expire(30)
    assert daemon.attempt() == ("lease_lost", "worker_lost", NOW + 30)


def test_a_failure_is_logged_again_only_after_a_change(daemon, capsys, no_hang):
    def lines(after):
        daemon.expire(after)
        return capsys.readouterr().err.splitlines()

    def failed(attempt_id, error):
        return f"evalwright: lease of attempt {attempt_id} failed: {error}"

    first = daemon.pgid_file()
    daemon.start_task(42, 1002, OTHER_GROUP)
    second = daemon.pgid_file()
    daemon.name_group(None, None)
    os.mkfifo(first)
    second.mkdir()  # no second fifo: no_hang interrupts only one call
    assert lines(0) == [failed(41, "OSError"), failed(42, "IsADirectoryError")]
    assert lines(1) == []

    first.unlink()
    first.mkdir()
    assert lines(2) == [failed(41, "IsADirectoryError")]
    assert lines(3) == []

    first.rmdir()  # no file is a good check, and the live runner keeps the lease
    assert lines(4) == []
    first.mkdir()
    assert lines(5) == [failed(41, "IsADirectoryError")]
    assert lines(6) == []

    daemon.restart()
    assert lines(7) == [failed(41, "IsADirectoryError"), failed(42, "IsADirectoryError")]


def test_a_runner_that_cannot_be_checked_is_logged_once(daemon, monkeypatch, capsys):
    line = "evalwright: lease of attempt 41 failed: PermissionError\n"
    with monkeypatch.context() as patch:
        _break(daemon, patch, "process_alive")
        daemon.expire()
        daemon.expire(1)
    assert capsys.readouterr().err == line
    daemon.expire(2)
    _break(daemon, monkeypatch, "process_alive")
    daemon.expire(3)
    assert capsys.readouterr().err == line


# The harness group from run/harness.pgid


def test_the_file_names_the_group_when_the_lease_does_not(daemon, tmp_path, monkeypatch):
    other = tmp_path / "other"  # neither HOME nor the current folder says where the file is
    other.mkdir()
    monkeypatch.setenv("HOME", str(other))
    monkeypatch.chdir(other)
    daemon.name_group(None, None)
    daemon.write_pgid_file(f"{GROUP} {GROUP_STARTED}")
    assert daemon.expire() == _both(TERM)
    daemon.end_runner()
    assert daemon.expire(30) == [(GROUP, KILL, True)]
    assert daemon.lease() == (NOW, None)
    daemon.end_group()
    daemon.expire(31)
    assert daemon.lease() is None
    assert daemon.task.state is TaskState.QUEUED


def test_the_lease_goes_before_the_file(daemon):
    daemon.spawner.processes[OTHER_GROUP] = 88
    daemon.write_pgid_file(f"{OTHER_GROUP} 88")
    assert daemon.expire() == _both(TERM)


def test_no_file_means_no_group(daemon):
    daemon.name_group(None, None)
    assert daemon.expire() == [(RUNNER, TERM, False)]
    daemon.end_runner()
    assert daemon.expire(10) == []
    assert daemon.lease() is None
    assert daemon.task.state is TaskState.QUEUED
    assert daemon.spawner.group_checks == []


def test_a_harness_that_starts_late_is_still_stopped(daemon):
    daemon.name_group(None, None)
    assert daemon.expire() == [(RUNNER, TERM, False)]
    assert daemon.lease() == (NOW, None)
    daemon.write_pgid_file(f"{GROUP} {GROUP_STARTED}")
    assert daemon.expire(10) == _both(TERM)


@pytest.mark.parametrize("text", ["", "500", "500 77 1", "500 x", "x 77", "é 77", "\u0665 77"])
def test_a_file_the_launcher_did_not_write_counts_as_missing(daemon, text):
    daemon.name_group(None, None)
    daemon.write_pgid_file(text)
    assert daemon.expire() == [(RUNNER, TERM, False)]
    assert daemon.lease() == (NOW, None)


def test_a_file_that_is_too_long_counts_as_missing(daemon):
    daemon.name_group(None, None)
    text = f"{GROUP} {GROUP_STARTED}\n"
    daemon.write_pgid_file(text + " " * 4097)
    assert daemon.expire() == [(RUNNER, TERM, False)]
    daemon.write_pgid_file(text.ljust(4097))
    assert daemon.expire(1) == [(RUNNER, TERM, False)]
    assert daemon.lease() == (NOW, None)
    daemon.write_pgid_file(text.ljust(4096))
    assert daemon.expire(2) == _both(TERM)


def test_what_the_runner_reads_from_the_file(daemon):
    path = daemon.pgid_file()
    assert _read_pgid_file(path) is None
    text = f"{GROUP} {GROUP_STARTED}"
    for content, expected in [
        (text, (GROUP, GROUP_STARTED)),
        (text.ljust(4096), (GROUP, GROUP_STARTED)),
        (text.ljust(4097), None),
        ("é 77", None),
    ]:
        path.write_text(content, encoding="utf-8")
        assert _read_pgid_file(path) == expected


@pytest.mark.parametrize("spoil", [os.mkfifo, _link], ids=["fifo", "symlink"])
def test_the_runner_reads_only_a_regular_file(daemon, no_hang, spoil):
    path = daemon.pgid_file()
    spoil(path)
    with pytest.raises(OSError, match=re.escape(str(path))):
        _read_pgid_file(path)


# Which group may be signalled


def _assert_never_a_group(daemon, pgid):
    assert pgid not in daemon.spawner.group_checks
    assert (pgid, True) not in [(target, group) for target, _, group in daemon.spawner.signals]


@pytest.mark.parametrize("pgid", NEVER_SIGNALLED, ids=NEVER_SIGNALLED_IDS)
@pytest.mark.parametrize("where", ["lease", "file"])
@pytest.mark.parametrize("leader", [True, False], ids=["leader", "no-leader"])
def test_some_ids_are_never_a_harness_group(daemon, pgid, where, leader):
    if leader:
        daemon.spawner.processes[pgid] = 88
    daemon.spawner.groups_gone[pgid] = False
    if where == "lease":
        daemon.name_group(pgid, 88)
    else:
        daemon.name_group(None, None)
        daemon.write_pgid_file(f"{pgid} 88")
    for after, sig in [(0, TERM), (29, TERM), (30, KILL), (90, KILL)]:
        assert daemon.expire(after) == [(RUNNER, sig, False)]
        assert daemon.lease() == (NOW, None)
    _assert_never_a_group(daemon, pgid)


@pytest.mark.parametrize("pgid", NEVER_SIGNALLED, ids=NEVER_SIGNALLED_IDS)
def test_the_file_replaces_an_id_on_the_lease_that_is_never_a_harness_group(daemon, pgid):
    daemon.spawner.processes |= {pgid: 88, OTHER_GROUP: 99}
    daemon.name_group(pgid, 88)
    daemon.write_pgid_file(f"{OTHER_GROUP} 99")
    for after, sig in [(0, TERM), (30, KILL), (90, KILL)]:
        assert daemon.expire(after) == [(RUNNER, sig, False), (OTHER_GROUP, sig, True)]
    _assert_never_a_group(daemon, pgid)


@pytest.mark.parametrize("pgid", [2**31, 99999999999])
def test_a_file_with_an_id_that_is_too_large_counts_as_missing(daemon, pgid):
    daemon.name_group(None, None)
    daemon.write_pgid_file(f"{pgid} 5")
    daemon.end_runner()
    assert daemon.expire() == []
    assert daemon.lease() is None
    assert daemon.task.state is TaskState.QUEUED
    assert daemon.spawner.group_checks == []


def test_the_largest_id_may_be_a_harness_group(daemon):
    largest = 2**31 - 1
    daemon.name_group(None, None)
    daemon.write_pgid_file(f"{largest} 5")
    daemon.spawner.processes[largest] = 5
    assert daemon.expire() == [(RUNNER, TERM, False), (largest, TERM, True)]


@pytest.mark.parametrize("where", ["lease", "file"])
def test_a_reused_group_id_means_the_harness_group_is_gone(daemon, where):
    if where == "file":
        daemon.name_group(None, None)
        daemon.write_pgid_file(f"{GROUP} {GROUP_STARTED}")
    daemon.spawner.processes[GROUP] = GROUP_STARTED + 1
    daemon.spawner.groups_gone[GROUP] = False  # it exists, but it is another one
    assert daemon.expire() == [(RUNNER, TERM, False)]
    assert daemon.lease() == (NOW, NOW)
    daemon.end_runner()
    assert daemon.expire(10) == []
    assert daemon.lease() is None
    assert daemon.task.state is TaskState.QUEUED
