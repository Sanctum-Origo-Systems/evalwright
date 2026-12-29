"""``worker.finish`` on the daemon's socket: the token table of SPEC.md#workerfinish.

What ``finalize()`` does with a call that got through is tested in ``test_finalize.py``.
"""

import hashlib
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from task_daemon import NOW, serve

from evalwright.cli.main import main
from evalwright.core.types import IdentityKind, TaskLabel
from evalwright.daemon import rpc
from evalwright.daemon.identities import revoke_attempt
from evalwright.daemon.leases import FakeSpawner
from evalwright.daemon.preflight import Preflight
from evalwright.daemon.scheduler import Scheduler
from evalwright.worker.folders import seal_evidence

FORBIDDEN_SCOPE = 1001
BAD_TOKEN = 1002
LEASE_LOST = 1008
INVALID_PARAMS = -32602
REASONS = {FORBIDDEN_SCOPE: "forbidden_scope", BAD_TOKEN: "bad_token"}

FILES = {
    "review.md": b"# Review\n",
    "review.json": b'{"comments": []}\n',
    "run.json": b"{}\n",
}


class Attempt:
    """An attempt that the scheduler started, with its evidence staged."""

    def __init__(self, spawned):
        self.id = spawned.attempt.id
        self.task_id = spawned.task.id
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

    def params(self, **changes):
        """The params of a good ``ok`` finish without ``auth``, with some fields changed."""
        return {
            "attempt_id": self.id,
            "idempotency_key": str(uuid.UUID(int=self.id)),
            "outcome": "ok",
            "error_code": None,
            "usage": {"cost_usd": 0.41, "harness_version": "1.2.3"},
            "evidence": self.evidence,
            "trajectory": {"schema": 1, "source": "claude_stream", "complete": 1},
            "scores": [{"name": "comments", "value": 4}],
            "grades": [{"grader": "schema", "version": 1, "passed": True, "value": 1.0}],
            "gate": {"artifacts": ["review.md", "review.json"]},
        } | changes


class Served:
    """A daemon that is serving, and the attempts started on its database."""

    def __init__(self, daemon):
        self.daemon = daemon.daemon
        self.conn = daemon.conn
        self.clock = daemon.clock
        self.store = daemon.store
        self.call = daemon.call
        self.audit = daemon.audit
        self.spawner = FakeSpawner(self.clock)
        calls = iter(range(1, 1000))
        self.scheduler = Scheduler(
            self.conn,
            self.clock,
            daemon.config,
            Preflight([]),
            self.spawner,
            choose_endpoint=lambda task: "fake",
            endpoint_allows=lambda endpoint, task: True,
            harness="fake",
            harness_version=lambda: "1.2.3",
            rng=lambda size: hashlib.shake_256(str(next(calls)).encode()).digest(size),
        )

    def start(self):
        """Start an attempt of a new real task."""
        self.store.insert_task(
            owner="user",
            class_="mr_review",
            template="mr",
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=TaskLabel.PRIVATE,
        )
        before = len(self.spawner.spawns)
        self.scheduler.tick()
        [spawned] = self.spawner.spawns[before:]
        return Attempt(spawned)

    def finish(self, attempt, token=None, **changes):
        """The response to a finish of ``attempt``, by default with its own runner token."""
        return self.call("worker.finish", token or attempt.runner, **attempt.params(**changes))

    def report(self, attempt, text):
        response = self.call(
            "worker.report_status", attempt.bridge, attempt_id=attempt.id, text=text
        )
        assert response["result"] == {"ok": True}

    def revoke(self, attempt):
        revoke_attempt(self.store, attempt.id, self.clock)

    def rows(self, table):
        return self.conn.execute(f"SELECT * FROM {table}").fetchall()

    def work(self):
        """Every row of every table but ``audit``."""
        tables = self.conn.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name != 'audit'"
        ).fetchall()
        return {table: self.rows(table) for (table,) in tables}


@pytest.fixture
def served(short_tmp):
    config = "scheduler: { workers: 2, backoff_minutes: [2, 5, 25] }"
    (short_tmp / "config.yaml").write_text(config)
    with serve(short_tmp) as daemon:
        yield Served(daemon)


def refused(code, actor="user", method="worker.finish", **meta):
    """The audit row of a refused call."""
    return (NOW, None, actor, "refused", {"reason": REASONS[code], "method": method} | meta)


