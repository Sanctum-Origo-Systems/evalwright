"""Worker tokens: issue, resolve and revoke (SPEC.md#identities-and-scopes)."""

import base64
import hashlib
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Identity, IdentityKind, TaskLabel
from evalwright.daemon.identities import issue_tokens, issue_tokens_in, resolve, revoke_attempt
from evalwright.store import db
from evalwright.store.repo import SqliteStore, append_audit, revoke_identity_rows, transaction

ATTEMPT = 41
OTHER_ATTEMPT = 42


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "evalwright.db"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(1000)


@pytest.fixture
def conn(path: Path) -> Iterator[sqlite3.Connection]:
    connection = db.connect(path)
    try:
        db.migrate(connection)
        yield connection
    finally:
        connection.close()


@pytest.fixture
def store(conn: sqlite3.Connection, clock: FakeClock) -> SqliteStore:
    return SqliteStore(conn, clock)


@pytest.fixture
def tasks(conn: sqlite3.Connection, store: SqliteStore) -> dict[int, int]:
    """The task of each attempt: two tasks with one attempt each. Adds one audit row too."""
    ids = {}
    for attempt_id in (ATTEMPT, OTHER_ATTEMPT):
        ids[attempt_id] = store.insert_task(
            owner="user",
            class_="research",
            template="research",
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=TaskLabel.PRIVATE,
        )
        with transaction(conn):
            conn.execute(
                "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, "
                "state, started_at, evidence_dir) "
                "VALUES (?, ?, ?, 1, 'fake', 'fake', '1.0.0', 'running', 0, 'e')",
                (attempt_id, f"uid-{attempt_id}", ids[attempt_id]),
            )
    with transaction(conn):
        append_audit(conn, at=0, task_id=None, actor="core", action="queued", meta={})
    return ids


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _rows(conn: sqlite3.Connection, table: str) -> list[tuple]:
    return conn.execute(f"SELECT * FROM {table}").fetchall()


def test_issue_tokens_adds_a_row_with_the_hash_of_each_token(conn, store, tasks, clock):
    issue_tokens(store, tasks[OTHER_ATTEMPT], OTHER_ATTEMPT, clock)
    before = _rows(conn, "identities")
    clock.advance(60)

    runner, bridge = issue_tokens(store, tasks[ATTEMPT], ATTEMPT, clock)

    new = [Identity(*row) for row in _rows(conn, "identities") if row not in before]
    assert len(new) == 2
    assert {identity.kind: identity.token_hash for identity in new} == {
        "worker": _sha256(runner),
        "worker_bridge": _sha256(bridge),
    }
    for identity in new:
        assert (identity.task_id, identity.attempt_id) == (tasks[ATTEMPT], ATTEMPT)
        assert (identity.created_at, identity.revoked_at) == (1060, None)
        assert (identity.public_key, identity.key_id) == (None, None)


def test_the_tokens_are_different_and_hold_32_bytes_each(store, tasks, clock):
    runner, bridge = issue_tokens(store, tasks[ATTEMPT], ATTEMPT, clock)
    assert runner != bridge
    for token in (runner, bridge):
        assert re.fullmatch(r"[A-Za-z0-9_-]+", token)
        assert len(base64.urlsafe_b64decode(token + "=")) == 32


def test_the_rng_determines_the_tokens(store, tasks, clock):
    values = [b"\xff" * 32, b"\xfb" * 32]  # in standard base64 these hold "/" and "+"
    sizes = []

    def rng(size: int) -> bytes:
        sizes.append(size)
        return values[len(sizes) - 1]

    tokens = issue_tokens(store, tasks[ATTEMPT], ATTEMPT, clock, rng=rng)

    assert sizes == [32, 32]
    assert all(re.fullmatch(r"[A-Za-z0-9_-]+", token) for token in tokens)
    assert [base64.urlsafe_b64decode(token + "=") for token in tokens] == values


def test_issue_tokens_in_stores_what_issue_tokens_does(conn, store, tasks, clock):
    def rng_from(first: int):
        values = iter([bytes([first]) * 32, bytes([first + 1]) * 32])
        return lambda size: next(values)

    expected = issue_tokens(store, tasks[ATTEMPT], ATTEMPT, clock, rng=rng_from(1))
    issued = [resolve(store, token) for token in expected]
    conn.execute("DELETE FROM identities")
    conn.commit()

    with transaction(conn):
        tokens = issue_tokens_in(conn, tasks[ATTEMPT], ATTEMPT, at=1000, rng=rng_from(1))

    assert tokens == expected
    assert [resolve(store, token) for token in tokens] == issued


def test_tokens_issued_and_revoked_in_a_transaction_are_undone_with_it(conn, store, tasks, clock):
    old = issue_tokens(store, tasks[ATTEMPT], ATTEMPT, clock)
    before = _rows(conn, "identities")

    with pytest.raises(LookupError, match="at the end"), transaction(conn):
        new = issue_tokens_in(conn, tasks[OTHER_ATTEMPT], OTHER_ATTEMPT, at=1060)
        revoke_identity_rows(conn, ATTEMPT, at=1060)
        assert [resolve(store, token).created_at for token in new] == [1060, 1060]
        assert [resolve(store, token).revoked_at for token in old] == [1060, 1060]
        raise LookupError("at the end")

    assert _rows(conn, "identities") == before


