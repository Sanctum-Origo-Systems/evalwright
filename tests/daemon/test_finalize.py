"""``finalize()`` as a whole (SPEC.md#finalize), on attempts that the real scheduler started."""

import hashlib
import json
import os
import sqlite3
import sys
import uuid
from contextlib import closing
from pathlib import Path

import pytest

from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel, TaskState
from evalwright.daemon import finalize as finalize_module
from evalwright.daemon.evidence import EvidenceCheck, verify_evidence
from evalwright.daemon.finalize import finalize
from evalwright.daemon.finalize_guards import revoke_finished_attempts
from evalwright.daemon.identities import resolve
from evalwright.daemon.leases import FakeSpawner, Leases
from evalwright.daemon.preflight import Preflight
from evalwright.daemon.rpc import InvalidParamsError
from evalwright.daemon.scheduler import Scheduler
from evalwright.store import db
from evalwright.store.repo import SqliteStore, transaction
from evalwright.worker.folders import EvidenceEntry, seal_evidence

NOW = 5000
TTL = 1500
FILES = {
    "review.md": b"# Review\n",
    "review.json": b'{"comments": []}\n',
    "scores.json": b"[]\n",
    "trajectory.jsonl": b"{}\n",
    "run.json": b"{}\n",
}
OUTPUTS = ["review.md", "review.json"]
GATE = {"artifacts": OUTPUTS}
USAGE = {
    "cost_usd": 0.41,
    "input_tokens": 120000,
    "output_tokens": 4000,
    "duration_ms": 61500,
    "num_turns": 6,
    "model": "model-1",
    "harness_version": "1.2.4",
}
TRAJECTORY = {
    "schema": 1,
    "source": "claude_stream",
    "complete": 1,
    "turns": 7,
    "tool_calls": 14,
    "tool_errors": 2,
    "retries": 3,
    "refusals": 4,
    "repeated_reads": 1,
    "loops": 5,
    "caps_hit": None,
    "tests_before_done": 0,
    "subagents": 8,
    "unknown_events": 9,
    "wall_ms": 61400,
}
SCORES = [{"name": "comments", "value": 4}, {"name": "anchors_dropped", "value": None}]
GRADES = [
    {"grader": "schema", "version": 2, "passed": True, "value": 1.0, "detail": "4 of 4"},
    {"grader": "scope", "version": 1, "passed": False, "value": None, "detail": None},
]
VOID = "evidence failed verification"
RECORDS = ("evidence_files", "trajectory_summaries", "scores", "grader_results")


def _rng():
    """A fake rng whose calls never agree."""
    calls = iter(range(1, 1000))
    return lambda size: hashlib.shake_256(str(next(calls)).encode()).digest(size)


class Run:
    """An attempt that the scheduler started, with its evidence staged."""

    def __init__(self, spawned):
        self.id = spawned.attempt.id
        self.n = spawned.attempt.n
        self.task_id = spawned.task.id
        self.fixture = spawned.task.eval_run_id is not None
        self.token = spawned.runner_token
        self.folder = Path(spawned.attempt.evidence_dir)
        self.folder.mkdir(parents=True)
        for name, data in FILES.items():
            (self.folder / name).write_bytes(data)
        self.listed = seal_evidence(self.folder)

    def params(self, **changes):
        """A good ``ok`` finish of this attempt, with some fields changed. None drops a gate."""
        params = {
            "attempt_id": self.id,
            "idempotency_key": str(uuid.UUID(int=self.id)),
            "auth": {"token": self.token},
            "outcome": "ok",
            "error_code": None,
            "usage": USAGE,
            "evidence": [
                {"path": entry.path, "sha256": entry.sha256, "bytes": entry.bytes}
                for entry in self.listed
            ],
            "trajectory": TRAJECTORY,
            "scores": SCORES,
            "grades": GRADES,
        }
        if not self.fixture:
            params["gate"] = GATE
        params |= changes
        if params.get("gate", GATE) is None:
            del params["gate"]
        return params


