"""The replay, token and lease checks of ``finalize()``, and token revocation (SPEC.md#finalize)."""

import copy
import hashlib
import json
import uuid
from contextlib import closing

import pytest

from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel
from evalwright.daemon import finalize_guards
from evalwright.daemon.finalize_guards import (
    check_finish,
    check_finish_in,
    request_sha256,
    revoke_finished_attempts,
    revoke_tokens,
)
from evalwright.daemon.identities import issue_tokens, resolve
from evalwright.daemon.leases import FakeSpawner, Leases
from evalwright.store import db
from evalwright.store.repo import SqliteStore, revoke_identity_rows, transaction

NOW = 5000
ISSUED = 100
TTL = 1500
ATTEMPT, NEWER, OTHER = 41, 42, 43
KEY = str(uuid.UUID(int=1))
OTHER_KEY = str(uuid.UUID(int=2))
RESULT = {"state": "waiting_gate", "gate_id": 7, "terminal_reason": "ok"}


class World:
    """A database with one task, and what the tests put in it."""

    def __init__(self, conn):
        self.conn = conn
        self.clock = FakeClock(NOW)
        self.store = SqliteStore(conn, self.clock)
        self.task_id = self.add_task()
        self.runner_tokens = {}

    def through(self, conn):
        """The same world, read and written through another connection."""
        other = copy.copy(self)
        other.conn = conn
        other.store = SqliteStore(conn, self.clock)
        return other

    def add_task(self):
        return self.store.insert_task(
            owner="user",
            class_="research",
            template="research",
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=TaskLabel.PRIVATE,
        )

    def write(self, sql, *values):
        with transaction(self.conn):
            self.conn.execute(sql, values)

    def add_attempt(self, attempt_id, *, task_id=None, n=1, reason=None):
        """An attempt with two live tokens and no lease, ended if it has a terminal reason."""
        task_id = task_id or self.task_id
        self.write(
            "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, terminal_reason, evidence_dir) "
            "VALUES (?, ?, ?, ?, 'fake', 'fake', '1', ?, 0, ?, 'e')",
            *(attempt_id, f"uid-{attempt_id}", task_id, n, reason or "running", reason),
        )
        self.runner_tokens[attempt_id], _ = issue_tokens(
            self.store, task_id, attempt_id, FakeClock(ISSUED)
        )

    def add_lease(self, attempt_id, *, expires_at=NOW + TTL, stop_started_at=None):
        self.write(
            "INSERT INTO leases (attempt_id, task_id, holder_pid, holder_started_at, "
            "stop_started_at, expires_at, heartbeat_at) "
            "SELECT id, task_id, 1001, 7, ?, ?, 0 FROM attempts WHERE id = ?",
            *(stop_started_at, expires_at, attempt_id),
        )

    def store_result(self, params):
        # Hashed here and not by the module, so that both must agree on the canonical form.
        payload = {name: value for name, value in params.items() if name != "auth"}
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.write(
            "INSERT INTO attempt_results (attempt_id, idempotency_key, request_sha256, "
            "result_json, at) VALUES (?, ?, ?, ?, 0)",
            params["attempt_id"],
            params["idempotency_key"],
            hashlib.sha256(text.encode()).hexdigest(),
            json.dumps(RESULT),
        )

    def revoke(self, attempt_id):
        with transaction(self.conn):
            revoke_identity_rows(self.conn, attempt_id, at=ISSUED + 1)

    def finish(self, params):
        """Call the guard as ``rpc.py`` would, with the attempt's runner token."""
        identity = resolve(self.store, self.runner_tokens[params["attempt_id"]])
        try:
            return check_finish(self.conn, self.clock, identity, params)
        finally:
            assert not self.conn.in_transaction

    def refused(self, params):
        """The code the guard refuses with. Checks that it changes no table."""
        before = self.snapshot()
        with pytest.raises(EvalwrightError) as caught:
            self.finish(params)
        assert self.snapshot() == before
        return caught.value.code

    def snapshot(self):
        """Every row of every table."""
        tables = self.conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()
        return {
            table: self.conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for (table,) in tables
        }

    def revoked_at(self, attempt_id):
        """The ``revoked_at`` of each of the attempt's tokens, by kind."""
        return dict(
            self.conn.execute(
                "SELECT kind, revoked_at FROM identities WHERE attempt_id = ?", (attempt_id,)
            ).fetchall()
        )

    def token_hashes(self):
        return self.conn.execute("SELECT id, token_hash FROM identities ORDER BY id").fetchall()


LIVE = {"worker": None, "worker_bridge": None}