def test_issue_tokens_in_needs_an_open_transaction(conn, tasks):
    with pytest.raises(RuntimeError, match="no open transaction"):
        issue_tokens_in(conn, tasks[ATTEMPT], ATTEMPT, at=1000)
    assert not conn.in_transaction
    assert _rows(conn, "identities") == []


def test_no_plain_token_reaches_the_disk(path, store, tasks, clock):
    tokens = issue_tokens(store, tasks[ATTEMPT], ATTEMPT, clock)
    # Read while the connection is open: closing it would remove the -wal file.
    wal = path.with_name(path.name + "-wal")
    stored = path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")
    for token in tokens:
        assert _sha256(token).encode() in stored  # so the new rows are in what is searched
        assert token.encode() not in stored


def test_no_token_is_the_unsigned_user_and_adds_no_row(conn, store, tasks):
    user = resolve(store, None)
    assert user.kind is IdentityKind.USER
    assert (user.task_id, user.attempt_id, user.public_key) == (None, None, None)
    assert (user.token_hash, user.revoked_at) == (None, None)
    assert _rows(conn, "identities") == []


def test_each_token_resolves_to_its_own_identity(store, tasks, clock):
    issued = {id_: issue_tokens(store, tasks[id_], id_, clock) for id_ in tasks}
    for attempt_id, tokens in issued.items():
        kinds = (IdentityKind.WORKER, IdentityKind.WORKER_BRIDGE)
        for token, kind in zip(tokens, kinds, strict=True):
            identity = resolve(store, token)
            assert identity.kind is kind
            assert (identity.task_id, identity.attempt_id) == (tasks[attempt_id], attempt_id)
            assert identity.revoked_at is None


def test_any_other_string_is_a_bad_token_and_writes_nothing(conn, store, tasks, clock):
    runner, bridge = issue_tokens(store, tasks[ATTEMPT], ATTEMPT, clock)
    identities, audit = _rows(conn, "identities"), _rows(conn, "audit")
    # A JSON request can hold "\ud800", which has no UTF-8 encoding.
    for string in ("unknown", "", _sha256(runner), _sha256(bridge), "\ud800"):
        with pytest.raises(EvalwrightError) as caught:
            resolve(store, string)
        assert caught.value.code is ErrorCode.BAD_TOKEN
    assert _rows(conn, "identities") == identities
    assert len(audit) == 1
    assert _rows(conn, "audit") == audit


@pytest.mark.parametrize("token", [5, 0, True, False, 1.5, ["x"], [], {"a": 1}, {}])
def test_a_token_that_is_not_a_string_is_a_bad_token(store, token):
    with pytest.raises(EvalwrightError) as caught:
        resolve(store, token)
    assert caught.value.code is ErrorCode.BAD_TOKEN


def test_a_token_whose_row_has_an_unknown_kind_is_a_bad_token(conn, store, tasks, clock):
    runner, bridge = issue_tokens(store, tasks[ATTEMPT], ATTEMPT, clock)
    conn.execute("PRAGMA ignore_check_constraints = ON")
    with transaction(conn):
        conn.execute("UPDATE identities SET kind = 'ghost' WHERE kind = 'worker'")
    with pytest.raises(EvalwrightError) as caught:
        resolve(store, runner)
    assert caught.value.code is ErrorCode.BAD_TOKEN
    assert resolve(store, bridge).kind is IdentityKind.WORKER_BRIDGE


def test_a_database_error_is_not_a_bad_token(conn, store, tasks, clock):
    runner, _ = issue_tokens(store, tasks[ATTEMPT], ATTEMPT, clock)
    conn.execute("DROP TABLE identities")
    with pytest.raises(sqlite3.OperationalError):
        resolve(store, runner)


def test_a_row_with_another_hash_is_a_bad_token(store, tasks, clock, monkeypatch):
    """``resolve`` compares the hashes itself, whatever row the store's lookup returns."""
    runner, bridge = issue_tokens(store, tasks[ATTEMPT], ATTEMPT, clock)
    wrong = resolve(store, bridge)
    monkeypatch.setattr(store, "identity_by_token_hash", lambda token_hash: wrong)
    with pytest.raises(EvalwrightError) as caught:
        resolve(store, runner)
    assert caught.value.code is ErrorCode.BAD_TOKEN


def test_revoked_tokens_still_resolve_and_other_attempts_are_untouched(store, tasks, clock):
    tokens = issue_tokens(store, tasks[ATTEMPT], ATTEMPT, clock)
    others = issue_tokens(store, tasks[OTHER_ATTEMPT], OTHER_ATTEMPT, clock)
    before = [resolve(store, token) for token in tokens]
    others_before = [resolve(store, token) for token in others]
    clock.advance(60)

    revoke_attempt(store, ATTEMPT, clock)

    # Everything but revoked_at is as it was, token_hash included.
    assert [resolve(store, t) for t in tokens] == [replace(i, revoked_at=1060) for i in before]
    assert [resolve(store, t) for t in others] == others_before
    assert [identity.revoked_at for identity in others_before] == [None, None]