class Queue:
    """A home folder with its database, and the real scheduler with a fake spawner."""

    def __init__(self, home, conn):
        self.home = home
        self.clock = FakeClock(NOW)
        self.spawner = FakeSpawner(self.clock)
        self.rng = _rng()
        self.installation_changed = False
        self.restart(conn)

    def restart(self, conn, config=None):
        """New objects over the same database, as after a daemon restart."""
        if config is not None:
            (self.home / "config.yaml").write_text(config)
        self.conn = conn
        self.config = load(self.home)
        self.store = SqliteStore(conn, self.clock)
        self.scheduler = Scheduler(
            conn,
            self.clock,
            self.config,
            Preflight([]),
            self.spawner,
            choose_endpoint=lambda task: "fake",
            endpoint_allows=lambda endpoint, task: True,
            harness="fake",
            harness_version=lambda: "1.2.3",
            installation_changed=lambda: self.installation_changed,
            rng=self.rng,
        )

    def add_task(self, *, fixture=False):
        eval_run_id = None
        if fixture:
            with transaction(self.conn):
                eval_run_id = self.conn.execute(
                    "INSERT INTO eval_runs (id, mode, suite, k, endpoint, harness_version, "
                    "started_at) VALUES (77, 'replay', 'mvp-v1', 3, 'fake', '1', 0)"
                ).lastrowid
        return self.store.insert_task(
            owner="user",
            class_="mr_review",
            template="mr",
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=TaskLabel.PRIVATE,
            eval_run_id=eval_run_id,
        )

    def start(self):
        """Tick, which must start exactly one attempt, and stage its evidence."""
        before = len(self.spawner.spawns)
        self.scheduler.tick()
        [spawned] = self.spawner.spawns[before:]
        return Run(spawned)

    def run(self, *, fixture=False):
        self.add_task(fixture=fixture)
        return self.start()

    def finish(self, run, conn=None, **changes):
        return self.send(run, run.params(**changes), conn)

    def send(self, run, params, conn=None):
        """Call ``finalize`` as ``rpc.py`` would, by default on the daemon's own connection."""
        conn = conn or self.conn
        identity = resolve(SqliteStore(conn, self.clock), run.token)
        try:
            return finalize(conn, self.clock, self.config, identity, params)
        finally:
            assert not conn.in_transaction

    def refused(self, run, **changes):
        """The code a finish is refused with. Checks that it changes no table."""
        before = self.snapshot()
        with pytest.raises(EvalwrightError) as caught:
            self.finish(run, **changes)
        assert self.snapshot() == before
        return caught.value.code

    def cancel(self, task_id, conn=None):
        SqliteStore(conn or self.conn, self.clock).transition(
            task_id,
            TaskState.RUNNING,
            TaskState.CANCELLED,
            actor="user",
            action="cancelled",
            meta={},
        )

    def write(self, sql, *values):
        with transaction(self.conn):
            self.conn.execute(sql, values)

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

    def task(self, run):
        return self.store.get_task(run.task_id)

    def attempt(self, run):
        [row] = self.rows("attempts", id=run.id)
        return row

    def ending(self, run):
        """The attempt's ``(terminal_reason, state, error_code)``."""
        row = self.attempt(run)
        return row["terminal_reason"], row["state"], row["error_code"]

    def why(self, run):
        """The task's ``(fail_code, fail_reason)``."""
        task = self.task(run)
        return task.fail_code, task.fail_reason

    def audit(self, run, *actions):
        """The ``(action, meta)`` of the task's events with these actions."""
        rows = self.rows("audit", task_id=run.task_id)
        return [
            (row["action"], json.loads(row["meta"])) for row in rows if row["action"] in actions
        ]

    def tokens(self, run):
        """The ``revoked_at`` of the runner token and of the bridge token."""
        return [row["revoked_at"] for row in self.rows("identities", attempt_id=run.id)]

    def check_ends(self):
        """One terminal reason and event for each attempt that ended, and one gate per task."""
        for attempt in self.rows("attempts"):
            ended = [
                json.loads(row["meta"])["terminal_reason"]
                for row in self.rows("audit", task_id=attempt["task_id"], action="attempt_ended")
                if json.loads(row["meta"])["attempt"] == attempt["n"]
            ]
            reason = attempt["terminal_reason"]
            assert ended == ([] if reason is None else [reason])
        gates = [gate["task_id"] for gate in self.rows("gates")]
        assert len(gates) == len(set(gates))


@pytest.fixture
def queue(short_tmp):
    with closing(db.connect(short_tmp / "evalwright.db")) as conn:
        db.migrate(conn)
        queue = Queue(short_tmp, conn)
        yield queue
        queue.conn = conn  # a restarted daemon's connection is closed by now
        queue.check_ends()


@pytest.fixture
def second(queue):
    """Another connection to the same database."""
    with closing(db.connect(queue.home / "evalwright.db")) as conn:
        yield conn


@pytest.fixture
def during_check(monkeypatch):
    """Has a function called once, while ``finalize`` checks the evidence."""

    def install(action):
        pending = [action]

        def check(folder, listed):
            if pending:
                pending.pop()()
            return verify_evidence(folder, listed)

        monkeypatch.setattr(finalize_module, "verify_evidence", check)

    return install


def entry(path, data):
    return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def observed(queue, run):
    """The attempt's ``evidence_files`` rows by path, without the attempt's ID."""
    rows = queue.rows("evidence_files", attempt_id=run.id)
    return {row["path"]: (row["sha256"], row["bytes"]) for row in rows}


def on_disk(files):
    return {path: (hashlib.sha256(data).hexdigest(), len(data)) for path, data in files.items()}


# A good finish


