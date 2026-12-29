"""``task.cancel`` on the daemon's socket, and what becomes of a cancelled task.

SPEC.md#task-lifecycle and SPEC.md#leases-retries-and-caps.
"""

import hashlib
import uuid
from pathlib import Path

import pytest
from task_daemon import FIXTURE_URL, NOW, serve

from evalwright.core.types import Check
from evalwright.daemon.leases import FakeSpawner
from evalwright.daemon.preflight import Preflight
from evalwright.daemon.scheduler import Scheduler
from evalwright.store.repo import transaction
from evalwright.worker.folders import seal_evidence

FORBIDDEN_SCOPE = 1001
NOT_FOUND = 1006
INVALID_STATE = 1007
LEASE_LOST = 1008
INVALID_PARAMS = -32602

TTL = 1500  # of a lease, by default
TERMINAL = ["done", "failed", "cancelled", "graded"]


class Served:
    """A daemon that is serving, and a scheduler over its database."""

    def __init__(self, daemon):
        self.conn = daemon.conn
        self.clock = daemon.clock
        self.store = daemon.store
        self.call = daemon.call
        self.audit = daemon.audit
        self.spawner = FakeSpawner(self.clock)
        self.check = lambda: Check(True, "fake", "")
        calls = iter(range(1, 1000))
        self.scheduler = Scheduler(
            self.conn,
            self.clock,
            daemon.config,
            Preflight([lambda task, path: self.check()]),
            self.spawner,
            choose_endpoint=lambda task: "fake",
            endpoint_allows=lambda endpoint, task: True,
            harness="fake",
            harness_version=lambda: "1.2.3",
            rng=lambda size: hashlib.shake_256(str(next(calls)).encode()).digest(size),
        )

    def add(self):
        params = {"class": "mr_review", "template": "mr", "source": FIXTURE_URL}
        return self.call("task.add", **params)["result"]["task_id"]

    def start(self):
        """Add a task and start its attempt, the only one there is."""
        self.add()
        self.scheduler.tick()
        [spawned] = self.spawner.spawns
        return spawned

    def cancel(self, task_id):
        """Cancel the task, which must succeed."""
        response = self.call("task.cancel", task_id=task_id)
        assert response["result"] == {"task_id": task_id, "state": "cancelled"}

    def heartbeat(self, run):
        return self.call("worker.heartbeat", run.runner_token, attempt_id=run.attempt.id)

    def write(self, sql, *values):
        with transaction(self.conn):
            return self.conn.execute(sql, values).lastrowid

    def wait_at_gate(self, status, gate_id=50):
        """Add a task that waits at a gate with this status. Returns the task's ID."""
        task_id = self.add()
        self.write("UPDATE tasks SET state = 'waiting_gate' WHERE id = ?", task_id)
        attempt_id = self.write(
            "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) VALUES (?, ?, 1, 'fake', 'fake', '1', 'ok', 0, 'e')",
            f"uid-{task_id}",
            task_id,
        )
        self.write(
            "INSERT INTO gates (id, task_id, attempt_id, status, opened_at) VALUES (?, ?, ?, ?, 7)",
            *(gate_id, task_id, attempt_id, status),
        )
        return task_id

    def rows(self, table):
        return self.conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()

    def work(self):
        """Every row that a call without effect must leave as it is."""
        tables = ("tasks", "attempts", "leases", "gates", "identities")
        return {table: self.rows(table) for table in tables}

    def events(self, *actions):
        """The audit rows with one of these actions."""
        return [row for row in self.audit() if row[3] in actions]

    def lease_times(self):
        return self.conn.execute("SELECT heartbeat_at, expires_at FROM leases").fetchall()

    def revoked_at(self):
        """``revoked_at`` of the runner and the bridge token of the only attempt."""
        return [at for (at,) in self.conn.execute("SELECT revoked_at FROM identities ORDER BY id")]


@pytest.fixture
def served(short_tmp):
    with serve(short_tmp) as daemon:
        yield Served(daemon)


# A queued task


def test_a_queued_task_is_cancelled(served):
    task_id, other = served.add(), served.add()
    served.clock.advance(60)

    served.cancel(task_id)

    task = served.store.get_task(task_id)
    assert (task.state, task.finished_at) == ("cancelled", NOW + 60)
    assert served.events("cancelled") == [(NOW + 60, task_id, "user", "cancelled", {})]
    assert served.store.get_task(other).state == "queued"


