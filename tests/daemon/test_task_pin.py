"""``task.pin`` on the daemon's socket (SPEC.md#retention)."""

import pytest
from task_daemon import FIXTURE_URL, NOW, serve

from evalwright.core.types import TaskState
from evalwright.daemon.identities import issue_tokens
from evalwright.store import db
from evalwright.store.repo import transaction

FORBIDDEN_SCOPE = 1001
NOT_FOUND = 1006
INVALID_STATE = 1007
INVALID_PARAMS = -32602

MARKER = "marker-7d20"

pin_or_unpin = pytest.mark.parametrize("pinned", [True, False], ids=["pin", "unpin"])


class Served:
    """A daemon that is serving, with its database."""

    def __init__(self, daemon):
        self.conn = daemon.conn
        self.clock = daemon.clock
        self.store = daemon.store
        self.call = daemon.call
        self.audit = daemon.audit

    def add(self, **columns):
        """Add a task and set these columns of its row. Returns the task's ID."""
        params = {"class": "mr_review", "template": "mr", "source": FIXTURE_URL}
        task_id = self.call("task.add", **params)["result"]["task_id"]
        for column, value in columns.items():
            self.write(f"UPDATE tasks SET {column} = ? WHERE id = ?", value, task_id)
        return task_id

    def start_attempt(self, task_id):
        """Give the task a live attempt with a lease. Returns the attempt's ID."""
        attempt_id = self.write(
            "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) VALUES (?, ?, 1, 'fake', 'fake', '1', 'running', 7, 'e')",
            *(f"uid-{task_id}", task_id),
        )
        self.write(
            "INSERT INTO leases (attempt_id, task_id, holder_pid, holder_started_at, expires_at, "
            "heartbeat_at) VALUES (?, ?, 4000, 7, 2500, 1000)",
            *(attempt_id, task_id),
        )
        return attempt_id

    def pin(self, task_id, pinned):
        """Pin or unpin the task, which must succeed."""
        response = self.call("task.pin", task_id=task_id, pinned=pinned)
        assert response["result"] == {"task_id": task_id, "pinned": pinned}
        assert type(response["result"]["pinned"]) is bool

    def write(self, sql, *values):
        with transaction(self.conn):
            return self.conn.execute(sql, values).lastrowid

    def pinned(self, task_id):
        [value] = self.conn.execute("SELECT pinned FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return value

    def work(self):
        """Every row that a call without effect must leave as it is."""
        tables = ("tasks", "attempts", "leases", "gates", "identities")
        return {
            table: self.conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for table in tables
        }


@pytest.fixture
def served(short_tmp):
    with serve(short_tmp) as daemon:
        yield Served(daemon)


def test_a_task_is_pinned_unpinned_and_pinned_again(served):
    task_id, other = served.add(), served.add()
    audit = served.audit()

    for pinned in (True, False, True):
        served.clock.advance(60)
        served.pin(task_id, pinned)
        assert served.pinned(task_id) == int(pinned)
        assert served.pinned(other) == 0

    assert served.audit() == [
        *audit,
        (NOW + 60, task_id, "user", "pinned", {}),
        (NOW + 120, task_id, "user", "unpinned", {}),
        (NOW + 180, task_id, "user", "pinned", {}),
    ]


@pin_or_unpin
def test_the_same_call_twice_writes_one_row(served, pinned):
    task_id = served.add(pinned=int(not pinned))
    served.pin(task_id, pinned)
    work, audit = served.work(), served.audit()
    assert audit[-1][3] == ("pinned" if pinned else "unpinned")

    served.clock.advance(60)
    served.pin(task_id, pinned)

    assert (served.work(), served.audit()) == (work, audit)


@pytest.mark.parametrize("state", list(TaskState))
def test_a_task_is_pinned_in_every_state_and_only_that_changes(served, state):
    task_id = served.add(state=state, finished_at=500)
    served.start_attempt(task_id)
    before, work = served.store.get_task(task_id), served.work()
    assert (before.state, before.finished_at, len(work["leases"])) == (state, 500, 1)

    served.pin(task_id, True)
    assert served.pinned(task_id) == 1
    pinned = served.store.get_task(task_id)
    assert (pinned.state, pinned.finished_at) == (state, 500)
    assert served.work() | {"tasks": work["tasks"]} == work

    served.pin(task_id, False)
    assert served.work() == work


# Purged tasks


@pytest.mark.parametrize("was_pinned", [0, 1])
def test_a_purged_task_is_not_pinned(served, was_pinned):
    task_id = served.add(state="failed", finished_at=500, purged_at=600, pinned=was_pinned)
    work, audit = served.work(), served.audit()

    error = served.call("task.pin", task_id=task_id, pinned=True)["error"]

    assert (error["code"], error["message"]) == (INVALID_STATE, "its files were deleted")
    assert (served.work(), served.audit()) == (work, audit)


def test_a_purged_task_is_unpinned(served):
    task_id = served.add(state="failed", finished_at=500, purged_at=600, pinned=1)
    audit = served.audit()
    served.pin(task_id, False)
    assert served.pinned(task_id) == 0
    assert served.store.get_task(task_id).purged_at == 600
    assert served.audit() == [*audit, (NOW, task_id, "user", "unpinned", {})]


# Refusals


@pin_or_unpin
@pytest.mark.parametrize("task_id", [99, 0, -1, 2**63, 10**29])
def test_an_unknown_task_is_not_found(served, task_id, pinned):
    served.add()
    work, audit = served.work(), served.audit()
    response = served.call("task.pin", task_id=task_id, pinned=pinned)
    assert response["error"]["code"] == NOT_FOUND
    assert (served.work(), served.audit()) == (work, audit)


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"task_id": 1},
        {"pinned": True},
        {"task_id": None, "pinned": True},
        {"task_id": MARKER, "pinned": True},
        {"task_id": "1", "pinned": True},
        {"task_id": 1.0, "pinned": True},
        {"task_id": True, "pinned": True},
        {"task_id": 1, "pinned": None},
        {"task_id": 1, "pinned": 1},
        {"task_id": 1, "pinned": 0},
        {"task_id": 1, "pinned": "true"},
        {"task_id": 1, "pinned": MARKER},
        {"task_id": 1, "pinned": [MARKER]},
        {"task_id": 1, "pinned": True, MARKER: 1},
        {"task_id": 1, "pinned": True, "id": MARKER},
    ],
    ids=repr,
)
def test_invalid_params_are_refused_and_not_repeated(served, params):
    assert served.add() == 1
    work, audit = served.work(), served.audit()
    error = served.call("task.pin", **params)["error"]
    assert error["code"] == INVALID_PARAMS
    assert MARKER not in str(error)
    assert (served.work(), served.audit()) == (work, audit)