def test_a_real_ok_finish_opens_one_gate(queue):
    run = queue.run()
    queue.clock.advance(60)

    result = queue.finish(run)

    [gate] = queue.rows("gates")
    assert result == {"state": "waiting_gate", "gate_id": gate["id"], "terminal_reason": "ok"}
    assert gate == {
        "id": gate["id"],
        "task_id": run.task_id,
        "attempt_id": run.id,
        "kind": "final_review",
        "status": "open",
        "opened_at": NOW + 60,
        "decided_at": None,
        "approval_id": None,
    }
    assert queue.task(run).state == "waiting_gate"
    assert queue.task(run).finished_at is None
    assert queue.ending(run) == ("ok", "ok", None)
    assert queue.attempt(run)["ended_at"] == NOW + 60
    assert queue.audit(run, "attempt_ended", "gate_opened", "requeued", "failed", "graded") == [
        ("attempt_ended", {"attempt": 1, "terminal_reason": "ok"}),
        ("gate_opened", {"attempt": 1, "gate_id": gate["id"]}),
    ]
    assert {row["at"] for row in queue.rows("audit")[-2:]} == {NOW + 60}
    assert {row["actor"] for row in queue.rows("audit")[-2:]} == {"core"}
    assert queue.rows("leases") == []
    assert queue.tokens(run) == [NOW + 60, NOW + 60]
    [stored] = queue.rows("attempt_results")
    assert json.loads(stored["result_json"]) == result
    assert stored["attempt_id"] == run.id
    assert stored["idempotency_key"] == run.params()["idempotency_key"]
    assert stored["at"] == NOW + 60


def test_a_finish_opens_its_gate_after_an_update_of_the_installation(queue):
    run = queue.run()
    waiting = queue.add_task()
    queue.installation_changed = True
    queue.scheduler.tick()

    assert queue.finish(run)["state"] == "waiting_gate"
    [gate] = queue.rows("gates")
    assert (gate["attempt_id"], gate["status"]) == (run.id, "open")

    queue.scheduler.tick()  # the slot is free now
    assert queue.store.get_task(waiting).state == "queued"
    assert len(queue.spawner.spawns) == 1


@pytest.mark.parametrize("fixture", [False, True], ids=["real", "fixture"])
def test_a_finish_records_what_was_sent(queue, fixture):
    run = queue.run(fixture=fixture)
    queue.clock.advance(60)
    queue.finish(run)

    assert observed(queue, run) == on_disk(FILES)
    attempt = queue.attempt(run)
    assert {name: attempt[name] for name in USAGE} == USAGE
    assert queue.rows("trajectory_summaries") == [
        TRAJECTORY
        | {
            "attempt_id": run.id,
            "input_tokens": 120000,
            "output_tokens": 4000,
            "cost_usd": 0.41,
            "quota_used": None,
        }
    ]
    common = {"task_id": run.task_id, "attempt_id": run.id, "at": NOW + 60}
    score = common | {"value_text": None, "source": "check"}
    assert queue.rows("scores") == [
        score | {"id": 1, "name": "comments", "value_num": 4.0},
        score | {"id": 2, "name": "anchors_dropped", "value_num": None},
    ]
    common |= {"eval_run_id": 77 if fixture else None, "fixture": None}
    assert queue.rows("grader_results") == [
        {
            "id": 1,
            "grader": "schema",
            "grader_version": 2,
            "passed": 1,
            "value_num": 1.0,
            "detail": "4 of 4",
        }
        | common,
        {
            "id": 2,
            "grader": "scope",
            "grader_version": 1,
            "passed": 0,
            "value_num": None,
            "detail": None,
        }
        | common,
    ]


def test_usage_sent_as_none_is_stored_as_null(queue):
    run = queue.run()
    queue.finish(run, usage=dict.fromkeys(USAGE) | {"harness_version": "1.2.4"})
    attempt = queue.attempt(run)
    assert {name for name in USAGE if attempt[name] is None} == USAGE.keys() - {"harness_version"}
    [summary] = queue.rows("trajectory_summaries")
    assert summary["input_tokens"] is summary["output_tokens"] is summary["cost_usd"] is None


@pytest.mark.parametrize(
    ("outcome", "state"), [("ok", "ok"), ("error", "error"), ("timeout", "killed")]
)
def test_a_fixture_finish_is_graded(queue, outcome, state):
    run = queue.run(fixture=True)
    assert queue.finish(run, outcome=outcome) == {"state": "graded", "terminal_reason": outcome}
    assert queue.ending(run) == (outcome, state, None)
    assert queue.task(run).state == "graded"
    assert queue.task(run).finished_at == NOW
    assert queue.why(run) == (None, None)
    assert queue.rows("gates") == queue.rows("leases") == []
    assert queue.audit(run, "graded", "requeued") == [("graded", {"attempt": 1, "reason": outcome})]


def test_the_evidence_is_checked_outside_a_transaction(queue, during_check):
    run = queue.run()
    checked = []
    during_check(lambda: checked.append(queue.conn.in_transaction))
    queue.finish(run)
    assert checked == [False]


# Replay


