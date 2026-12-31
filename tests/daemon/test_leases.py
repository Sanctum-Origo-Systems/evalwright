"""Leases, the retry rule and the fake spawner (SPEC.md#leases-retries-and-caps)."""

import json
import signal
import sqlite3
from contextlib import closing

import pytest

from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Attempt, AttemptState, TaskLabel, TaskState
from evalwright.daemon.leases import FailReason, FakeSpawner, Leases
from evalwright.store import db
from evalwright.store.repo import SqliteStore, transaction

NOW = 1000
TTL = 1500
ATTEMPT = 41
EVAL_RUN = 3

RETRYABLE = [
    FailReason.HARNESS_EXIT,
    FailReason.WORKER_LOST,
    FailReason.LEASE_LOST,
    FailReason.PROVIDER_ERROR,
    FailReason.OUTPUT_CHECK,
]
NOT_RETRYABLE = [
    FailReason.PREFLIGHT_FAILED,
    FailReason.LABEL_BLOCKED,
    FailReason.INVALID_SPEC,
    FailReason.WALL_CLOCK_CAP,
    FailReason.TURN_CAP,
    FailReason.CANCELLED,
    FailReason.EVIDENCE_MISSING,
    FailReason.SANDBOX_OFF,
]
LOST = [FailReason.WORKER_LOST, FailReason.LEASE_LOST]


@pytest.fixture
def conn(tmp_path):
    with closing(db.connect(tmp_path / "evalwright.db")) as connection:
        db.migrate(connection)
        yield connection


@pytest.fixture
def clock():
    return FakeClock(NOW)


@pytest.fixture
def store(conn, clock):
    return SqliteStore(conn, clock)


@pytest.fixture
def leases(conn, clock, tmp_path):
    return Leases(conn, clock, load(tmp_path))


@pytest.fixture
def spawner(clock):
    return FakeSpawner(clock)


def _add_task(conn, store, *, fixture=False, mode="replay"):
    if fixture:
        with transaction(conn):
            conn.execute(
                "INSERT INTO eval_runs (id, mode, suite, k, endpoint, harness_version, started_at) "
                "VALUES (?, ?, 'mvp-v1', 1, 'fake', '1.0.0', 0)",
                (EVAL_RUN, mode),
            )
    return store.insert_task(
        owner="user",
        class_="research",
        template="research",
        spec_path="spec.md",
        spec_sha256="a" * 64,
        label=TaskLabel.PRIVATE,
        eval_run_id=EVAL_RUN if fixture else None,
    )


def _move(store, task_id, *states):
    """Take a task through ``states``, the first of which it is in."""
    for expected, new in zip(states, states[1:], strict=False):
        actor = "user" if new is TaskState.CANCELLED else "core"
        action = "cancelled" if new is TaskState.CANCELLED else "attempt_started"
        store.transition(task_id, expected, new, actor=actor, action=action, meta={})


def _add_attempt(conn, task_id, n=1, attempt_id=None):
    with transaction(conn):
        return conn.execute(
            "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) VALUES (?, ?, ?, ?, 'fake', 'fake', '1', 'running', 0, 'e')",
            (attempt_id, f"uid-{task_id}-{n}", task_id, n),
        ).lastrowid


def _start(conn, store, task_id, n=1):
    """Give a queued task its attempt ``n``."""
    _move(store, task_id, TaskState.QUEUED, TaskState.PREFLIGHT, TaskState.RUNNING)
    return _add_attempt(conn, task_id, n)


def _add_lease(conn, attempt_id, task_id):
    with transaction(conn):
        conn.execute(
            "INSERT INTO leases (attempt_id, task_id, holder_pid, holder_started_at, expires_at, "
            "heartbeat_at) VALUES (?, ?, 1001, 7, ?, ?)",
            (attempt_id, task_id, NOW + TTL, NOW),
        )


@pytest.fixture
def lease(conn, store):
    """The lease of attempt ``ATTEMPT``, taken at ``NOW``. Its value is the task's ID."""
    task_id = _add_task(conn, store)
    _add_attempt(conn, task_id, attempt_id=ATTEMPT)
    _add_lease(conn, ATTEMPT, task_id)
    return task_id


def _times(conn):
    return conn.execute("SELECT heartbeat_at, expires_at FROM leases").fetchone()


def _harness(conn):
    return conn.execute("SELECT harness_pgid, harness_started_at FROM leases").fetchone()


def _contents(conn):
    tables = ("leases", "attempts", "tasks", "audit")
    return [conn.execute(f"SELECT * FROM {table}").fetchall() for table in tables]


