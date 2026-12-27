"""The scheduler tick (SPEC.md#task-lifecycle), with a fake spawner and fake checks."""

import hashlib
import itertools
import json
import signal
import sqlite3
from contextlib import closing

import pytest

from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.ids import new_ulid
from evalwright.core.types import Attempt, AttemptState, Check, Lease, TaskLabel, TaskState
from evalwright.daemon.leases import FakeSpawner
from evalwright.daemon.preflight import Preflight
from evalwright.daemon.scheduler import Scheduler
from evalwright.store import db
from evalwright.store.repo import SqliteStore, transaction

NOW = 1_800_000_000
STARTED_AT = 77  # what the platform says about every runner; not a time of the clock
MARKER = "marker-7f3a"


class Spawner(FakeSpawner):
    """A ``FakeSpawner`` whose processes don't start at ``clock.now()``."""

    def spawn(self, *args):
        pid = super().spawn(*args)
        self.processes[pid] = STARTED_AT
        return pid


def _rng():
    """A fake rng whose calls each return another byte, repeated. Two of them agree."""
    values = itertools.count(1)
    return lambda size: bytes([next(values)]) * size


class Daemon:
    """A home folder with its database, and a scheduler over it."""

    def __init__(self, home, conn):
        self.home = home
        self.conn = conn
        self.clock = FakeClock(NOW)
        self.store = SqliteStore(conn, self.clock)
        self.spawner = Spawner(self.clock)
        self.checked = []  # the (task, path) of each check
        self.check = lambda task, path: Check(True, "fake", "")
        self.configure("")

    def configure(self, text):
        """Make a new scheduler with this ``config.yaml``."""
        (self.home / "config.yaml").write_text(text)
        self.scheduler = Scheduler(
            self.conn,
            self.clock,
            load(self.home),
            Preflight([self._run_check]),
            self.spawner,
            endpoint="fake-endpoint",
            harness="fake-harness",
            harness_version="1.2.3",
            rng=_rng(),
        )

    def _run_check(self, task, path):
        assert not self.conn.in_transaction  # a check may be slow
        self.checked.append((task, path))
        return self.check(task, path)

    def tick(self):
        self.scheduler.tick()
        assert not self.conn.in_transaction

    def add_task(self, *, not_before=0, source_key=None):
        task_id = self.store.insert_task(
            owner="user",
            class_="research",
            template="research",
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=TaskLabel.PRIVATE,
            source_key=source_key,
        )
        self.write("UPDATE tasks SET not_before = ? WHERE id = ?", not_before, task_id)
        return task_id

    def write(self, sql, *values):
        with transaction(self.conn):
            self.conn.execute(sql, values)

    def cancel(self, task_id):
        self.store.transition(
            task_id,
            TaskState.PREFLIGHT,
            TaskState.CANCELLED,
            actor="user",
            action="cancelled",
            meta={},
        )

    def rows(self, table):
        return self.conn.execute(f"SELECT * FROM {table}").fetchall()

    def states(self, *task_ids):
        return [self.store.get_task(task_id).state for task_id in task_ids]

    def attempts(self):
        return [Attempt(*row) for row in self.rows("attempts")]

    def audit(self, task_id):
        """The (action, meta) of the task's events, oldest first."""
        rows = self.conn.execute(
            "SELECT action, meta FROM audit WHERE task_id = ? ORDER BY seq", (task_id,)
        )
        return [(action, json.loads(meta)) for action, meta in rows]

    def assert_nothing_started(self):
        for table in ("attempts", "leases", "identities"):
            assert self.rows(table) == []


@pytest.fixture
def daemon(tmp_path):
    with closing(db.connect(tmp_path / "evalwright.db")) as conn:
        db.migrate(conn)
        yield Daemon(tmp_path, conn)


def _raiser(error):
    def check(task, path):
        raise error

    return check


# Selection


def test_the_lowest_runnable_task_is_dispatched(daemon):
    delayed = daemon.add_task(not_before=NOW + 60)
    second, third = daemon.add_task(), daemon.add_task()

    daemon.tick()
    assert daemon.states(delayed, second, third) == ["queued", "running", "queued"]

    daemon.write("DELETE FROM leases")
    daemon.clock.advance(60)  # exactly not_before
    daemon.tick()
    assert daemon.states(delayed, second, third) == ["running", "running", "queued"]
    assert [spawned.task.id for spawned in daemon.spawner.spawns] == [second, delayed]


def test_a_task_is_not_dispatched_the_second_before_its_not_before(daemon):
    task_id = daemon.add_task(not_before=NOW + 1)
    daemon.tick()
    assert daemon.states(task_id) == ["queued"]
    assert daemon.audit(task_id) == []