@pytest.mark.parametrize("auth", ["same", "another"])
def test_a_repeated_finish_returns_the_stored_result(queue, auth):
    run = queue.run()
    result = queue.finish(run)
    assert None not in queue.tokens(run)
    before = queue.snapshot()
    changes = {"auth": {"token": "x"}} if auth == "another" else {}
    assert queue.finish(run, **changes) == result
    assert queue.snapshot() == before


def test_a_repeated_finish_that_differs_is_audited(queue):
    run = queue.run()
    result = queue.finish(run)
    before = queue.snapshot()

    assert queue.finish(run, outcome="error") == result

    after = queue.snapshot()
    *earlier, event = after.pop("audit")
    assert earlier == before.pop("audit")
    assert after == before
    assert (event["action"], event["task_id"]) == ("finish_conflict", run.task_id)


# Refusals


def test_a_revoked_token_without_a_result_is_refused(queue):
    run = queue.run()
    queue.write("UPDATE identities SET revoked_at = 1")
    assert queue.refused(run) is ErrorCode.BAD_TOKEN


def test_a_live_token_without_its_lease_is_refused(queue):
    run = queue.run()
    queue.write("DELETE FROM leases")
    assert queue.refused(run) is ErrorCode.LEASE_LOST


def test_a_late_finish_from_a_replaced_worker_is_refused(queue):
    lost = queue.run()
    queue.clock.advance(TTL)
    queue.spawner.processes.clear()
    queue.scheduler.tick()
    assert queue.ending(lost) == ("worker_lost", "worker_lost", None)
    queue.clock.advance(60)
    replacement = queue.start()
    assert (replacement.task_id, replacement.n) == (lost.task_id, 2)

    assert queue.refused(lost) is ErrorCode.BAD_TOKEN
    assert queue.finish(replacement)["state"] == "waiting_gate"


MALFORMED = {
    "bytes-true": {"evidence": [{**entry("review.md", FILES["review.md"]), "bytes": True}]},
    "worker-lost": {"outcome": "worker_lost"},
    "key-number": {"idempotency_key": 7},
}


@pytest.mark.parametrize("changes", MALFORMED.values(), ids=MALFORMED)
def test_malformed_params_change_nothing(queue, changes):
    run = queue.run()
    before = queue.snapshot()
    with pytest.raises(InvalidParamsError):
        queue.finish(run, **changes)
    assert queue.snapshot() == before
    assert queue.finish(run)["state"] == "waiting_gate"


@pytest.mark.parametrize("changes", MALFORMED.values(), ids=MALFORMED)
def test_malformed_params_with_a_revoked_token_are_a_bad_token(queue, changes):
    run = queue.run()
    queue.write("UPDATE identities SET revoked_at = 1")
    assert queue.refused(run, **changes) is ErrorCode.BAD_TOKEN


# Failed evidence


def change(folder):
    (folder / "review.md").write_bytes(b"# Changed\n")
    return FILES | {"review.md": b"# Changed\n"}


def remove(folder):
    (folder / "review.md").unlink()
    return {path: data for path, data in FILES.items() if path != "review.md"}


def add(folder):
    (folder / "extra.md").write_bytes(b"extra\n")
    return FILES | {"extra.md": b"extra\n"}


def link(folder):
    (folder / "link.md").symlink_to(folder / "review.md")
    return FILES


def assert_evidence_failed(queue, run, result):
    state = "graded" if run.fixture else "failed"
    assert result == {"state": state, "terminal_reason": "error"}
    assert queue.ending(run) == ("error", "error", "EVIDENCE_MISSING")
    task = queue.task(run)
    assert (task.state, task.not_before, task.finished_at) == (state, 0, NOW)
    why = (None, None) if run.fixture else ("EVIDENCE_MISSING", "evidence_missing")
    assert queue.why(run) == why
    assert queue.audit(run, "requeued", "failed", "graded") == [
        (state, {"attempt": 1, "reason": "error"})
    ]
    assert [(row["passed"], row["detail"]) for row in queue.rows("grader_results")] == [
        (0, VOID),
        (0, VOID),
    ]
    assert queue.rows("gates") == queue.rows("leases") == []
    assert queue.tokens(run) == [NOW, NOW]


@pytest.mark.parametrize("fixture", [False, True], ids=["real", "fixture"])
@pytest.mark.parametrize("tamper", [change, remove, add, link])
def test_evidence_that_is_not_as_listed_fails_the_attempt(queue, tamper, fixture):
    run = queue.run(fixture=fixture)
    files = tamper(run.folder)
    assert_evidence_failed(queue, run, queue.finish(run))
    assert observed(queue, run) == on_disk(files)  # what is there now, not what was listed


def report_file(monkeypatch, name, data):
    """Have the evidence check find one more file, with this name as Python reads it from disk."""

    def check(folder, listed):
        found = verify_evidence(folder, listed)
        extra = EvidenceEntry(name, hashlib.sha256(data).hexdigest(), len(data))
        return EvidenceCheck(passed=False, observed=(*found.observed, extra))

    monkeypatch.setattr(finalize_module, "verify_evidence", check)