@pytest.mark.parametrize("which", [0, 1], ids=["runner", "bridge"])
def test_a_worker_token_is_refused_and_audited(served, which):
    task_id = served.add(state="running")
    attempt_id = served.start_attempt(task_id)
    token = issue_tokens(served.store, task_id, attempt_id, served.clock)[which]
    work, audit = served.work(), served.audit()

    # Naming its own attempt doesn't help.
    response = served.call("task.pin", token, task_id=task_id, pinned=True, attempt_id=attempt_id)

    assert response["error"]["code"] == FORBIDDEN_SCOPE
    assert served.work() == work
    meta = {"reason": "forbidden_scope", "method": "task.pin", "attempt_id": attempt_id}
    assert served.audit() == [*audit, (NOW, None, f"worker:{attempt_id}", "refused", meta)]


# Failed writes


def test_a_locked_database_fails_the_call_and_changes_nothing(served, monkeypatch, capsys):
    task_id = served.add()
    work, audit = served.work(), served.audit()
    # SQLite's own wait is real time, so the daemon's connection has none.
    monkeypatch.setattr(db, "_PRAGMAS", ("PRAGMA busy_timeout = 0", *db._PRAGMAS[1:]))
    served.conn.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(AssertionError, match="without an answer"):
            served.call("task.pin", task_id=task_id, pinned=True)
    finally:
        served.conn.execute("ROLLBACK")
    assert "task.pin failed: OperationalError" in capsys.readouterr().err
    assert (served.work(), served.audit()) == (work, audit)

    served.pin(task_id, True)  # once the lock is released


def test_without_its_audit_row_a_task_is_not_pinned(served, capsys):
    task_id = served.add()
    work, audit = served.work(), served.audit()
    served.conn.execute(
        "CREATE TRIGGER fail BEFORE INSERT ON audit BEGIN SELECT RAISE(ABORT, 'injected'); END"
    )
    with pytest.raises(AssertionError, match="without an answer"):
        served.call("task.pin", task_id=task_id, pinned=True)
    assert "task.pin failed: IntegrityError" in capsys.readouterr().err
    assert (served.work(), served.audit()) == (work, audit)
