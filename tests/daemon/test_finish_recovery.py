"""Attempts that end around a daemon restart, a lost worker, a cancel or a timeout.

SPEC.md#finalize. The daemon is the real ``evalwright daemon`` command, in a thread of the test's
process. The attempts are started and expired by the real scheduler, with a fake spawner.
"""

import hashlib
import json
import socket
import threading
import uuid
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path
from queue import SimpleQueue
from unittest import mock

import pytest
from task_daemon import NOW, WAIT_SECONDS, TaskDaemon

from evalwright.cli import main as main_module
from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.types import TERMINAL_TO_ATTEMPT_STATE, TaskLabel
from evalwright.daemon import finalize as finalize_module
from evalwright.daemon import rpc
from evalwright.daemon.leases import FakeSpawner
from evalwright.daemon.preflight import Preflight
from evalwright.daemon.scheduler import Scheduler
from evalwright.daemon.server import Daemon
from evalwright.store import db
from evalwright.store.repo import transaction
from evalwright.worker.folders import seal_evidence

BAD_TOKEN = 1002
TTL = 1500  # of a lease
BACKOFF = 60  # after a task's first attempt
CONFIG = "scheduler: { workers: 4, lease_ttl_minutes: 25, backoff_minutes: [1, 5, 25] }"
READY = "evalwright daemon ready\n"
GROUP, GROUP_STARTED = 5_000_000, 77  # a harness group; its ID is above every real PID
DAY = 24 * 60 * 60

FILES = {
    "review.md": b"# Review\n",
    "review.json": b'{"comments": []}\n',
    "run.json": b"{}\n",
}
# What a finish writes, apart from the changes to the attempt, its task, lease and tokens.
RECORDS = ("gates", "scores", "grader_results", "evidence_files", "attempt_results")


@contextmanager
def daemon_command(home, clock):
    """Run ``evalwright daemon`` on ``home`` until the block ends, and yield its ``Daemon``."""
    started, codes = SimpleQueue(), []

    class Watched(Daemon):
        def serve_forever(self, *, on_ready, signals):
            def ready():
                on_ready()
                started.put(self)

            super().serve_forever(on_ready=ready, signals=signals)

    def run():
        codes.append(main_module.main(["daemon", "--foreground", "--home", str(home)]))
        started.put(None)  # nobody reads it unless the daemon failed to start

    with (
        mock.patch.object(main_module, "Daemon", Watched),
        mock.patch.object(main_module, "SystemClock", lambda: clock),
        # The scheduler of ``Queue`` takes its place, and ticks only when a test says so.
        mock.patch.object(main_module, "SchedulerLoop"),
        # Only the main thread may set signal handlers.
        mock.patch.object(main_module, "_on_stop_signals", lambda stop: nullcontext()),
        mock.patch.object(rpc, "_methods", dict(rpc._methods)),
    ):
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        daemon = started.get(timeout=WAIT_SECONDS)
        assert daemon is not None, "the daemon did not start"
        try:
            yield daemon
        finally:
            daemon.shutdown()
            thread.join(WAIT_SECONDS)
            assert codes == [0], "the daemon did not stop cleanly"


class Run:
    """An attempt that the scheduler started, with its evidence staged."""

    def __init__(self, spawned):
        self.id = spawned.attempt.id
        self.n = spawned.attempt.n
        self.task_id = spawned.task.id
        self.fixture = spawned.task.eval_run_id is not None
        self.runner = spawned.runner_token
        self.bridge = spawned.bridge_token
        folder = Path(spawned.attempt.evidence_dir)
        folder.mkdir(parents=True)
        for name, data in FILES.items():
            (folder / name).write_bytes(data)
        self.evidence = [
            {"path": entry.path, "sha256": entry.sha256, "bytes": entry.bytes}
            for entry in seal_evidence(folder)
        ]

    def params(self, outcome="ok", caps_hit=None):
        """The params of a finish with this outcome, without ``auth``."""
        trajectory = {"schema": 1, "source": "claude_stream", "complete": 1, "caps_hit": caps_hit}
        params = {
            "attempt_id": self.id,
            "idempotency_key": str(uuid.UUID(int=self.id)),
            "outcome": outcome,
            "error_code": None,
            "usage": {"cost_usd": 0.41, "harness_version": "1.2.3"},
            "evidence": self.evidence,
            "trajectory": trajectory,
            "scores": [{"name": "comments", "value": 4}],
            "grades": [{"grader": "schema", "version": 1, "passed": True, "value": 1.0}],
        }
        if outcome == "ok" and not self.fixture:
            params["gate"] = {"artifacts": ["review.md", "review.json"]}
        return params