@pytest.mark.parametrize("fixture", [False, True], ids=["real", "fixture"])
def test_an_unlisted_name_that_is_not_utf8_is_stored_escaped(queue, monkeypatch, fixture):
    run = queue.run(fixture=fixture)
    name, data = os.fsdecode(b"notes-\xff.md"), b"notes\n"
    if sys.platform == "darwin":  # its file system refuses such a name
        report_file(monkeypatch, name, data)
    else:
        (run.folder / name).write_bytes(data)
    assert_evidence_failed(queue, run, queue.finish(run))
    assert observed(queue, run) == on_disk(FILES | {"notes-\\xff.md": data})


def test_a_name_that_equals_an_escaped_one_does_not_stop_the_finish(queue, monkeypatch):
    run = queue.run()
    (run.folder / "notes-\\xff.md").write_bytes(b"first\n")
    report_file(monkeypatch, os.fsdecode(b"notes-\xff.md"), b"second\n")
    assert_evidence_failed(queue, run, queue.finish(run))
    assert observed(queue, run) == on_disk(FILES | {"notes-\\xff.md": b"first\n"})


# What happens during the evidence check


def expire(queue, conn):
    Leases(conn, queue.clock, queue.config).expire(queue.clock.now(), queue.spawner)


def test_a_lease_that_expires_during_the_evidence_check(queue, second, during_check):
    run = queue.run()
    after_expiry = []

    def run_out():
        queue.clock.advance(TTL)
        expire(queue, second)  # the runner is alive, so its lease stays while it is stopped
        after_expiry.append(queue.snapshot())

    during_check(run_out)
    with pytest.raises(EvalwrightError) as caught:
        queue.finish(run)

    assert caught.value.code is ErrorCode.BAD_TOKEN
    assert [queue.snapshot()] == after_expiry
    assert queue.ending(run) == ("lease_lost", "worker_lost", None)
    assert len(queue.audit(run, "attempt_ended")) == 1
    assert queue.rows("gates") == []


def test_a_finish_that_commits_just_before_a_dead_runner_is_noticed_wins(
    queue, second, monkeypatch
):
    run = queue.run()
    after_finish = []

    def finish_and_exit(pid, started_at):
        """The runner finishes after ``expire`` has read its lease, and is dead when checked."""
        queue.finish(run, second)
        after_finish.append(queue.snapshot())
        return False

    monkeypatch.setattr(queue.spawner, "process_alive", finish_and_exit)
    expire(queue, queue.conn)

    assert [queue.snapshot()] == after_finish
    assert queue.task(run).state == "waiting_gate"
    assert queue.ending(run) == ("ok", "ok", None)
    assert len(queue.audit(run, "attempt_ended")) == 1


def test_a_lease_that_runs_out_unnoticed_during_the_evidence_check(queue, during_check):
    run = queue.run()
    during_check(lambda: queue.clock.advance(TTL))
    assert queue.refused(run) is ErrorCode.LEASE_LOST
    assert queue.tokens(run) == [None, None]


def test_a_second_copy_that_finishes_during_the_evidence_check(queue, second, during_check):
    run = queue.run()
    copies, after_copy = [], []

    def finish_copy():
        copies.append(queue.finish(run, second))
        after_copy.append(queue.snapshot())

    during_check(finish_copy)
    result = queue.finish(run)

    assert copies == [result]
    assert [queue.snapshot()] == after_copy
    assert queue.ending(run) == ("ok", "ok", None)
    assert len(queue.audit(run, "attempt_ended")) == 1
    assert len(queue.rows("gates")) == len(queue.rows("attempt_results")) == 1
    assert queue.audit(run, "finish_conflict") == []


def test_a_task_cancelled_during_the_evidence_check_stays_cancelled(queue, second, during_check):
    run = queue.run()
    during_check(lambda: queue.cancel(run.task_id, second))
    assert queue.finish(run) == {"state": "cancelled", "terminal_reason": "ok"}
    assert queue.task(run).state == "cancelled"
    assert queue.rows("gates") == []


# Outcomes


CONTRADICTIONS = {
    "sandbox-off": ({"error_code": "SANDBOX_OFF"}, "failed", "SANDBOX_OFF"),
    "turn-cap": ({"trajectory": TRAJECTORY | {"caps_hit": "turns"}}, "failed", None),
    "incomplete": (
        {"trajectory": TRAJECTORY | {"complete": 0}},
        "queued",
        "TRAJECTORY_INCOMPLETE",
    ),
    "empty-gate": ({"gate": {"artifacts": []}}, "queued", "gate_request"),
}


@pytest.mark.parametrize(("changes", "state", "code"), CONTRADICTIONS.values(), ids=CONTRADICTIONS)
def test_a_contradictory_real_ok_is_an_error(queue, changes, state, code):
    run = queue.run()
    assert queue.finish(run, **changes) == {"state": state, "terminal_reason": "error"}
    assert queue.ending(run) == ("error", "error", code)
    assert queue.task(run).state == state
    assert queue.task(run).not_before == (NOW + 60 if state == "queued" else 0)
    assert queue.rows("gates") == []