def revoked(at):
    return {"worker": at, "worker_bridge": at}


def finish_params(**changes):
    params = {
        "attempt_id": ATTEMPT,
        "idempotency_key": KEY,
        "auth": {"token": "the-original"},
        "outcome": "ok",
        "error_code": None,
        "usage": {"num_turns": 6, "cost_usd": 0.41},
        "grades": [{"grader": "anchors_valid", "passed": True, "detail": "4 of 4 – fine"}],
    }
    return params | changes


@pytest.fixture
def world(tmp_path):
    with closing(db.connect(tmp_path / "evalwright.db")) as conn:
        db.migrate(conn)
        yield World(conn)


@pytest.fixture
def finished(world):
    """A world where ``ATTEMPT`` has a stored result, no lease and tokens not yet revoked."""
    world.add_attempt(ATTEMPT, n=2, reason="ok")
    world.store_result(finish_params())
    return world


# Replay


def test_a_replay_with_a_revoked_token_returns_the_stored_result(finished):
    finished.revoke(ATTEMPT)
    before = finished.snapshot()
    assert finished.finish(finish_params()) == RESULT
    assert finished.snapshot() == before


def test_a_replay_with_a_live_token_and_no_lease_returns_the_stored_result(finished):
    before = finished.snapshot()
    assert finished.finish(finish_params()) == RESULT
    assert finished.snapshot() == before


@pytest.mark.parametrize("auth", [{"token": "another"}, {}])
def test_a_replay_that_differs_only_in_auth_is_no_conflict(finished, auth):
    before = finished.snapshot()
    assert finished.finish(finish_params(auth=auth)) == RESULT
    assert finished.snapshot() == before


def nested(depth):
    value = []
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize(
    "changes",
    [
        {"outcome": "error"},
        {"usage": {"num_turns": 7, "cost_usd": 0.41}},
        # No canonical form, though a JSON request can hold all three.
        {"error_code": "\ud800"},
        {"usage": {"cost_usd": float("inf")}},
        {"usage": nested(200_000)},
    ],
    ids=["field", "nested-field", "surrogate", "infinity", "too-deep"],
)
@pytest.mark.parametrize("token", ["live", "revoked"])
def test_a_replay_with_another_payload_is_audited_once(finished, changes, token):
    if token == "revoked":
        finished.revoke(ATTEMPT)
    before = finished.snapshot()

    assert finished.finish(finish_params(**changes)) == RESULT

    after = finished.snapshot()
    *earlier, event = after.pop("audit")
    assert earlier == before.pop("audit")
    assert after == before
    _, at, task_id, actor, action, meta, *_ = event
    assert (at, task_id, actor, action) == (NOW, finished.task_id, "worker:41", "finish_conflict")
    assert json.loads(meta) == {"attempt": 2}


def test_the_request_hash_ignores_auth_and_key_order_only():
    params = finish_params()
    reordered = dict(reversed(params.items()))
    del reordered["auth"]
    assert request_sha256(reordered) == request_sha256(params)
    assert request_sha256(finish_params(outcome="error")) != request_sha256(params)
    assert "auth" in params


# Token and lease


def test_a_revoked_token_without_a_stored_result_is_refused(world):
    world.add_attempt(ATTEMPT)
    world.add_lease(ATTEMPT)
    world.revoke(ATTEMPT)
    assert world.refused(finish_params()) is ErrorCode.BAD_TOKEN


def test_a_revoked_token_with_another_key_is_refused(finished):
    finished.revoke(ATTEMPT)
    assert finished.refused(finish_params(idempotency_key=OTHER_KEY)) is ErrorCode.BAD_TOKEN


def test_a_token_revoked_after_it_was_looked_up_is_refused(world):
    world.add_attempt(ATTEMPT)
    world.add_lease(ATTEMPT)
    identity = resolve(world.store, world.runner_tokens[ATTEMPT])
    world.revoke(ATTEMPT)
    with pytest.raises(EvalwrightError) as caught:
        check_finish(world.conn, world.clock, identity, finish_params())
    assert caught.value.code is ErrorCode.BAD_TOKEN


def test_a_live_token_without_a_lease_is_refused(world):
    world.add_attempt(ATTEMPT)
    assert world.refused(finish_params()) is ErrorCode.LEASE_LOST


def test_a_live_token_with_another_key_and_no_lease_is_refused(finished):
    assert finished.refused(finish_params(idempotency_key=OTHER_KEY)) is ErrorCode.LEASE_LOST