def test_a_task_whose_not_before_is_now_is_dispatched(daemon):
    task_id = daemon.add_task(not_before=NOW)
    daemon.tick()
    assert daemon.states(task_id) == ["running"]


def test_nothing_is_picked_while_the_only_slot_is_taken(daemon):
    first, second = daemon.add_task(), daemon.add_task()
    for _ in range(3):
        daemon.tick()
    assert daemon.states(first, second) == ["running", "queued"]
    assert daemon.audit(second) == []
    assert len(daemon.spawner.spawns) == 1


def test_two_workers_run_two_tasks(daemon):
    daemon.configure("scheduler: { workers: 2 }")
    tasks = [daemon.add_task(source_key=f"key-{n}") for n in range(3)]
    daemon.tick()
    assert daemon.states(*tasks) == ["running", "queued", "queued"]
    daemon.tick()
    daemon.tick()
    assert daemon.states(*tasks) == ["running", "running", "queued"]
    assert len(daemon.spawner.spawns) == 2


def test_an_empty_queue_is_left_alone(daemon):
    daemon.tick()
    assert daemon.rows("audit") == []


# Preflight


def test_a_check_gets_the_picked_task_and_its_folder(daemon):
    task_id = daemon.add_task()
    daemon.tick()
    [(task, path)] = daemon.checked
    assert (task.id, task.state) == (task_id, TaskState.PREFLIGHT)
    assert path == daemon.home / "tasks" / str(task_id)


@pytest.mark.parametrize(
    ("check", "code", "name"),
    [
        pytest.param(
            lambda task, path: Check(False, "disk_space", MARKER),
            "PREFLIGHT_FAILED",
            "disk_space",
            id="fails",
        ),
        pytest.param(
            _raiser(EvalwrightError(ErrorCode.SELFTEST_REQUIRED, MARKER, {"check": "selftest"})),
            "SELFTEST_REQUIRED",
            "selftest",
            id="own-code",
        ),
        pytest.param(
            _raiser(EvalwrightError(ErrorCode.SELFTEST_REQUIRED, MARKER)),
            "SELFTEST_REQUIRED",
            None,
            id="own-code-without-a-name",
        ),
        pytest.param(
            _raiser(RuntimeError(MARKER)), "PREFLIGHT_FAILED", "RuntimeError", id="has-a-bug"
        ),
    ],
)
def test_a_failed_preflight_fails_the_task_for_good(daemon, capfd, caplog, check, code, name):
    first, second = daemon.add_task(), daemon.add_task()
    daemon.check = check

    daemon.tick()

    task = daemon.store.get_task(first)
    assert (task.state, task.fail_code, task.fail_reason) == (TaskState.FAILED, code, name)
    assert task.finished_at == NOW
    assert daemon.audit(first) == [
        ("preflight_started", {}),
        ("preflight_failed", {"check": name, "code": code}),
    ]
    daemon.assert_nothing_started()
    assert daemon.spawner.spawns == []
    # Neither a message nor a hint is kept: they may hold a path.
    assert MARKER not in "\n".join(daemon.conn.iterdump())
    assert MARKER not in "".join(capfd.readouterr()) + caplog.text

    daemon.check = lambda task, path: Check(True, "fake", "")
    daemon.clock.advance(3600)
    daemon.tick()
    daemon.tick()
    assert daemon.states(first, second) == ["failed", "running"]
    assert [spawned.task.id for spawned in daemon.spawner.spawns] == [second]


@pytest.mark.parametrize("ok", [True, False], ids=["passes", "fails"])
def test_a_task_cancelled_during_its_checks_stays_cancelled(daemon, ok):
    task_id = daemon.add_task()

    def check(task, path):
        daemon.cancel(task.id)
        return Check(ok, "fake", "")

    daemon.check = check
    daemon.tick()

    assert daemon.states(task_id) == ["cancelled"]
    assert daemon.store.get_task(task_id).fail_code is None
    assert [action for action, _ in daemon.audit(task_id)] == ["preflight_started", "cancelled"]
    daemon.assert_nothing_started()
    assert daemon.spawner.spawns == []


# Dispatch


def test_a_dispatch_creates_the_attempt(daemon):
    task_id = daemon.add_task()
    daemon.tick()

    [attempt] = daemon.attempts()
    assert (attempt.task_id, attempt.n, attempt.state) == (task_id, 1, "running")
    assert (attempt.endpoint, attempt.harness, attempt.harness_version) == (
        "fake-endpoint",
        "fake-harness",
        "1.2.3",
    )
    assert attempt.started_at == NOW
    assert len(attempt.uid) == 26
    assert attempt.uid == new_ulid(NOW * 1000, _rng())
    assert attempt.evidence_dir == str(daemon.home / "evidence" / attempt.uid)
    assert not (daemon.home / "evidence").exists()
    assert daemon.audit(task_id) == [("preflight_started", {}), ("attempt_started", {"attempt": 1})]

    [spawned] = daemon.spawner.spawns
    assert spawned.attempt == attempt
    assert type(spawned.attempt.state) is AttemptState
    assert spawned.task == daemon.store.get_task(task_id)