def test_an_incomplete_fixture_ok_is_graded_as_an_error(queue):
    run = queue.run(fixture=True)
    result = queue.finish(run, trajectory=TRAJECTORY | {"complete": 0})
    assert result == {"state": "graded", "terminal_reason": "error"}
    assert queue.ending(run) == ("error", "error", "TRAJECTORY_INCOMPLETE")


BAD_GATES = {
    "none": None,
    "runner-file-only": {"artifacts": ["run.json"]},
    "output-missing": {"artifacts": ["review.md"]},
    "runner-file-too": {"artifacts": [*OUTPUTS, "run.json"]},
}


@pytest.mark.parametrize("gate", BAD_GATES.values(), ids=BAD_GATES)
def test_a_real_ok_without_the_right_gate_is_requeued(queue, gate):
    run = queue.run()
    assert queue.finish(run, gate=gate) == {"state": "queued", "terminal_reason": "error"}
    assert queue.ending(run) == ("error", "error", "gate_request")
    assert queue.rows("gates") == []
    assert queue.task(run).not_before == NOW + 60
    assert queue.audit(run, "attempt_ended", "requeued") == [
        ("attempt_ended", {"attempt": 1, "terminal_reason": "error"}),
        ("requeued", {"attempt": 1, "reason": "error"}),
    ]


def test_a_gate_over_no_class_output_opens_nothing(queue):
    run = queue.run()
    for name in OUTPUTS:
        (run.folder / name).unlink()
    run.listed = seal_evidence(run.folder)
    queue.finish(run, gate={"artifacts": ["run.json"]})
    assert queue.ending(run) == ("error", "error", "gate_request")
    assert queue.rows("gates") == []


def test_the_order_of_the_gates_files_does_not_matter(queue):
    run = queue.run()
    assert queue.finish(run, gate={"artifacts": OUTPUTS[::-1]})["state"] == "waiting_gate"


def test_a_real_task_without_a_gate_fails_on_its_fourth_attempt(queue):
    queue.add_task()
    for n, delay in enumerate([60, 300, 1500], start=1):
        run = queue.start()
        assert run.n == n
        assert queue.finish(run, gate=None)["state"] == "queued"
        assert queue.task(run).not_before == queue.clock.now() + delay
        queue.clock.advance(delay - 1)
        queue.scheduler.tick()
        assert queue.task(run).state == "queued"
        queue.clock.advance(1)
    last = queue.start()
    assert last.n == 4
    assert queue.finish(last, gate=None) == {"state": "failed", "terminal_reason": "error"}
    assert queue.ending(last) == ("error", "error", "gate_request")
    assert queue.task(last).finished_at == queue.clock.now()
    assert len(queue.audit(last, "requeued")) == 3
    assert queue.rows("gates") == []


@pytest.mark.parametrize("backoff", ["[2]", "[2, 9]"], ids=["exact", "spare-delay"])
def test_the_retries_are_those_of_the_config(queue, backoff):
    queue.restart(queue.conn, f"scheduler: {{ retries: 1, backoff_minutes: {backoff} }}")
    run = queue.run()
    queue.clock.advance(5)
    queue.finish(run, gate=None)
    assert queue.task(run).not_before == NOW + 5 + 120
    assert len(queue.audit(run, "requeued")) == 1

    queue.clock.advance(120)
    run = queue.start()
    assert queue.finish(run, gate=None)["state"] == "failed"
    assert len(queue.audit(run, "requeued")) == 1


TURN_CAP = {"outcome": "error", "gate": None, "trajectory": TRAJECTORY | {"caps_hit": "turns"}}


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        (TURN_CAP, (None, "turn_cap")),
        ({"outcome": "timeout", "gate": None}, (None, "wall_clock_cap")),
        ({"outcome": "error", "error_code": "SANDBOX_OFF"}, ("SANDBOX_OFF", "sandbox_off")),
    ],
    ids=["turn-cap", "timeout", "sandbox-off"],
)
def test_a_task_that_fails_says_why(queue, changes, why):
    run = queue.run()
    assert queue.finish(run, **changes)["state"] == "failed"
    assert queue.why(run) == why
    # The audit says only how the attempt ended.
    reason = changes["outcome"]
    assert queue.audit(run, "failed") == [("failed", {"attempt": 1, "reason": reason})]


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"gate": None}, (None, "output_check: gate_request")),
        ({"outcome": "error"}, (None, "harness_exit")),
        (
            {"trajectory": TRAJECTORY | {"complete": 0}},
            ("TRAJECTORY_INCOMPLETE", "harness_exit"),
        ),
    ],
    ids=["no-gate", "error", "incomplete"],
)
def test_only_the_last_failure_of_a_task_says_why(queue, changes, why):
    queue.restart(queue.conn, "scheduler: { retries: 1, backoff_minutes: [1] }")
    run = queue.run()
    assert queue.finish(run, **changes)["state"] == "queued"
    assert queue.why(run) == (None, None)

    queue.clock.advance(60)
    run = queue.start()
    assert queue.finish(run, **changes)["state"] == "failed"
    assert queue.why(run) == why