class Queue:
    """A home folder with a daemon and a scheduler, which ``restart`` replaces.

    The clock and the runners go on across a restart. ``conn`` is the test's own connection.
    """

    def __init__(self, home, conn):
        self.home = home
        self.conn = conn
        self.clock = FakeClock(NOW)
        self.spawner = FakeSpawner(self.clock)
        calls = iter(range(1, 1000))
        self._rng = lambda size: hashlib.shake_256(str(next(calls)).encode()).digest(size)
        self._running = ExitStack()

    def start(self):
        config = load(self.home)
        daemon = self._running.enter_context(daemon_command(self.home, self.clock))
        served = TaskDaemon(daemon, config, self.conn, self.clock)
        self.call, self.store = served.call, served.store
        self.scheduler = Scheduler(
            self.conn,
            self.clock,
            config,
            Preflight([]),
            self.spawner,
            choose_endpoint=lambda task: "fake",
            endpoint_allows=lambda endpoint, task: True,
            harness="fake",
            harness_version=lambda: "1.2.3",
            rng=self._rng,
        )

    def stop(self):
        with self._running:
            self.check_ends()

    def restart(self):
        self.stop()
        self.start()

    def tick(self):
        """Tick, and return the attempts that this started."""
        before = len(self.spawner.spawns)
        self.scheduler.tick()
        return [Run(spawned) for spawned in self.spawner.spawns[before:]]

    def run(self, *, fixture=False):
        """Add a task and start its first attempt."""
        eval_run_id = None
        if fixture:
            with transaction(self.conn):
                eval_run_id = self.conn.execute(
                    "INSERT INTO eval_runs (mode, suite, k, endpoint, harness_version, started_at) "
                    "VALUES ('replay', 'mvp-v1', 3, 'fake', '1', 0)"
                ).lastrowid
        self.store.insert_task(
            owner="user",
            class_="mr_review",
            template="mr",
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=TaskLabel.PRIVATE,
            eval_run_id=eval_run_id,
        )
        [run] = self.tick()
        return run

    def finish(self, run, **changes):
        """The whole response to a finish of ``run`` with its runner token."""
        return self.call("worker.finish", run.runner, **run.params(**changes))

    def crash_in_finish(self, run):
        """Finish ``run`` on a daemon that gets no further than the commit."""

        def crash(*args):
            raise OSError("injected")

        with (
            mock.patch.object(finalize_module, "revoke_tokens", crash),
            pytest.raises(AssertionError, match="without an answer"),
        ):
            self.finish(run)
        assert self.attempt(run)["terminal_reason"] == "ok"
        assert self.tokens(run) == both(None)

    def heartbeat(self, run, **params):
        return self.call("worker.heartbeat", run.runner, attempt_id=run.id, **params)

    def rows(self, table, **where):
        """The table's rows as dicts, oldest first."""
        condition = " AND ".join(f"{name} = :{name}" for name in where) or "1"
        cursor = self.conn.execute(f"SELECT * FROM {table} WHERE {condition} ORDER BY rowid", where)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor]

    def snapshot(self):
        """Every row of every table."""
        tables = self.conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()
        return {table: self.rows(table) for (table,) in tables}

    def attempt(self, run):
        [row] = self.rows("attempts", id=run.id)
        return row

    def tokens(self, run):
        """When each of the attempt's tokens was revoked, by kind."""
        return {
            row["kind"]: row["revoked_at"] for row in self.rows("identities", attempt_id=run.id)
        }

    def leased(self):
        """The attempts that have a lease."""
        return [row["attempt_id"] for row in self.rows("leases")]

    def check_ends(self):
        """Each finished attempt has one terminal state and at most one gate, any other none.

        ``stop`` calls it, so every test checks this before each restart and at its end.
        """
        for attempt in self.rows("attempts"):
            events = [
                json.loads(row["meta"])
                for row in self.rows("audit", task_id=attempt["task_id"], action="attempt_ended")
            ]
            ended = [meta["terminal_reason"] for meta in events if meta["attempt"] == attempt["n"]]
            gates = self.rows("gates", attempt_id=attempt["id"])
            reason = attempt["terminal_reason"]
            if reason is None:
                assert (attempt["state"], ended, gates) == ("running", [], [])
            else:
                assert attempt["state"] == TERMINAL_TO_ATTEMPT_STATE[reason]
                assert ended == [reason]
                assert len(gates) <= 1


@pytest.fixture
def queue(short_tmp):
    (short_tmp / "config.yaml").write_text(CONFIG)
    with closing(db.connect(short_tmp / "evalwright.db")) as conn:
        db.migrate(conn)
        queue = Queue(short_tmp, conn)
        queue.start()
        yield queue
        queue.stop()