def test_a_cancelled_queued_task_is_never_started(served):
    task_id = served.add()
    served.cancel(task_id)
    before = served.store.get_task(task_id)

    served.clock.advance(3600)
    served.scheduler.tick()

    assert served.store.get_task(task_id) == before
    assert before.state == "cancelled"
    assert served.rows("attempts") == served.rows("leases") == served.spawner.spawns == []


# A task in preflight


@pytest.mark.parametrize("ok", [True, False], ids=["passes", "fails"])
def test_a_task_cancelled_in_preflight_goes_no_further(served, ok):
    task_id = served.add()
    states = []

    def check():
        states.append(served.store.get_task(task_id).state)
        served.cancel(task_id)
        return Check(ok, "fake", "")

    served.check = check
    served.scheduler.tick()
    served.scheduler.tick()

    assert states == ["preflight"]
    task = served.store.get_task(task_id)
    assert (task.state, task.finished_at, task.fail_code) == ("cancelled", NOW, None)
    assert served.events("cancelled", "preflight_failed", "attempt_started") == [
        (NOW, task_id, "user", "cancelled", {})
    ]
    assert served.rows("attempts") == served.rows("leases") == served.spawner.spawns == []


# A task that waits at its gate


@pytest.mark.parametrize("status", ["open", "tampered"])
def test_cancelling_a_waiting_task_closes_its_gate(served, status):
    task_id = served.wait_at_gate(status)
    other = served.wait_at_gate(status, gate_id=60)

    served.cancel(task_id)

    task = served.store.get_task(task_id)
    assert (task.state, task.finished_at) == ("cancelled", NOW)
    gates = served.conn.execute("SELECT id, task_id, status FROM gates ORDER BY id").fetchall()
    assert gates == [(50, task_id, "closed"), (60, other, status)]
    assert served.events("cancelled", "gate_closed") == [
        (NOW, task_id, "user", "cancelled", {}),
        (NOW, task_id, "user", "gate_closed", {"gate_id": 50}),
    ]


def test_a_gate_that_cannot_be_closed_leaves_the_task_waiting(served, capsys):
    task_id = served.wait_at_gate("open")
    work, audit = served.work(), served.audit()
    served.conn.execute(
        "CREATE TRIGGER fail BEFORE UPDATE ON gates BEGIN SELECT RAISE(ABORT, 'injected'); END"
    )
    with pytest.raises(AssertionError, match="without an answer"):
        served.call("task.cancel", task_id=task_id)
    assert "task.cancel failed: IntegrityError" in capsys.readouterr().err
    assert (served.work(), served.audit()) == (work, audit)


# A running task


def test_a_cancelled_running_task_keeps_its_lease_and_tokens(served):
    run = served.start()
    lease = served.rows("leases")
    served.clock.advance(60)

    served.cancel(run.task.id)

    task = served.store.get_task(run.task.id)
    assert (task.state, task.finished_at) == ("cancelled", NOW + 60)
    assert len(lease) == 1
    assert served.rows("leases") == lease
    assert served.revoked_at() == [None, None]
    assert served.spawner.signals == []
    response = served.call(
        "worker.report_status", run.bridge_token, attempt_id=run.attempt.id, text="reading"
    )
    assert response["result"] == {"ok": True}


def test_each_heartbeat_after_the_cancel_reports_it_and_extends_the_lease(served):
    run = served.start()
    served.clock.advance(60)
    assert served.heartbeat(run)["result"] == {"ok": True}
    served.cancel(run.task.id)
    for _ in range(2):
        served.clock.advance(600)
        assert served.heartbeat(run)["result"] == {"ok": True, "cancelled": True}
        now = served.clock.now()
        assert served.lease_times() == [(now, now + TTL)]


@pytest.mark.parametrize("lost", ["expired", "stopping"])
def test_a_lost_lease_comes_before_the_cancel(served, lost):
    run = served.start()
    served.cancel(run.task.id)
    if lost == "expired":
        served.clock.advance(TTL)
    else:
        served.write("UPDATE leases SET stop_started_at = ?", NOW)
    work, audit = served.work(), served.audit()

    assert served.heartbeat(run)["error"]["code"] == LEASE_LOST

    assert (served.work(), served.audit()) == (work, audit)