@pytest.mark.parametrize(
    "changes",
    [TURN_CAP, {"outcome": "timeout"}, {"outcome": "error", "error_code": "SANDBOX_OFF"}],
    ids=["turn-cap", "timeout", "sandbox-off"],
)
def test_a_cancelled_task_gets_no_reason(queue, changes):
    run = queue.run()
    queue.cancel(run.task_id)
    assert queue.finish(run, **changes)["state"] == "cancelled"
    assert queue.why(run) == (None, None)


def test_a_fixture_finish_with_a_gate_is_graded_as_an_error(queue):
    run = queue.run(fixture=True)
    assert queue.finish(run, gate=GATE) == {"state": "graded", "terminal_reason": "error"}
    assert queue.ending(run) == ("error", "error", "INVALID_STATE")
    assert queue.rows("gates") == []


@pytest.mark.parametrize(
    ("outcome", "state"), [("error", "queued"), ("timeout", "failed"), ("cancelled", "failed")]
)
def test_a_gate_on_another_outcome_is_ignored_and_noted(queue, outcome, state):
    run = queue.run()
    assert queue.finish(run, outcome=outcome) == {"state": state, "terminal_reason": outcome}
    assert queue.rows("gates") == []
    assert queue.audit(run, "attempt_ended") == [
        ("attempt_ended", {"attempt": 1, "terminal_reason": outcome, "gate_ignored": True})
    ]


@pytest.mark.parametrize("outcome", ["cancelled", "ok", "error"])
@pytest.mark.parametrize("fixture", [False, True], ids=["real", "fixture"])
def test_a_cancelled_task_stays_cancelled(queue, fixture, outcome):
    run = queue.run(fixture=fixture)
    queue.cancel(run.task_id)
    queue.clock.advance(60)
    result = queue.finish(run, outcome=outcome)
    assert result == {"state": "cancelled", "terminal_reason": outcome}
    task = queue.task(run)
    assert (task.state, task.not_before, task.finished_at) == ("cancelled", 0, NOW)
    assert queue.ending(run) == (outcome, outcome, None)
    assert queue.rows("gates") == queue.rows("leases") == []
    assert queue.audit(run, "requeued", "failed", "graded", "gate_opened") == []
    [stored] = queue.rows("attempt_results")
    assert json.loads(stored["result_json"]) == result
    assert [row["passed"] for row in queue.rows("grader_results")] == [1, 0]
    assert None not in queue.tokens(run)


# A run without its sandbox


SANDBOX_OFF = {"outcome": "error", "error_code": "SANDBOX_OFF", "gate": None}
KEY = {
    "endpoint": "claude-max",
    "harness_version": "1.2.3",
    "policy_hash": "ab" * 32,
    "auth_path": "subscription_login",
    "endpoint_sha256": "ef" * 32,
}


def run_after_a_pass(queue, *, fixture=False):
    """A run whose dispatch found a passing self-test."""
    run = queue.run(fixture=fixture)
    queue.write(
        f"INSERT INTO selftests (id, {', '.join(KEY)}, passed, report_sha256, at) "
        "VALUES (8, ?, ?, ?, ?, ?, 1, 'r', 0)",
        *KEY.values(),
    )
    queue.write("UPDATE attempts SET selftest_id = 8 WHERE id = ?", run.id)
    return run


def failed_selftests(queue):
    return queue.rows("selftests", passed=0)


def the_failed_selftest(run, at):
    report = json.dumps({"attempt": run.id, "reason": "SANDBOX_OFF"}, separators=(",", ":"))
    sha256 = hashlib.sha256(report.encode()).hexdigest()
    return {"id": 9, **KEY, "passed": 0, "report_sha256": sha256, "cost_usd": 0.0, "at": at}


@pytest.mark.parametrize(
    ("fixture", "outcome", "state"),
    [(False, "error", "failed"), (False, "ok", "failed"), (True, "error", "graded")],
    ids=["real", "contradictory-ok", "fixture"],
)
def test_a_finish_with_sandbox_off_adds_one_failing_self_test(queue, fixture, outcome, state):
    run = run_after_a_pass(queue, fixture=fixture)
    queue.clock.advance(60)
    for _ in range(2):  # the second is a replay
        assert queue.finish(run, **SANDBOX_OFF | {"outcome": outcome})["state"] == state
        assert failed_selftests(queue) == [the_failed_selftest(run, NOW + 60)]


def test_a_heartbeat_and_a_finish_with_sandbox_off_add_one_row_together(queue):
    run = run_after_a_pass(queue)
    Leases(queue.conn, queue.clock, queue.config).heartbeat(run.id, sandbox_off=True)
    assert failed_selftests(queue) == []
    queue.finish(run, **SANDBOX_OFF)
    expire(queue, queue.conn)
    assert failed_selftests(queue) == [the_failed_selftest(run, NOW)]