def assert_refused(served, code, actor, attempt, send):
    """``send()`` must get ``code``, add one ``refused`` audit row and change nothing else."""
    work, audit = served.work(), served.audit()
    assert send()["error"]["code"] == code
    assert served.work() == work
    assert served.audit() == [*audit, refused(code, actor, attempt_id=attempt.id)]


# The attempt's own runner token


def test_a_live_runner_token_finishes_its_attempt(served):
    attempt = served.start()
    result = served.finish(attempt)["result"]
    gates = served.conn.execute("SELECT id, task_id, attempt_id, status FROM gates").fetchall()
    [(gate_id, *_)] = gates
    assert result == {"state": "waiting_gate", "gate_id": gate_id, "terminal_reason": "ok"}
    assert gates == [(gate_id, attempt.task_id, attempt.id, "open")]
    assert "refused" not in [action for _, _, _, action, _ in served.audit()]


def test_show_says_that_a_task_hit_the_turn_cap(served, short_tmp, capsys):
    attempt = served.start()
    capped = {"schema": 1, "source": "claude_stream", "complete": 1, "caps_hit": "turns"}
    response = served.finish(attempt, outcome="error", trajectory=capped, gate=None)
    assert response["result"] == {"state": "failed", "terminal_reason": "error"}

    argv = ["show", str(attempt.task_id), "--home", str(short_tmp)]
    assert main(argv, clock=served.clock) == 0

    lines = capsys.readouterr().out.splitlines()
    assert "  state: failed" in lines
    assert "  fail_reason: turn_cap" in lines
    assert not [line for line in lines if "fail_code" in line]


def test_a_repeated_finish_gets_the_stored_result(served):
    attempt = served.start()
    first = served.finish(attempt)
    assert served.store.identity_by_token_hash(_sha256(attempt.runner)).revoked_at == NOW
    work, audit = served.work(), served.audit()
    assert all(
        work[table]
        for table in ("gates", "scores", "grader_results", "evidence_files", "attempt_results")
    )

    assert "result" in first
    assert served.finish(attempt) == first

    assert served.work() == work
    assert served.audit() == audit


@pytest.mark.parametrize(
    "changes", [{"outcome": "error"}, {"outcome": "no-such"}, {"evidence": None}], ids=repr
)
def test_a_repeated_finish_that_differs_gets_the_stored_result_and_is_audited(served, changes):
    attempt = served.start()
    first = served.finish(attempt)
    work, audit = served.work(), served.audit()

    assert "result" in first
    assert served.finish(attempt, **changes) == first

    assert served.work() == work
    conflict = (NOW, attempt.task_id, f"worker:{attempt.id}", "finish_conflict", {"attempt": 1})
    assert served.audit() == [*audit, conflict]


@pytest.mark.parametrize("finished", [False, True], ids=["unfinished", "finished"])
@pytest.mark.parametrize(
    "changes",
    [
        {"idempotency_key": str(uuid.UUID(int=999))},
        {"idempotency_key": None},
        {"idempotency_key": 7},
        {"idempotency_key": "\ud800"},
        {"idempotency_key": str(uuid.UUID(int=999)), "outcome": "no-such"},
        {"idempotency_key": str(uuid.UUID(int=999)), "evidence": None},
    ],
    ids=["another-key", "null-key", "number-key", "surrogate-key", "bad-outcome", "no-evidence"],
)
def test_a_revoked_runner_token_without_a_stored_result_is_a_bad_one(served, finished, changes):
    attempt = served.start()
    if finished:
        assert "result" in served.finish(attempt)
    else:
        served.revoke(attempt)
    assert_refused(
        served,
        BAD_TOKEN,
        f"worker:{attempt.id}",
        attempt,
        lambda: served.finish(attempt, **changes),
    )


def test_a_revoked_runner_token_without_a_key_is_a_bad_one(served):
    attempt = served.start()
    served.revoke(attempt)
    params = attempt.params()
    del params["idempotency_key"]
    assert_refused(
        served,
        BAD_TOKEN,
        f"worker:{attempt.id}",
        attempt,
        lambda: served.call("worker.finish", attempt.runner, **params),
    )


# Every other token


def test_a_finish_with_an_unknown_token_is_refused(served):
    attempt = served.start()
    assert_refused(
        served, BAD_TOKEN, "user", attempt, lambda: served.finish(attempt, token="unknown")
    )