@pytest.mark.parametrize(
    "lease",
    [{"expires_at": NOW}, {"stop_started_at": NOW - 1}],
    ids=["expired", "being-stopped"],
)
def test_a_lease_that_a_heartbeat_could_not_extend_is_lost(world, lease):
    world.add_attempt(ATTEMPT)
    world.add_lease(ATTEMPT, **lease)
    assert world.refused(finish_params()) is ErrorCode.LEASE_LOST


@pytest.mark.parametrize("token", ["live", "revoked"])
def test_a_late_finish_from_a_replaced_worker_is_refused(world, token):
    world.add_attempt(ATTEMPT, reason="worker_lost")
    world.add_attempt(NEWER, n=2)
    world.add_lease(NEWER)
    if token == "revoked":
        world.revoke(ATTEMPT)
    # ``refused`` compares every table, so the newer attempt, its lease and tokens are unchanged.
    expected = ErrorCode.BAD_TOKEN if token == "revoked" else ErrorCode.LEASE_LOST
    assert world.refused(finish_params()) is expected
    assert world.finish(finish_params(attempt_id=NEWER)) is None


@pytest.mark.parametrize("expires_at", [NOW + 1, NOW + TTL])
def test_a_live_token_with_its_lease_passes(world, expires_at):
    world.add_attempt(ATTEMPT)
    world.add_lease(ATTEMPT, expires_at=expires_at)
    before = world.snapshot()
    assert world.finish(finish_params()) is None
    assert world.snapshot() == before


def test_another_attempts_result_under_the_same_key_is_not_a_replay(finished):
    finished.add_attempt(NEWER, n=3)
    finished.add_lease(NEWER)
    assert finished.finish(finish_params(attempt_id=NEWER)) is None


# A key that SQLite can't take as a value

SURROGATE_KEY = "\ud800"


def test_a_surrogate_key_with_a_revoked_token_is_refused(finished):
    finished.add_lease(ATTEMPT)
    finished.revoke(ATTEMPT)
    assert finished.refused(finish_params(idempotency_key=SURROGATE_KEY)) is ErrorCode.BAD_TOKEN


def test_a_surrogate_key_without_a_lease_is_refused(finished):
    assert finished.refused(finish_params(idempotency_key=SURROGATE_KEY)) is ErrorCode.LEASE_LOST


def test_a_surrogate_key_with_a_live_token_and_its_lease_passes(world):
    world.add_attempt(ATTEMPT)
    world.add_lease(ATTEMPT)
    before = world.snapshot()
    assert world.finish(finish_params(idempotency_key=SURROGATE_KEY)) is None
    assert world.snapshot() == before


# The second check, in the caller's transaction


@pytest.fixture
def checked(world):
    """A world where ``check_finish`` has just let ``ATTEMPT`` finish."""
    world.add_attempt(ATTEMPT)
    world.add_lease(ATTEMPT)
    assert world.finish(finish_params()) is None
    return world


@pytest.fixture
def other(checked, tmp_path):
    """``checked`` through a second connection to its database."""
    with closing(db.connect(tmp_path / "evalwright.db")) as conn:
        yield checked.through(conn)


def finish_elsewhere(other):
    """Leave what another copy of the same finish does if it commits first."""
    other.store_result(finish_params())
    other.write("DELETE FROM leases WHERE attempt_id = ?", ATTEMPT)


def test_an_attempt_that_expired_since_the_first_check_is_refused(checked, other, tmp_path):
    identity = resolve(checked.store, checked.runner_tokens[ATTEMPT])
    checked.clock.advance(TTL)
    now = checked.clock.now()
    spawner = FakeSpawner(checked.clock)
    spawner.processes[1001] = 7  # the runner is alive, so the lease stays while it is stopped
    Leases(other.conn, checked.clock, load(tmp_path)).expire(now, spawner)
    before = other.snapshot()
    assert [row[4] for row in before["audit"]].count("attempt_ended") == 1

    with pytest.raises(EvalwrightError) as caught, transaction(checked.conn):
        check_finish_in(checked.conn, identity, finish_params(), at=now)

    assert caught.value.code is ErrorCode.BAD_TOKEN
    assert not checked.conn.in_transaction
    assert other.snapshot() == before


def test_an_attempt_finished_since_the_first_check_is_a_replay(checked, other):
    identity = resolve(checked.store, checked.runner_tokens[ATTEMPT])
    finish_elsewhere(other)
    before = other.snapshot()
    with transaction(checked.conn):
        assert check_finish_in(checked.conn, identity, finish_params(), at=NOW + 1) == RESULT
    assert other.snapshot() == before