def test_a_retry_is_a_new_attempt(daemon):
    task_id = daemon.add_task()
    daemon.write(
        "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
        "started_at, evidence_dir) VALUES ('uid-1', ?, 1, 'fake', 'fake', '1', 'error', 0, 'e')",
        task_id,
    )
    daemon.tick()
    old, new = daemon.attempts()
    assert (old.n, old.uid, old.state) == (1, "uid-1", "error")
    assert (new.n, new.state) == (2, "running")
    assert new.uid != old.uid


@pytest.mark.parametrize(
    ("config", "ttl"), [("", 1500), ("scheduler: { lease_ttl_minutes: 30 }", 1800)]
)
def test_the_lease_names_the_runner(daemon, config, ttl):
    daemon.configure(config)
    task_id = daemon.add_task(source_key="key-1")
    daemon.tick()

    [attempt] = daemon.attempts()
    [(pid, started_at)] = daemon.spawner.processes.items()
    assert started_at == STARTED_AT != NOW
    assert [Lease(*row) for row in daemon.rows("leases")] == [
        Lease(
            attempt_id=attempt.id,
            task_id=task_id,
            source_key="key-1",
            holder_pid=pid,
            holder_started_at=STARTED_AT,
            harness_pgid=None,
            harness_started_at=None,
            harness_gone_at=None,
            stop_started_at=None,
            expires_at=NOW + ttl,
            heartbeat_at=NOW,
        )
    ]


def test_only_the_hashes_of_the_two_tokens_are_stored(daemon):
    task_id = daemon.add_task()
    daemon.tick()

    [attempt] = daemon.attempts()
    [spawned] = daemon.spawner.spawns
    tokens = (spawned.runner_token, spawned.bridge_token)
    assert tokens[0] != tokens[1]
    rows = daemon.conn.execute(
        "SELECT kind, task_id, attempt_id, token_hash, revoked_at FROM identities ORDER BY kind"
    ).fetchall()
    assert rows == [
        (kind, task_id, attempt.id, hashlib.sha256(token.encode()).hexdigest(), None)
        for kind, token in zip(("worker", "worker_bridge"), tokens, strict=True)
    ]
    dump = "\n".join(daemon.conn.iterdump())
    assert rows[0][3] in dump  # so the rows are in what is searched
    assert all(token not in dump for token in tokens)


# A dispatch that fails


def _assert_lost(daemon, task_id, error):
    """The first attempt ended now as ``worker_lost``, and its task waits for the second one."""
    now = daemon.clock.now()
    [attempt] = daemon.attempts()
    assert (attempt.n, attempt.state) == (1, "worker_lost")
    assert (attempt.terminal_reason, attempt.ended_at) == ("worker_lost", now)
    assert daemon.conn.execute("SELECT revoked_at FROM identities").fetchall() == [(now,), (now,)]
    assert daemon.rows("leases") == []
    task = daemon.store.get_task(task_id)
    assert (task.state, task.not_before) == (TaskState.QUEUED, now + 60)
    assert daemon.audit(task_id) == [
        ("preflight_started", {}),
        ("attempt_started", {"attempt": 1}),
        ("attempt_ended", {"attempt": 1, "terminal_reason": "worker_lost", "error": error}),
        ("requeued", {"attempt": 1, "reason": "worker_lost"}),
    ]


def _refuse(daemon, monkeypatch, refused):
    """Make the spawner raise for every task that ``refused(task)`` is true of."""
    spawn = daemon.spawner.spawn

    def spawn_or_raise(task, *args):
        if refused(task):
            raise OSError(MARKER)
        return spawn(task, *args)

    monkeypatch.setattr(daemon.spawner, "spawn", spawn_or_raise)


def test_a_failed_spawn_ends_the_attempt_as_a_lost_worker(daemon, monkeypatch, capfd, caplog):
    task_id = daemon.add_task()
    seen = []

    def spawn(*args):
        seen.append([len(daemon.rows(table)) for table in ("attempts", "identities")])
        daemon.clock.advance(5)  # so the end and the delay count from the failure
        raise OSError(MARKER)

    monkeypatch.setattr(daemon.spawner, "spawn", spawn)
    daemon.tick()

    assert seen == [[1, 2]]  # so the failure came after the tokens were issued
    _assert_lost(daemon, task_id, "OSError")
    assert daemon.spawner.signals == []
    assert MARKER not in "\n".join(daemon.conn.iterdump())
    assert MARKER not in "".join(capfd.readouterr()) + caplog.text