def test_a_finish_without_a_token_is_refused(served):
    attempt = served.start()
    assert_refused(
        served,
        FORBIDDEN_SCOPE,
        "user",
        attempt,
        lambda: served.call("worker.finish", **attempt.params()),
    )


@pytest.mark.parametrize("stored", [False, True], ids=["no-result", "stored-result"])
@pytest.mark.parametrize("revoked", [False, True], ids=["live", "revoked"])
def test_a_finish_with_another_attempts_runner_token_is_refused(served, revoked, stored):
    attempt, other = served.start(), served.start()
    if stored:
        assert "result" in served.finish(attempt)
    if revoked:
        served.revoke(other)
    assert_refused(
        served,
        FORBIDDEN_SCOPE,
        f"worker:{other.id}",
        attempt,
        lambda: served.finish(attempt, token=other.runner),
    )


@pytest.mark.parametrize("revoked", [False, True], ids=["live", "revoked"])
@pytest.mark.parametrize("own", [True, False], ids=["own", "other"])
def test_a_finish_with_a_bridge_token_is_refused(served, own, revoked):
    attempt, other = served.start(), served.start()
    owner = attempt if own else other
    if revoked:
        served.revoke(owner)
    assert_refused(
        served,
        FORBIDDEN_SCOPE,
        f"worker:{owner.id}",
        attempt,
        lambda: served.finish(attempt, token=owner.bridge),
    )


def test_a_finish_with_a_bridge_token_does_not_get_the_stored_result(served):
    attempt = served.start()
    assert "result" in served.finish(attempt)
    assert_refused(
        served,
        FORBIDDEN_SCOPE,
        f"worker:{attempt.id}",
        attempt,
        lambda: served.finish(attempt, token=attempt.bridge),
    )


# Other methods


def test_a_revoked_token_reaches_no_handler_but_that_of_the_finish(served):
    attempt = served.start()
    served.revoke(attempt)
    calls = []

    def recorder(method):
        def handle(params, identity):
            calls.append((method, identity.kind, identity.attempt_id, identity.revoked_at))
            return {}

        return handle

    methods = [*rpc.METHOD_SCOPES, "later.method"]  # and one that a later issue may add
    for method in methods:
        rpc.register(method, recorder(method), set(IdentityKind))
    codes = {
        (method, which): served.call(method, getattr(attempt, which), attempt_id=attempt.id)
        .get("error", {})
        .get("code")
        for method in methods
        for which in ("runner", "bridge")
    }

    assert calls == [("worker.finish", "worker", attempt.id, NOW)]
    expected = dict.fromkeys(codes, BAD_TOKEN)
    expected["worker.finish", "runner"] = None
    expected["worker.finish", "bridge"] = FORBIDDEN_SCOPE
    assert codes == expected


@pytest.mark.parametrize(
    ("method", "which"), [("worker.heartbeat", "runner"), ("worker.report_status", "bridge")]
)
def test_a_revoked_token_is_a_bad_one_on_the_other_worker_methods(served, method, which):
    attempt = served.start()
    served.revoke(attempt)
    work, audit = served.work(), served.audit()

    response = served.call(method, getattr(attempt, which), attempt_id=attempt.id, text="late")

    assert response["error"]["code"] == BAD_TOKEN
    assert served.work() == work
    row = refused(BAD_TOKEN, f"worker:{attempt.id}", method, attempt_id=attempt.id)
    assert served.audit() == [*audit, row]
    assert served.daemon.statuses == {}


# The attempt ID in the audit row


@pytest.mark.parametrize("attempt_id", [0, 2**63 - 1])
def test_an_attempt_id_that_could_be_one_is_audited(served, attempt_id):
    response = served.call("worker.finish", attempt_id=attempt_id)
    assert response["error"]["code"] == FORBIDDEN_SCOPE
    assert served.audit() == [refused(FORBIDDEN_SCOPE, attempt_id=attempt_id)]


@pytest.mark.parametrize(
    "attempt_id",
    [-1, 2**63, 10**2999, True, "7"],
    ids=["negative", "too-large", "3000-digits", "true", "string"],
)
def test_any_other_attempt_id_is_left_out_of_the_audit_row(served, attempt_id):
    response = served.call("worker.finish", attempt_id=attempt_id)
    assert response["error"]["code"] == FORBIDDEN_SCOPE
    assert served.audit() == [refused(FORBIDDEN_SCOPE)]


# The status texts