def test_a_cancelled_finish_ends_the_attempt_and_leaves_the_task_cancelled(served):
    run = served.start()
    served.cancel(run.task.id)
    cancelled = served.store.get_task(run.task.id)
    folder = Path(run.attempt.evidence_dir)
    folder.mkdir(parents=True)
    (folder / "run.json").write_bytes(b"{}\n")
    evidence = [
        {"path": entry.path, "sha256": entry.sha256, "bytes": entry.bytes}
        for entry in seal_evidence(folder)
    ]
    served.clock.advance(60)

    response = served.call(
        "worker.finish",
        run.runner_token,
        attempt_id=run.attempt.id,
        idempotency_key=str(uuid.UUID(int=1)),
        outcome="cancelled",
        error_code=None,
        usage={"harness_version": "1.2.3"},
        evidence=evidence,
        trajectory={"schema": 1, "source": "claude_stream", "complete": 0},
        scores=[],
        grades=[],
        gate=None,
    )

    assert response["result"] == {"state": "cancelled", "terminal_reason": "cancelled"}
    assert served.store.get_task(run.task.id) == cancelled  # not_before and finished_at too
    assert cancelled.state == "cancelled"
    attempts = served.conn.execute("SELECT terminal_reason, state FROM attempts").fetchall()
    assert attempts == [("cancelled", "cancelled")]
    files = served.conn.execute("SELECT attempt_id, path FROM evidence_files").fetchall()
    assert files == [(run.attempt.id, "run.json")]
    assert served.rows("leases") == served.rows("gates") == []
    assert served.revoked_at() == [NOW + 60, NOW + 60]


def test_a_cancelled_task_is_not_requeued_when_its_lease_expires(served):
    run = served.start()
    served.cancel(run.task.id)
    cancelled = served.store.get_task(run.task.id)
    served.spawner.processes.clear()
    served.clock.advance(TTL)

    served.scheduler.tick()

    assert served.rows("leases") == []
    assert served.revoked_at() == [NOW + TTL, NOW + TTL]
    served.clock.advance(3600)  # past every retry delay
    served.scheduler.tick()
    assert served.store.get_task(run.task.id) == cancelled
    assert cancelled.state == "cancelled"
    assert len(served.rows("attempts")) == 1
    assert served.events("requeued", "failed") == []


# Refusals


@pytest.mark.parametrize("state", TERMINAL)
def test_a_task_in_a_terminal_state_is_not_cancelled(served, state):
    task_id = served.wait_at_gate("decided")
    served.write("UPDATE tasks SET state = ?, finished_at = 500 WHERE id = ?", state, task_id)
    work, audit = served.work(), served.audit()

    response = served.call("task.cancel", task_id=task_id)

    assert response["error"]["code"] == INVALID_STATE
    assert (served.work(), served.audit()) == (work, audit)


@pytest.mark.parametrize("task_id", [99, 0, -1, 2**63, 2**70])
def test_an_unknown_task_is_not_found(served, task_id):
    served.add()
    work, audit = served.work(), served.audit()
    assert served.call("task.cancel", task_id=task_id)["error"]["code"] == NOT_FOUND
    assert (served.work(), served.audit()) == (work, audit)


@pytest.mark.parametrize(
    "params",
    [{}, {"task_id": None}, {"task_id": "1"}, {"task_id": True}, {"task_id": 1, "id": 1}],
    ids=repr,
)
def test_invalid_params_are_refused(served, params):
    assert served.add() == 1
    work, audit = served.work(), served.audit()
    assert served.call("task.cancel", **params)["error"]["code"] == INVALID_PARAMS
    assert (served.work(), served.audit()) == (work, audit)


@pytest.mark.parametrize("which", ["runner_token", "bridge_token"])
@pytest.mark.parametrize("target", ["running", "waiting_gate"])
def test_a_worker_token_is_refused_and_audited(served, which, target):
    run = served.start()
    waiting = served.wait_at_gate("open")
    task_id = run.task.id if target == "running" else waiting
    work, audit = served.work(), served.audit()

    # Naming its own attempt doesn't help.
    response = served.call(
        "task.cancel", getattr(run, which), task_id=task_id, attempt_id=run.attempt.id
    )

    assert response["error"]["code"] == FORBIDDEN_SCOPE
    assert served.work() == work
    meta = {"reason": "forbidden_scope", "method": "task.cancel", "attempt_id": run.attempt.id}
    assert served.audit() == [*audit, (NOW, None, f"worker:{run.attempt.id}", "refused", meta)]