@pytest.mark.parametrize(
    ("raised", "error"),
    [
        pytest.param(None, "RuntimeError", id="is-none"),
        pytest.param(OSError(MARKER), "OSError", id="raises"),
    ],
)
def test_a_runner_without_a_start_time_gets_no_lease_and_is_stopped(
    daemon, monkeypatch, capfd, caplog, raised, error
):
    task_id = daemon.add_task()

    def process_started_at(pid):
        if raised is not None:
            raise raised

    monkeypatch.setattr(daemon.spawner, "process_started_at", process_started_at)
    daemon.tick()

    _assert_lost(daemon, task_id, error)
    [pid] = daemon.spawner.processes
    assert daemon.spawner.signals == [(pid, signal.SIGTERM, False)]
    assert MARKER not in "\n".join(daemon.conn.iterdump())
    assert MARKER not in "".join(capfd.readouterr()) + caplog.text


def test_a_failed_spawn_does_not_block_the_next_task(daemon, monkeypatch):
    first, second = daemon.add_task(), daemon.add_task()
    _refuse(daemon, monkeypatch, lambda task: task.id == first)
    daemon.tick()
    assert daemon.states(first, second) == ["queued", "queued"]
    daemon.tick()
    assert daemon.states(first, second) == ["queued", "running"]


def test_a_task_whose_runner_never_starts_fails_after_attempt_4(daemon, monkeypatch):
    task_id = daemon.add_task()
    _refuse(daemon, monkeypatch, lambda task: True)
    for n, delay in enumerate((60, 300, 1500), start=1):
        daemon.tick()
        assert len(daemon.attempts()) == n
        task = daemon.store.get_task(task_id)
        assert (task.state, task.not_before) == (TaskState.QUEUED, daemon.clock.now() + delay)
        daemon.clock.advance(delay)
    daemon.tick()

    assert daemon.states(task_id) == ["failed"]
    assert [attempt.n for attempt in daemon.attempts()] == [1, 2, 3, 4]
    assert daemon.audit(task_id)[-1] == ("failed", {"attempt": 4, "reason": "worker_lost"})
    revoked = daemon.conn.execute("SELECT revoked_at IS NOT NULL FROM identities").fetchall()
    assert revoked == [(1,)] * 8
    assert daemon.rows("leases") == []


def _assert_undone(daemon, task_id):
    """No attempt is left, the task waits for the next start, and the runner got one SIGTERM."""
    assert not daemon.conn.in_transaction
    daemon.assert_nothing_started()
    assert daemon.states(task_id) == ["preflight"]
    assert daemon.audit(task_id) == [("preflight_started", {})]
    [pid] = daemon.spawner.processes  # so the failure came after the spawn
    assert daemon.spawner.signals == [(pid, signal.SIGTERM, False)]


def test_a_lease_that_cannot_be_added_undoes_the_dispatch(daemon):
    task_id = daemon.add_task()
    daemon.write(
        "CREATE TRIGGER broken BEFORE INSERT ON leases BEGIN SELECT RAISE(ABORT, 'broken'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="broken"):
        daemon.scheduler.tick()
    _assert_undone(daemon, task_id)


def test_a_failed_commit_undoes_the_dispatch(daemon):
    task_id = daemon.add_task()
    # The key is deferred, so the lease goes in and only the COMMIT fails.
    daemon.write("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    daemon.write("CREATE TABLE child (id INTEGER REFERENCES parent DEFERRABLE INITIALLY DEFERRED)")
    daemon.write(
        "CREATE TRIGGER broken AFTER INSERT ON leases BEGIN INSERT INTO child VALUES (1); END"
    )
    statements = []
    daemon.conn.set_trace_callback(statements.append)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        daemon.scheduler.tick()
    daemon.conn.set_trace_callback(None)

    assert statements[-2:] == ["COMMIT", "ROLLBACK"]
    _assert_undone(daemon, task_id)


def test_a_database_error_while_a_lost_attempt_is_ended_undoes_it(daemon, monkeypatch):
    task_id = daemon.add_task()
    monkeypatch.setattr(daemon.spawner, "process_started_at", lambda pid: None)
    daemon.write(
        "CREATE TRIGGER broken BEFORE UPDATE ON attempts BEGIN SELECT RAISE(ABORT, 'broken'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="broken") as raised:
        daemon.scheduler.tick()

    assert raised.value.__context__ is None  # it doesn't carry the spawner's error into a log
    _assert_undone(daemon, task_id)