@pytest.fixture
def reporting(served):
    """Two running attempts that have each reported a status."""
    attempts = served.start(), served.start()
    for attempt in attempts:
        served.report(attempt, f"text-{attempt.id}")
    return attempts


def test_a_finish_drops_the_status_of_its_attempt_only(served, reporting):
    attempt, other = reporting
    assert served.daemon.statuses == {
        attempt.id: f"text-{attempt.id}",
        other.id: f"text-{other.id}",
    }
    assert "result" in served.finish(attempt)
    assert served.daemon.statuses == {other.id: f"text-{other.id}"}


def test_a_repeated_finish_drops_a_status_that_came_in_late(served, reporting):
    attempt, other = reporting
    assert "result" in served.finish(attempt)
    served.daemon.statuses[attempt.id] = "late"  # its call was let through before the revocation
    assert "result" in served.finish(attempt)
    assert served.daemon.statuses == {other.id: f"text-{other.id}"}


def test_the_statuses_of_every_ended_attempt_are_dropped(served, reporting):
    attempt, other = reporting
    served.daemon.drop_ended_statuses()
    assert served.daemon.statuses.keys() == {attempt.id, other.id}
    served.revoke(other)
    served.daemon.drop_ended_statuses()
    assert served.daemon.statuses.keys() == {attempt.id}
    served.revoke(attempt)
    served.daemon.drop_ended_statuses()
    assert served.daemon.statuses == {}


def _no_change(served, attempt):
    pass


def _revoke(served, attempt):
    served.revoke(attempt)


def _run_out(served, attempt):
    served.clock.advance(1500)


@pytest.mark.parametrize(
    ("before", "which", "changes", "code"),
    [
        (_no_change, "bridge", {}, FORBIDDEN_SCOPE),
        (_no_change, "runner", {"outcome": "no-such"}, INVALID_PARAMS),
        (_no_change, "runner", {"idempotency_key": 7}, INVALID_PARAMS),
        (_revoke, "runner", {}, BAD_TOKEN),
        (_run_out, "runner", {}, LEASE_LOST),
    ],
    ids=["bridge", "bad-outcome", "bad-key", "revoked", "lease-lost"],
)
def test_a_refused_finish_keeps_the_statuses(served, reporting, before, which, changes, code):
    attempt, _ = reporting
    before(served, attempt)
    statuses = dict(served.daemon.statuses)
    response = served.finish(attempt, token=getattr(attempt, which), **changes)
    assert response["error"]["code"] == code
    assert served.daemon.statuses == statuses


def test_a_finish_whose_transaction_fails_keeps_the_statuses(served, reporting, capsys):
    attempt, _ = reporting
    statuses, work = dict(served.daemon.statuses), served.work()
    served.conn.execute(
        "CREATE TRIGGER fail BEFORE INSERT ON attempt_results "
        "BEGIN SELECT RAISE(ABORT, 'injected'); END"
    )
    with pytest.raises(AssertionError, match="without an answer"):
        served.finish(attempt)
    assert "worker.finish failed: IntegrityError" in capsys.readouterr().err
    assert served.daemon.statuses == statuses
    assert served.work() == work

    served.conn.execute("DROP TRIGGER fail")
    assert "result" in served.finish(attempt)
    assert attempt.id not in served.daemon.statuses


# The daemon's own config, clock and connections


def test_a_failed_finish_is_requeued_with_the_delay_of_the_daemons_config(served):
    attempt = served.start()
    served.clock.advance(7)
    response = served.finish(attempt, outcome="error", gate=None)
    assert response["result"] == {"state": "queued", "terminal_reason": "error"}
    task = served.store.get_task(attempt.task_id)
    assert (task.state, task.not_before) == ("queued", NOW + 7 + 120)


def test_two_attempts_finish_over_two_connections(served):
    attempts = [served.start(), served.start()]
    with ThreadPoolExecutor(len(attempts)) as pool:
        responses = list(pool.map(served.finish, attempts))
    assert [response["result"]["state"] for response in responses] == ["waiting_gate"] * 2
    results = served.conn.execute("SELECT attempt_id, result_json FROM attempt_results").fetchall()
    assert {attempt_id: json.loads(result) for attempt_id, result in results} == {
        attempt.id: response["result"]
        for attempt, response in zip(attempts, responses, strict=True)
    }


def _sha256(token):
    return hashlib.sha256(token.encode()).hexdigest()