def _last_audit(conn):
    *row, meta = conn.execute(
        "SELECT at, task_id, actor, action, meta FROM audit ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    return (*row, json.loads(meta))


def _fail(conn, store, leases, task_id, reason):
    """Apply the retry rule in a transaction, as its callers do."""
    with transaction(conn):
        return leases.retry_or_fail(store.get_task(task_id), reason)


# Heartbeat


def test_a_heartbeat_extends_the_lease_from_now(conn, clock, leases, lease):
    clock.advance(600)
    leases.heartbeat(ATTEMPT)
    assert _times(conn) == (NOW + 600, NOW + 600 + 1500)
    assert _harness(conn) == (None, None)
    assert not conn.in_transaction


def test_a_lease_can_be_extended_until_the_second_before_it_expires(conn, clock, leases, lease):
    clock.advance(TTL - 1)
    leases.heartbeat(ATTEMPT)
    assert _times(conn) == (NOW + TTL - 1, NOW + 2 * TTL - 1)


def test_a_heartbeat_says_whether_the_task_is_cancelled(conn, clock, store, leases, lease):
    _move(store, lease, TaskState.QUEUED, TaskState.PREFLIGHT, TaskState.RUNNING)
    assert leases.heartbeat(ATTEMPT) is False
    _move(store, lease, TaskState.RUNNING, TaskState.CANCELLED)
    for _ in range(2):
        clock.advance(600)
        assert leases.heartbeat(ATTEMPT) is True
        assert _times(conn) == (clock.now(), clock.now() + TTL)


def test_a_heartbeat_ignores_the_cancel_of_another_task(conn, store, leases, lease):
    other = _add_task(conn, store)
    _move(store, other, TaskState.QUEUED, TaskState.CANCELLED)
    assert leases.heartbeat(ATTEMPT) is False


def _delete_lease(conn, clock):
    conn.execute("DELETE FROM leases")


def _start_stop(conn, clock):
    conn.execute("UPDATE leases SET stop_started_at = ?", (NOW,))


@pytest.mark.parametrize(
    "lose",
    [
        pytest.param(_delete_lease, id="no-lease"),
        pytest.param(lambda conn, clock: clock.advance(TTL), id="at-expiry"),
        pytest.param(lambda conn, clock: clock.advance(TTL + 1), id="past-expiry"),
        pytest.param(_start_stop, id="stopping"),
    ],
)
@pytest.mark.parametrize("cancelled", [False, True], ids=["live", "cancelled"])
def test_a_heartbeat_without_a_live_lease_is_lease_lost(
    conn, clock, store, leases, lease, lose, cancelled
):
    if cancelled:
        _move(store, lease, TaskState.QUEUED, TaskState.CANCELLED)
    lose(conn, clock)
    conn.commit()
    before = _contents(conn)
    with pytest.raises(EvalwrightError) as raised:
        leases.heartbeat(ATTEMPT, 500, 77, sandbox_off=True)
    assert raised.value.code is ErrorCode.LEASE_LOST
    assert _contents(conn) == before
    assert not conn.in_transaction


def _attempts(conn):
    return conn.execute("SELECT id, state, terminal_reason, error_code FROM attempts").fetchall()


def test_a_heartbeat_keeps_that_the_sandbox_is_off(conn, clock, store, leases, lease):
    _add_attempt(conn, _add_task(conn, store), attempt_id=ATTEMPT + 1)
    other = (ATTEMPT + 1, "running", None, None)
    leases.heartbeat(ATTEMPT)
    assert _attempts(conn) == [(ATTEMPT, "running", None, None), other]
    clock.advance(600)
    leases.heartbeat(ATTEMPT, sandbox_off=True)
    assert _times(conn) == (NOW + 600, NOW + 600 + TTL)
    leases.heartbeat(ATTEMPT)  # a later one doesn't take it back
    assert _attempts(conn) == [(ATTEMPT, "running", None, "SANDBOX_OFF"), other]


def test_a_report_that_cannot_be_stored_does_not_extend_the_lease(conn, clock, leases, lease):
    conn.execute(
        "CREATE TEMP TRIGGER fail BEFORE UPDATE ON attempts "
        "BEGIN SELECT RAISE(ABORT, 'injected'); END"
    )
    before = _contents(conn)
    clock.advance(600)
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        leases.heartbeat(ATTEMPT, sandbox_off=True)
    assert _contents(conn) == before


def test_only_the_first_process_group_is_stored(conn, clock, leases, lease):
    leases.heartbeat(ATTEMPT)
    leases.heartbeat(ATTEMPT, harness_pgid=500, harness_started_at=77)
    assert _harness(conn) == (500, 77)
    for harness in [(600, 88), (500, 88), ()]:
        clock.advance(600)
        leases.heartbeat(ATTEMPT, *harness)
        assert _harness(conn) == (500, 77)
        assert _times(conn) == (clock.now(), clock.now() + TTL)


@pytest.mark.parametrize("harness", [(500, None), (None, 77)])
def test_a_process_group_without_its_start_time_is_a_bug(conn, leases, lease, harness):
    before = _contents(conn)
    with pytest.raises(ValueError, match="go together"):
        leases.heartbeat(ATTEMPT, *harness)
    assert _contents(conn) == before


def test_a_task_never_has_two_leases(conn, lease):
    with transaction(conn):
        conn.execute("UPDATE attempts SET state = 'worker_lost'")
    replacement = _add_attempt(conn, lease, n=2)
    with pytest.raises(sqlite3.IntegrityError, match=r"leases\.task_id"):
        _add_lease(conn, replacement, lease)
    assert conn.execute("SELECT attempt_id FROM leases").fetchall() == [(ATTEMPT,)]


# Retry rule


def _end_attempt(conn):
    with transaction(conn):
        conn.execute("UPDATE attempts SET state = 'error'")


def test_a_real_task_is_retried_three_times_with_growing_delays(conn, clock, store, leases):
    task_id = _add_task(conn, store)
    for n, delay in [(1, 60), (2, 300), (3, 1500)]:
        _start(conn, store, task_id, n)
        clock.advance(10)
        _end_attempt(conn)
        assert _fail(conn, store, leases, task_id, FailReason.HARNESS_EXIT) is TaskState.QUEUED
        task = store.get_task(task_id)
        assert (task.state, task.not_before) == (TaskState.QUEUED, clock.now() + delay)
        assert task.finished_at is None
        assert (task.fail_code, task.fail_reason) == (None, None)
        meta = {"attempt": n, "reason": "harness_exit"}
        assert _last_audit(conn) == (clock.now(), task_id, "core", "requeued", meta)

    _start(conn, store, task_id, 4)
    assert _fail(conn, store, leases, task_id, FailReason.HARNESS_EXIT) is TaskState.FAILED
    task = store.get_task(task_id)
    assert (task.state, task.finished_at) == (TaskState.FAILED, clock.now())
    assert (task.fail_code, task.fail_reason) == (None, "harness_exit")
    meta = {"attempt": 4, "reason": "harness_exit"}
    assert _last_audit(conn) == (clock.now(), task_id, "core", "failed", meta)


def test_every_reason_is_either_retryable_or_not():
    assert sorted(RETRYABLE + NOT_RETRYABLE) == sorted(FailReason)


@pytest.mark.parametrize("reason", RETRYABLE)
def test_a_retryable_reason_requeues_a_real_task(conn, store, leases, reason):
    task_id = _add_task(conn, store)
    _start(conn, store, task_id)
    assert _fail(conn, store, leases, task_id, reason) is TaskState.QUEUED
    assert store.get_task(task_id).state is TaskState.QUEUED


@pytest.mark.parametrize("fixture", [False, True], ids=["real", "fixture"])
@pytest.mark.parametrize("reason", NOT_RETRYABLE)
def test_any_other_reason_fails_the_task_at_once(conn, store, leases, reason, fixture):
    task_id = _add_task(conn, store, fixture=fixture)
    _start(conn, store, task_id)
    assert _fail(conn, store, leases, task_id, reason) is TaskState.FAILED
    task = store.get_task(task_id)
    assert (task.state, task.not_before) == (TaskState.FAILED, 0)
    assert (task.fail_code, task.fail_reason) == (None, reason)
    meta = {"attempt": 1, "reason": reason}
    assert _last_audit(conn) == (NOW, task_id, "core", "failed", meta)


def test_a_failed_preflight_fails_the_task_before_its_first_attempt(conn, store, leases):
    task_id = _add_task(conn, store)
    _move(store, task_id, TaskState.QUEUED, TaskState.PREFLIGHT)
    assert _fail(conn, store, leases, task_id, FailReason.PREFLIGHT_FAILED) is TaskState.FAILED
    meta = {"attempt": None, "reason": "preflight_failed"}
    assert _last_audit(conn) == (NOW, task_id, "core", "failed", meta)


@pytest.mark.parametrize("reason", FailReason)
def test_a_cancelled_task_stays_cancelled(conn, store, leases, reason):
    task_id = _add_task(conn, store)
    _start(conn, store, task_id)
    running = store.get_task(task_id)
    _move(store, task_id, TaskState.RUNNING, TaskState.CANCELLED)
    before = _contents(conn)
    with transaction(conn):
        # The caller may have read the task before it was cancelled.
        assert leases.retry_or_fail(running, reason) is TaskState.CANCELLED
    assert _contents(conn) == before


@pytest.mark.parametrize("alive", [False, True], ids=["worker-lost", "lease-lost"])
def test_a_lost_worker_whose_retries_are_used_up_says_so(conn, store, leases, spawner, alive):
    task_id = _add_task(conn, store)
    for n in (1, 2, 3, 4):
        assert store.get_task(task_id).fail_reason is None
        attempt_id = _start(conn, store, task_id, n)
        _add_lease(conn, attempt_id, task_id)
        if alive:
            spawner.processes[1001] = 7
        leases.expire(NOW + TTL, spawner)
        spawner.processes.clear()
        leases.expire(NOW + TTL, spawner)
    task = store.get_task(task_id)
    assert task.state is TaskState.FAILED
    assert (task.fail_code, task.fail_reason) == (None, "lease_lost" if alive else "worker_lost")


@pytest.mark.parametrize("alive", [False, True], ids=["worker-lost", "lease-lost"])
def test_a_stuck_lease_says_how_its_attempt_was_lost(conn, store, leases, spawner, alive):
    task_id = _add_task(conn, store)
    _add_lease(conn, _start(conn, store, task_id), task_id)
    with transaction(conn):
        conn.execute("UPDATE leases SET harness_pgid = 5000000, harness_started_at = 77")
    spawner.groups_gone[5_000_000] = False  # what is left of the group never ends
    if alive:
        spawner.processes[1001] = 7
    leases.expire(NOW + TTL, spawner)
    assert store.get_task(task_id).fail_reason is None
    leases.expire(NOW + TTL + 90, spawner)
    task = store.get_task(task_id)
    assert task.state is TaskState.FAILED
    reason = "lease_lost" if alive else "worker_lost"
    assert (task.fail_code, task.fail_reason) == ("LEASE_LOST", reason)


@pytest.mark.parametrize("reason", LOST)
def test_a_fixture_task_is_retried_when_its_attempt_never_finished(conn, store, leases, reason):
    task_id = _add_task(conn, store, fixture=True)
    for n, delay in [(1, 60), (2, 300), (3, 1500)]:
        _start(conn, store, task_id, n)
        _end_attempt(conn)
        assert _fail(conn, store, leases, task_id, reason) is TaskState.QUEUED
        assert store.get_task(task_id).not_before == NOW + delay
    _start(conn, store, task_id, 4)
    assert _fail(conn, store, leases, task_id, reason) is TaskState.FAILED
    assert store.get_task(task_id).fail_reason == reason


@pytest.mark.parametrize("reason", [reason for reason in RETRYABLE if reason not in LOST])
def test_a_fixture_task_is_not_retried_for_any_other_reason(conn, store, leases, reason):
    task_id = _add_task(conn, store, fixture=True)
    _start(conn, store, task_id)
    assert _fail(conn, store, leases, task_id, reason) is TaskState.FAILED
    assert store.get_task(task_id).not_before == 0


@pytest.mark.parametrize("alive", [False, True], ids=["worker-lost", "lease-lost"])
def test_a_lost_attempt_of_a_live_eval_run_is_not_retried(conn, store, leases, spawner, alive):
    task_id = _add_task(conn, store, fixture=True, mode="live")
    _add_lease(conn, _start(conn, store, task_id), task_id)
    if alive:
        spawner.processes[1001] = 7
    leases.expire(NOW + TTL, spawner)
    spawner.processes.clear()
    leases.expire(NOW + TTL, spawner)
    task = store.get_task(task_id)
    assert (task.state, task.not_before) == (TaskState.FAILED, 0)
    assert (task.fail_code, task.fail_reason) == (None, "lease_lost" if alive else "worker_lost")
    assert conn.execute("SELECT count(*) FROM attempts").fetchone() == (1,)
    assert conn.execute("SELECT * FROM leases").fetchall() == []


@pytest.mark.parametrize("reason", RETRYABLE)
def test_no_reason_requeues_a_task_of_a_live_eval_run(conn, store, leases, reason):
    task_id = _add_task(conn, store, fixture=True, mode="live")
    _start(conn, store, task_id)
    assert _fail(conn, store, leases, task_id, reason) is TaskState.FAILED
    assert store.get_task(task_id).fail_reason == reason


@pytest.mark.parametrize("reason", [FailReason.WORKER_LOST, FailReason.TURN_CAP])
def test_a_task_that_is_not_running_is_left_alone(conn, store, leases, reason):
    task_id = _add_task(conn, store)
    _start(conn, store, task_id)
    _fail(conn, store, leases, task_id, FailReason.WORKER_LOST)
    before = _contents(conn)
    with pytest.raises(EvalwrightError) as raised:
        _fail(conn, store, leases, task_id, reason)
    assert raised.value.code is ErrorCode.INVALID_STATE
    assert _contents(conn) == before


def test_the_retry_rule_is_part_of_the_callers_transaction(conn, store, leases):
    task_id = _add_task(conn, store)
    _start(conn, store, task_id)
    task, before = store.get_task(task_id), _contents(conn)
    with pytest.raises(RuntimeError, match="no open transaction"):
        leases.retry_or_fail(task, FailReason.WORKER_LOST)
    with pytest.raises(OSError, match="later step"), transaction(conn):
        leases.retry_or_fail(task, FailReason.WORKER_LOST)
        raise OSError("a later step failed")
    assert _contents(conn) == before


def test_the_config_sets_the_ttl(conn, clock, lease, tmp_path):
    (tmp_path / "config.yaml").write_text("scheduler: { lease_ttl_minutes: 40 }\n")
    Leases(conn, clock, load(tmp_path)).heartbeat(ATTEMPT)
    assert _times(conn) == (NOW, NOW + 2400)


def test_the_config_sets_the_number_of_retries_and_their_delays(conn, clock, store, tmp_path):
    text = "scheduler: { retries: 1, backoff_minutes: [2, 3] }\n"
    (tmp_path / "config.yaml").write_text(text)
    leases = Leases(conn, clock, load(tmp_path))
    task_id = _add_task(conn, store)
    _start(conn, store, task_id)
    _end_attempt(conn)
    assert _fail(conn, store, leases, task_id, FailReason.WORKER_LOST) is TaskState.QUEUED
    assert store.get_task(task_id).not_before == NOW + 120
    _start(conn, store, task_id, 2)
    assert _fail(conn, store, leases, task_id, FailReason.WORKER_LOST) is TaskState.FAILED


# FakeSpawner


@pytest.fixture
def spawn(conn, store, spawner):
    """Spawns the runner of a new task's attempt and returns its PID."""
    task = store.get_task(_add_task(conn, store))
    optional = dict.fromkeys(Attempt.__dataclass_fields__)
    attempt = Attempt(
        **optional | {"id": ATTEMPT, "task_id": task.id, "state": AttemptState.RUNNING}
    )

    def call():
        pid = spawner.spawn(task, attempt, "runner-token", "bridge-token")
        assert spawner.spawns[-1] == (task, attempt, "runner-token", "bridge-token")
        return pid

    return call


def test_a_spawned_runner_has_the_start_time_the_lease_needs(clock, spawner, spawn):
    first = spawn()
    clock.advance(5)
    second = spawn()
    assert first != second
    assert spawner.process_started_at(first) == NOW
    assert spawner.process_started_at(second) == NOW + 5
    assert spawner.process_started_at(second + 1) is None


def test_a_process_is_alive_only_with_its_own_start_time(spawner, spawn):
    pid = spawn()
    assert spawner.process_alive(pid, NOW)
    assert not spawner.process_alive(pid, NOW + 1)
    assert not spawner.process_alive(pid + 1, NOW)

    spawner.processes[pid] = NOW + 50  # reused by another process
    assert not spawner.process_alive(pid, NOW)
    assert spawner.process_alive(pid, NOW + 50)
    del spawner.processes[pid]
    assert not spawner.process_alive(pid, NOW + 50)


def test_signals_are_recorded_and_change_nothing(spawner, spawn):
    pid = spawn()
    spawner.signal(pid, signal.SIGTERM, False)
    spawner.signal(500, signal.SIGKILL, True)
    assert spawner.signals == [(pid, signal.SIGTERM, False), (500, signal.SIGKILL, True)]
    assert spawner.process_alive(pid, NOW)


def test_a_group_is_gone_when_the_test_says_so(spawner):
    spawner.groups_gone |= {500: False, 600: True}
    assert not spawner.group_gone(500)
    assert spawner.group_gone(600)
    spawner.groups_gone[500] = True
    assert spawner.group_gone(500)