def test_a_finish_with_sandbox_off_whose_evidence_fails_still_adds_the_row(queue):
    run = run_after_a_pass(queue)
    (run.folder / "run.json").unlink()
    queue.finish(run, **SANDBOX_OFF)
    assert queue.ending(run) == ("error", "error", "EVIDENCE_MISSING")
    assert failed_selftests(queue) == [the_failed_selftest(run, NOW)]


def test_a_finish_with_sandbox_off_of_a_cancelled_task_still_adds_the_row(queue):
    run = run_after_a_pass(queue)
    queue.cancel(run.task_id)
    assert queue.finish(run, **SANDBOX_OFF)["state"] == "cancelled"
    assert queue.task(run).state == "cancelled"
    assert failed_selftests(queue) == [the_failed_selftest(run, NOW)]


def test_any_other_finish_adds_no_self_test(queue):
    run = run_after_a_pass(queue)
    queue.finish(run, outcome="error", error_code="SELFTEST_REQUIRED", gate=None)
    assert failed_selftests(queue) == []


def test_a_finish_with_sandbox_off_of_an_attempt_without_a_self_test_adds_no_row(queue):
    run = queue.run()  # as from before the column
    assert queue.finish(run, **SANDBOX_OFF)["state"] == "failed"
    assert queue.ending(run) == ("error", "error", "SANDBOX_OFF")
    assert queue.rows("selftests") == []


@pytest.mark.parametrize("write", ["selftests", "attempt_results"])
def test_a_failed_transaction_leaves_neither_the_row_nor_an_ended_attempt(queue, write):
    run = run_after_a_pass(queue)
    before = queue.snapshot()
    queue.conn.execute(
        f"CREATE TEMP TRIGGER fail BEFORE INSERT ON {write} "
        "BEGIN SELECT RAISE(ABORT, 'injected'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        queue.finish(run, **SANDBOX_OFF)
    assert queue.snapshot() == before
    assert queue.ending(run) == (None, "running", None)


# Failures


@pytest.mark.parametrize(
    "write",
    [
        *(f"INSERT ON {table}" for table in (*RECORDS, "gates", "audit", "attempt_results")),
        "UPDATE ON attempts",
        "UPDATE ON tasks",
        "DELETE ON leases",
    ],
)
def test_a_failure_inside_the_transaction_leaves_nothing(queue, write):
    run = queue.run()
    before = queue.snapshot()
    queue.conn.execute(
        f"CREATE TEMP TRIGGER fail BEFORE {write} BEGIN SELECT RAISE(ABORT, 'injected'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        queue.finish(run)
    assert queue.snapshot() == before
    assert queue.tokens(run) == [None, None]

    queue.conn.execute("DROP TRIGGER fail")
    assert queue.finish(run)["state"] == "waiting_gate"


def test_a_failed_commit_leaves_the_task_without_a_reason(queue):
    run = queue.run()
    # The key is deferred, so every write goes in and only the COMMIT fails.
    queue.write("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    queue.write("CREATE TABLE child (id INTEGER REFERENCES parent DEFERRABLE INITIALLY DEFERRED)")
    queue.write(
        "CREATE TRIGGER broken AFTER UPDATE OF fail_reason ON tasks "
        "BEGIN INSERT INTO child VALUES (1); END"
    )
    before = queue.snapshot()
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        queue.finish(run, **TURN_CAP)
    assert queue.snapshot() == before
    assert (queue.task(run).state, *queue.why(run)) == ("running", None, None)

    queue.write("DROP TRIGGER broken")
    assert queue.finish(run, **TURN_CAP)["state"] == "failed"
    assert queue.why(run) == (None, "turn_cap")


def test_startup_revokes_the_tokens_after_a_crash_behind_the_commit(queue, second, monkeypatch):
    queue.restart(queue.conn, "scheduler: { workers: 2 }")
    run, other = queue.run(), queue.run()

    def crash(*args):
        raise OSError("injected")

    monkeypatch.setattr(finalize_module, "revoke_tokens", crash)
    with pytest.raises(OSError, match="injected"):
        queue.finish(run)
    assert queue.ending(run) == ("ok", "ok", None)
    assert queue.tokens(run) == [None, None]

    queue.restart(second)
    queue.clock.advance(60)
    revoke_finished_attempts(queue.conn, queue.clock)
    assert queue.tokens(run) == [NOW + 60, NOW + 60]
    assert queue.tokens(other) == [None, None]
    [stored] = queue.rows("attempt_results")
    assert queue.finish(run) == json.loads(stored["result_json"])


def test_a_finish_after_a_daemon_restart(queue, second):
    run = queue.run()
    queue.restart(second)
    queue.scheduler.tick()
    assert queue.finish(run)["state"] == "waiting_gate"