def test_a_conflict_found_by_the_second_check_is_audited_in_the_callers_transaction(checked, other):
    identity = resolve(checked.store, checked.runner_tokens[ATTEMPT])
    finish_elsewhere(other)
    before = other.snapshot()
    params = finish_params(outcome="error")
    with transaction(checked.conn):
        assert check_finish_in(checked.conn, identity, params, at=NOW + 1) == RESULT
        assert other.snapshot() == before  # not committed yet

    after = other.snapshot()
    *earlier, event = after.pop("audit")
    assert earlier == before.pop("audit")
    assert after == before
    _, at, task_id, actor, action, meta, *_ = event
    assert (at, task_id, actor) == (NOW + 1, checked.task_id, "worker:41")
    assert action == "finish_conflict"
    assert json.loads(meta) == {"attempt": 1}


def test_the_second_check_needs_an_open_transaction(checked):
    identity = resolve(checked.store, checked.runner_tokens[ATTEMPT])
    before = checked.snapshot()
    with pytest.raises(RuntimeError, match="no open transaction"):
        check_finish_in(checked.conn, identity, finish_params(), at=NOW)
    assert not checked.conn.in_transaction
    assert checked.snapshot() == before


# Revocation


def test_both_tokens_of_the_attempt_are_revoked_and_keep_their_hash(world):
    world.add_attempt(ATTEMPT, reason="ok")
    world.add_attempt(OTHER, task_id=world.add_task())
    hashes = world.token_hashes()

    revoke_tokens(world.conn, world.clock, ATTEMPT)

    assert not world.conn.in_transaction
    assert world.revoked_at(ATTEMPT) == revoked(NOW)
    assert world.revoked_at(OTHER) == LIVE
    assert world.token_hashes() == hashes
    assert all(token_hash for _, token_hash in hashes)


@pytest.fixture
def crashed(world):
    """Two finished attempts whose tokens are still live, and a running one."""
    world.add_attempt(ATTEMPT, reason="error")
    world.add_attempt(NEWER, n=2, reason="ok")
    world.add_attempt(OTHER, task_id=world.add_task())
    return world


def test_startup_revokes_the_tokens_of_finished_attempts_only(crashed):
    hashes = crashed.token_hashes()
    revoke_finished_attempts(crashed.conn, crashed.clock)
    assert not crashed.conn.in_transaction
    assert crashed.revoked_at(ATTEMPT) == crashed.revoked_at(NEWER) == revoked(NOW)
    assert crashed.revoked_at(OTHER) == LIVE
    assert crashed.token_hashes() == hashes


def test_a_second_startup_changes_nothing(crashed):
    revoke_finished_attempts(crashed.conn, crashed.clock)
    before = crashed.snapshot()
    crashed.clock.advance(60)
    revoke_finished_attempts(crashed.conn, crashed.clock)
    assert crashed.snapshot() == before


def test_startup_revokes_a_bridge_token_left_live_on_its_own(crashed):
    crashed.write(
        "UPDATE identities SET revoked_at = 200 WHERE attempt_id = ? AND kind = 'worker'", ATTEMPT
    )
    revoke_finished_attempts(crashed.conn, crashed.clock)
    assert crashed.revoked_at(ATTEMPT) == {"worker": 200, "worker_bridge": NOW}


def test_a_failure_part_way_through_startup_revokes_nothing(crashed, monkeypatch):
    calls = []

    def fail_at_the_second(conn, attempt_id, *, at):
        calls.append(attempt_id)
        if len(calls) == 2:
            raise OSError("injected")
        revoke_identity_rows(conn, attempt_id, at=at)

    monkeypatch.setattr(finalize_guards, "revoke_identity_rows", fail_at_the_second)
    with pytest.raises(OSError, match="injected"):
        revoke_finished_attempts(crashed.conn, crashed.clock)
    assert calls == [ATTEMPT, NEWER]
    assert not crashed.conn.in_transaction
    assert crashed.revoked_at(ATTEMPT) == crashed.revoked_at(NEWER) == LIVE


def test_both_functions_revoke_through_the_store(crashed, monkeypatch):
    calls = []

    def record(conn, attempt_id, *, at):
        assert conn is crashed.conn
        assert conn.in_transaction
        calls.append((attempt_id, at))

    monkeypatch.setattr(finalize_guards, "revoke_identity_rows", record)
    before = crashed.snapshot()
    revoke_tokens(crashed.conn, crashed.clock, OTHER)
    assert calls == [(OTHER, NOW)]
    revoke_finished_attempts(crashed.conn, crashed.clock)
    assert calls[1:] == [(ATTEMPT, NOW), (NEWER, NOW)]
    assert crashed.snapshot() == before