def both(at):
    """What ``tokens`` returns if both have this ``revoked_at``."""
    return {"worker": at, "worker_bridge": at}


# Startup


def test_startup_revokes_the_tokens_of_an_attempt_that_finished_just_before_the_stop(queue):
    run = queue.run()
    queue.crash_in_finish(run)
    queue.clock.advance(60)

    queue.restart()

    assert queue.tokens(run) == both(NOW + 60)


def test_a_finish_sent_again_after_the_restart_gets_the_stored_result(queue):
    run = queue.run()
    queue.crash_in_finish(run)
    queue.restart()
    assert queue.tokens(run) == both(NOW)
    before = queue.snapshot()
    assert all(before[table] for table in RECORDS)

    result = queue.finish(run)["result"]

    [stored] = before["attempt_results"]
    assert result == json.loads(stored["result_json"])
    [gate] = before["gates"]
    assert result == {"state": "waiting_gate", "gate_id": gate["id"], "terminal_reason": "ok"}
    assert queue.snapshot() == before  # so there is no ``finish_conflict`` either


def test_startup_leaves_a_running_attempt_its_tokens(queue):
    finished, running = queue.run(), queue.run()
    queue.crash_in_finish(finished)

    queue.restart()

    assert queue.tokens(finished) == both(NOW)
    assert queue.tokens(running) == both(None)
    assert queue.heartbeat(running)["result"] == {"ok": True}
    report = queue.call("worker.report_status", running.bridge, attempt_id=running.id, text="busy")
    assert report["result"] == {"ok": True}
    assert queue.finish(running)["result"]["state"] == "waiting_gate"


def test_startup_twice_is_the_same_as_once(queue):
    crashed, finished, running = queue.run(), queue.run(), queue.run()
    queue.crash_in_finish(crashed)
    assert "result" in queue.finish(finished)
    queue.clock.advance(60)

    queue.restart()
    once = queue.snapshot()
    assert queue.tokens(crashed) == both(NOW + 60)
    queue.clock.advance(60)
    queue.restart()

    assert queue.snapshot() == once
    assert queue.tokens(finished) == both(NOW)
    assert queue.tokens(running) == both(None)


def test_startup_revokes_once_before_it_is_ready_and_answers(queue, monkeypatch, capsys):
    queue.stop()
    capsys.readouterr()
    events = []
    answer = Daemon._answer

    def record_answer(self, line):
        events.append("answer")
        return answer(self, line)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(WAIT_SECONDS)

        def record_revocation(conn, clock):
            events.append("revoke")
            assert clock is queue.clock
            assert conn.execute("SELECT count(*) FROM attempts").fetchone() == (0,)
            assert capsys.readouterr().out == ""
            # So the first request is already waiting while the tokens are being revoked.
            client.connect(str(queue.home / "evalwright.sock"))
            request = {"rpc": "2.0", "id": 1, "method": "daemon.ping", "params": {}}
            client.sendall(json.dumps(request).encode() + b"\n")

        monkeypatch.setattr(main_module, "revoke_finished_attempts", record_revocation)
        monkeypatch.setattr(Daemon, "_answer", record_answer)
        queue.start()
        with client.makefile("rb") as stream:
            assert json.loads(stream.readline())["result"]["ok"] is True

    assert events == ["revoke", "answer"]
    assert capsys.readouterr().out == READY


# A lost worker


@pytest.mark.parametrize("restart", [False, True], ids=["same-daemon", "restarted"])
@pytest.mark.parametrize("reason", ["worker_lost", "lease_lost"])
def test_a_late_finish_from_a_replaced_worker_is_refused(queue, reason, restart):
    old = queue.run()
    queue.clock.advance(TTL)
    if reason == "lease_lost":
        assert queue.tick() == []  # its runner is still alive now
    queue.spawner.processes.clear()
    assert queue.tick() == []
    assert queue.attempt(old)["terminal_reason"] == reason
    queue.clock.advance(BACKOFF)
    [replacement] = queue.tick()
    assert (replacement.task_id, replacement.n) == (old.task_id, 2)
    if restart:
        queue.restart()
    before = queue.snapshot()

    assert queue.finish(old)["error"]["code"] == BAD_TOKEN

    after = queue.snapshot()
    *earlier, refusal = after.pop("audit")
    assert earlier == before.pop("audit")
    assert (refusal["action"], refusal["actor"]) == ("refused", f"worker:{old.id}")
    assert after == before
    assert [after[table] for table in RECORDS] == [[]] * len(RECORDS)
    assert queue.leased() == [replacement.id]
    assert queue.tokens(replacement) == both(None)

    assert queue.heartbeat(replacement)["result"] == {"ok": True}
    assert queue.finish(replacement)["result"]["state"] == "waiting_gate"
    assert [gate["attempt_id"] for gate in queue.rows("gates")] == [replacement.id]


@pytest.mark.parametrize("restart", [False, True], ids=["same-daemon", "restarted"])
def test_an_expired_lease_gets_one_replacement_once_its_row_is_deleted(queue, restart):
    old = queue.run()
    queue.clock.advance(TTL - 1)
    assert queue.tick() == []
    assert queue.attempt(old)["terminal_reason"] is None

    # The runner outlives the lease by more than the backoff, and holds the replacement up.
    for seconds in (1, 40, 40):
        queue.clock.advance(seconds)
        if restart:
            queue.restart()
        assert queue.tick() == []
        assert queue.leased() == [old.id]
        assert queue.attempt(old)["terminal_reason"] == "lease_lost"

    queue.spawner.processes.clear()
    assert queue.tick() == []
    assert queue.leased() == []
    queue.clock.advance(BACKOFF - 1)
    if restart:
        queue.restart()
    assert queue.tick() == []
    queue.clock.advance(1)
    [replacement] = queue.tick()
    assert (replacement.task_id, replacement.n) == (old.task_id, 2)

    # No other one follows while it runs, however long that is.
    for _ in range(3):
        queue.clock.advance(TTL - 1)
        if restart:
            queue.restart()
        assert queue.heartbeat(replacement)["result"] == {"ok": True}
        assert queue.tick() == []
    assert queue.leased() == [replacement.id]
    assert [row["n"] for row in queue.rows("attempts", task_id=old.task_id)] == [1, 2]


def test_a_lost_attempt_keeps_its_terminal_reason_across_restarts(queue):
    old = queue.run()
    named = queue.heartbeat(old, harness_pgid=GROUP, harness_started_at=GROUP_STARTED)
    assert named["result"] == {"ok": True}
    queue.spawner.processes = {GROUP: GROUP_STARTED}  # the runner died, its harness goes on
    queue.clock.advance(TTL)
    assert queue.tick() == []
    lost = queue.attempt(old)
    assert (lost["terminal_reason"], lost["state"]) == ("worker_lost", "worker_lost")
    assert queue.leased() == [old.id]

    # While its harness is being stopped.
    queue.clock.advance(10)
    queue.restart()
    assert queue.tick() == []
    assert queue.attempt(old) == lost
    assert queue.tokens(old) == both(NOW + TTL)

    # Once its lease is released, and once it is replaced.
    queue.spawner.processes.clear()
    queue.spawner.groups_gone[GROUP] = True
    assert queue.tick() == []
    assert queue.leased() == []
    queue.clock.advance(BACKOFF)
    queue.restart()
    [replacement] = queue.tick()
    queue.restart()
    assert queue.finish(old)["error"]["code"] == BAD_TOKEN
    assert queue.finish(replacement)["result"]["state"] == "waiting_gate"
    assert queue.attempt(old) == lost


# Cancel and timeout


@pytest.mark.parametrize("outcome", ["ok", "cancelled"])
@pytest.mark.parametrize("fixture", [False, True], ids=["real", "fixture"])
def test_a_task_cancelled_while_its_attempt_runs_stays_cancelled(queue, fixture, outcome):
    run = queue.run(fixture=fixture)
    assert queue.call("task.cancel", task_id=run.task_id)["result"]["state"] == "cancelled"
    assert queue.leased() == [run.id]
    queue.clock.advance(60)

    result = queue.finish(run, outcome=outcome)["result"]

    assert result == {"state": "cancelled", "terminal_reason": outcome}
    assert queue.attempt(run)["terminal_reason"] == outcome
    assert queue.rows("gates") == queue.rows("leases") == []
    assert queue.tokens(run) == both(NOW + 60)

    before = queue.snapshot()
    queue.clock.advance(DAY)
    queue.restart()
    assert queue.tick() == []
    assert queue.snapshot() == before
    assert queue.store.get_task(run.task_id).state == "cancelled"


@pytest.mark.parametrize(
    ("fixture", "state"), [(False, "failed"), (True, "graded")], ids=["real", "fixture"]
)
def test_a_timeout_is_final(queue, fixture, state):
    run = queue.run(fixture=fixture)

    result = queue.finish(run, outcome="timeout", caps_hit="wall_clock")["result"]

    assert result == {"state": state, "terminal_reason": "timeout"}
    assert queue.store.get_task(run.task_id).state == state
    assert queue.rows("gates") == queue.rows("leases") == []
    assert queue.tokens(run) == both(NOW)

    before = queue.snapshot()
    queue.clock.advance(DAY)
    queue.restart()
    assert queue.tick() == []  # no retry was queued
    assert queue.snapshot() == before
