"""``SqliteStore`` keeps tasks and a gapless, hash-chained audit log.

What it shares with ``FakeStore`` is in ``tests/contracts/test_store_contract.py``.
"""

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.states import TRANSITIONS
from evalwright.core.types import (
    TERMINAL_STATES,
    AuditEvent,
    IdentityKind,
    Task,
    TaskLabel,
    TaskState,
)
from evalwright.store import db
from evalwright.store.repo import (
    AUDIT_ACTIONS,
    SqliteStore,
    add_worker_identity_rows,
    append_audit,
    apply_transition,
    insert_task_row,
    revoke_identity_rows,
    transaction,
)

SPEC = Path(__file__).resolve().parents[2] / "SPEC.md"
UNKNOWN_TASK = 99


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "evalwright.db"


@pytest.fixture
def conn(path: Path) -> Iterator[sqlite3.Connection]:
    """A connection to a new, migrated database file."""
    connection = db.connect(path)
    try:
        db.migrate(connection)
        yield connection
    finally:
        connection.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(1000)


@pytest.fixture
def store(conn: sqlite3.Connection, clock: FakeClock) -> SqliteStore:
    return SqliteStore(conn, clock)


def _insert(store: SqliteStore, **values: object) -> int:
    """Add a task with the required values filled in."""
    required = {
        "owner": "user",
        "class_": "research",
        "template": "research",
        "spec_path": "tasks/1/spec.md",
        "spec_sha256": "a" * 64,
        "label": TaskLabel.PRIVATE,
    }
    return store.insert_task(**(required | values))


def _start_preflight(
    store: SqliteStore, task_id: int, action: str = "preflight_started", meta: dict | None = None
) -> None:
    store.transition(
        task_id,
        TaskState.QUEUED,
        TaskState.PREFLIGHT,
        actor="core",
        action=action,
        meta=meta or {},
    )


def _reset_preflight(store: SqliteStore, task_id: int) -> None:
    store.transition(
        task_id,
        TaskState.PREFLIGHT,
        TaskState.QUEUED,
        actor="core",
        action="preflight_reset",
        meta={},
    )


def _events(conn: sqlite3.Connection) -> list[AuditEvent]:
    return [AuditEvent(*row) for row in conn.execute("SELECT * FROM audit ORDER BY seq")]


def test_get_task_returns_what_insert_task_stored(conn, store):
    conn.execute(
        "INSERT INTO eval_runs (id, mode, suite, k, endpoint, harness_version, started_at) "
        "VALUES (3, 'replay', 'mvp-v1', 1, 'fake', '1.0.0', 0)"
    )
    conn.commit()
    task_id = store.insert_task(
        owner="user",
        class_="mr_review",
        template="mr",
        source="https://git.example/demo/app/pull/1",
        source_key="git.example/demo/app/1",
        spec_path="tasks/1/spec.md",
        spec_sha256="b" * 64,
        label=TaskLabel.WORK_CONFIDENTIAL,
        eval_run_id=3,
    )
    task = store.get_task(task_id)
    assert type(task_id) is int
    assert task == Task(
        id=task_id,
        owner="user",
        class_="mr_review",
        template="mr",
        source="https://git.example/demo/app/pull/1",
        source_key="git.example/demo/app/1",
        spec_path="tasks/1/spec.md",
        spec_sha256="b" * 64,
        label=TaskLabel.WORK_CONFIDENTIAL,
        state=TaskState.QUEUED,
        eval_run_id=3,
        not_before=0,
        attempts=0,
        pinned=0,
        fail_code=None,
        fail_reason=None,
        created_at=1000,
        finished_at=None,
        purged_at=None,
    )
    # A StrEnum equals its plain string, so the comparison above doesn't cover the types.
    assert (type(task.label), type(task.state)) == (TaskLabel, TaskState)


def test_get_task_refuses_an_unknown_id(store):
    _insert(store)
    with pytest.raises(EvalwrightError) as raised:
        store.get_task(UNKNOWN_TASK)
    assert raised.value.code is ErrorCode.NOT_FOUND


def test_a_transition_commits_the_state_and_one_audit_row(conn, store, clock, path):
    task_id = _insert(store)
    clock.advance(60)
    _start_preflight(store, task_id, meta={"b": "é", "a": 1})

    other = db.connect(path)  # committed, so another connection sees it
    try:
        assert SqliteStore(other, clock).get_task(task_id).state is TaskState.PREFLIGHT
        [event] = _events(other)
    finally:
        other.close()
    assert (event.task_id, event.actor, event.action) == (task_id, "core", "preflight_started")
    assert event.meta == '{"a":1,"b":"é"}'
    assert event.at == clock.now() == 1060


@pytest.mark.parametrize("missing", [False, True], ids=["wrong-expected", "unknown-task"])
def test_a_refused_transition_writes_nothing(conn, store, missing):
    task_id = _insert(store)
    _start_preflight(store, task_id)
    before = store.get_task(task_id), _events(conn)

    with pytest.raises(EvalwrightError) as raised:
        _start_preflight(store, UNKNOWN_TASK if missing else task_id)

    assert raised.value.code is ErrorCode.INVALID_STATE
    assert (store.get_task(task_id), _events(conn)) == before
    assert not conn.in_transaction


def test_an_unlisted_action_is_rolled_back_and_leaves_no_gap(conn, store):
    task_id = _insert(store)
    _start_preflight(store, task_id)
    _reset_preflight(store, task_id)
    before = store.get_task(task_id), _events(conn)

    with pytest.raises(ValueError, match="not an audit action: 'made_up'"):
        _start_preflight(store, task_id, action="made_up")

    assert (store.get_task(task_id), _events(conn)) == before
    assert not conn.in_transaction
    _start_preflight(store, task_id)
    assert [event.seq for event in _events(conn)] == [1, 2, 3]


def test_the_actions_are_the_specs_closed_list():
    [listed] = re.findall(
        r"^Audit actions, a closed list (.*?)\. The hash chain",
        SPEC.read_text(encoding="utf-8"),
        re.M | re.S,
    )
    # The notes in parentheses name things that aren't actions.
    assert set(re.findall(r"`(\w+)`", re.sub(r"\([^)]*\)", "", listed))) == AUDIT_ACTIONS


def test_three_transitions_make_a_chain(conn, store):
    task_id = _insert(store)
    _start_preflight(store, task_id)
    _reset_preflight(store, task_id)
    _start_preflight(store, task_id)
    first, second, third = _events(conn)
    assert (first.seq, second.seq, third.seq) == (1, 2, 3)
    assert first.prev_hash == "0" * 64
    assert (second.prev_hash, third.prev_hash) == (first.hash, second.hash)


def test_two_connections_extend_one_chain(conn, store, clock, path):
    task_id = _insert(store)
    other = db.connect(path)
    try:
        _start_preflight(store, task_id)
        _reset_preflight(SqliteStore(other, clock), task_id)
        _start_preflight(store, task_id)
    finally:
        other.close()
    first, second, third = _events(conn)
    assert (first.seq, second.seq, third.seq) == (1, 2, 3)
    assert (second.prev_hash, third.prev_hash) == (first.hash, second.hash)


def test_every_hash_can_be_recomputed_from_the_stored_rows(conn, store):
    task_id = _insert(store)
    _start_preflight(store, task_id, meta={"note": "prüfung ✓", "a": [1, None]})
    with transaction(conn):
        seq = append_audit(
            conn, at=2000, task_id=None, actor="user", action="refused", meta={"method": "é"}
        )
    _reset_preflight(store, task_id)
    assert seq == 2

    columns = ("seq", "at", "task_id", "actor", "action", "meta", "prev_hash")
    rows = conn.execute(f"SELECT {', '.join(columns)}, hash FROM audit ORDER BY seq").fetchall()
    assert [row[2] for row in rows] == [task_id, None, task_id]
    for *values, stored in rows:
        row = dict(zip(columns, values, strict=True))
        text = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        prev_hash = row["prev_hash"].encode("utf-8")
        assert stored == hashlib.sha256(prev_hash + text.encode("utf-8")).hexdigest()


def test_a_large_spec_stays_out_of_the_database(conn, store, tmp_path):
    spec = tmp_path / "spec.md"
    spec.write_bytes(b"fictitious spec\n" * 65536)
    assert spec.stat().st_size == 1024 * 1024
    digest = hashlib.sha256(spec.read_bytes()).hexdigest()

    task_id = _insert(store, spec_path="tasks/1/spec.md", spec_sha256=digest)

    task = store.get_task(task_id)
    assert (task.spec_path, task.spec_sha256) == ("tasks/1/spec.md", digest)
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    assert max(len(str(value).encode("utf-8")) for value in row) <= 1024


def _apply(conn: sqlite3.Connection, task_id: int, **values: object) -> None:
    """``apply_transition`` from ``queued`` to ``preflight``, unless ``values`` say otherwise."""
    move = {
        "at": 2000,
        "expected": TaskState.QUEUED,
        "new": TaskState.PREFLIGHT,
        "actor": "core",
        "action": "preflight_started",
        "meta": {},
    }
    apply_transition(conn, task_id=task_id, **(move | values))


def _fail_preflight(conn: sqlite3.Connection, task_id: int) -> None:
    _apply(
        conn,
        task_id,
        at=2001,
        expected=TaskState.PREFLIGHT,
        new=TaskState.FAILED,
        action="preflight_failed",
    )


def _insert_row(conn: sqlite3.Connection) -> int:
    return insert_task_row(
        conn,
        at=2000,
        owner="user",
        class_="research",
        template="research",
        spec_path="tasks/2/spec.md",
        spec_sha256="a" * 64,
        label=TaskLabel.PRIVATE,
    )


def _insert_run(conn: sqlite3.Connection) -> None:
    """Add a row to a table that the store doesn't write."""
    conn.execute(
        "INSERT INTO eval_runs (id, mode, suite, k, endpoint, harness_version, started_at) "
        "VALUES (3, 'replay', 'mvp-v1', 1, 'fake', '1.0.0', 0)"
    )


def _runs(conn: sqlite3.Connection) -> list[tuple[int]]:
    return conn.execute("SELECT id FROM eval_runs").fetchall()


def test_a_transaction_keeps_every_write(conn, store, clock, path):
    task_id = _insert(store)
    with transaction(conn):
        _apply(conn, task_id)
        _fail_preflight(conn, task_id)
        _insert_run(conn)

    other = db.connect(path)  # committed, so another connection sees it
    try:
        task = SqliteStore(other, clock).get_task(task_id)
        events = _events(other)
        runs = _runs(other)
    finally:
        other.close()
    assert (task.state, task.finished_at) == (TaskState.FAILED, 2001)
    assert [(event.at, event.action) for event in events] == [
        (2000, "preflight_started"),
        (2001, "preflight_failed"),
    ]
    assert runs == [(3,)]


def test_a_transaction_that_raises_at_the_end_undoes_every_write(conn, store):
    task_id = _insert(store)
    before = store.get_task(task_id)

    with pytest.raises(LookupError, match="at the end"), transaction(conn):
        _apply(conn, task_id)
        _fail_preflight(conn, task_id)
        _insert_run(conn)
        # All written by now, so what follows is about the rollback.
        assert store.get_task(task_id).finished_at == 2001
        assert (len(_events(conn)), _runs(conn)) == (2, [(3,)])
        raise LookupError("at the end")

    assert not conn.in_transaction
    assert store.get_task(task_id) == before
    assert (_events(conn), _runs(conn)) == ([], [])


def test_a_transaction_does_not_nest(conn):
    with transaction(conn):
        _insert_run(conn)
        with (
            pytest.raises(sqlite3.OperationalError, match="within a transaction"),
            transaction(conn),
        ):
            pass
        assert conn.in_transaction
    assert _runs(conn) == [(3,)]


def test_insert_task_row_is_part_of_the_callers_transaction(conn, store):
    with pytest.raises(LookupError), transaction(conn):
        _insert_row(conn)
        raise LookupError
    assert conn.execute("SELECT id FROM tasks").fetchall() == []

    with transaction(conn):
        task_id = _insert_row(conn)
    task = store.get_task(task_id)
    assert (task.state, task.created_at, task.finished_at) == (TaskState.QUEUED, 2000, None)


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(_apply, id="apply_transition"),
        pytest.param(lambda conn, task_id: _insert_row(conn), id="insert_task_row"),
        pytest.param(
            lambda conn, task_id: append_audit(
                conn, at=2000, task_id=task_id, actor="user", action="refused", meta={}
            ),
            id="append_audit",
        ),
    ],
)
def test_a_write_outside_a_transaction_is_refused(conn, store, write):
    task_id = _insert(store)
    before = conn.execute("SELECT * FROM tasks").fetchall()

    with pytest.raises(RuntimeError, match="no open transaction"):
        write(conn, task_id)

    assert not conn.in_transaction  # sqlite3 opens one by itself before a write
    assert conn.execute("SELECT * FROM tasks").fetchall() == before
    assert _events(conn) == []


@pytest.mark.parametrize("stored", [None, 500])
@pytest.mark.parametrize(
    ("expected", "new", "actor"),
    [
        pytest.param(expected, new, actor, id=f"{expected}-{new}")
        for (expected, new), actors in TRANSITIONS.items()
        for actor in sorted(actors)
        if expected is not None  # a new task is insert_task_row's job
    ],
)
def test_finished_at_follows_the_terminal_states(conn, store, expected, new, actor, stored):
    task_id = _insert(store)
    with transaction(conn):
        conn.execute(
            "UPDATE tasks SET state = ?, finished_at = ? WHERE id = ?", (expected, stored, task_id)
        )
        # The store doesn't tie actions to moves, so the default action serves for all of them.
        _apply(conn, task_id, at=2000, expected=expected, new=new, actor=actor)

    if new in TERMINAL_STATES:
        finished_at = 2000
    elif (expected, new) == (TaskState.DONE, TaskState.WAITING_GATE):
        finished_at = None
    else:
        finished_at = stored
    task = store.get_task(task_id)
    assert (task.state, task.finished_at) == (new, finished_at)


def test_a_store_transition_sets_finished_at_to_the_clocks_time(store, clock):
    task_id = _insert(store)
    clock.advance(60)
    store.transition(
        task_id, TaskState.QUEUED, TaskState.CANCELLED, actor="user", action="cancelled", meta={}
    )
    assert store.get_task(task_id).finished_at == clock.now() == 1060


@pytest.mark.parametrize(
    "refused",
    [
        pytest.param({"expected": TaskState.PREFLIGHT, "new": TaskState.FAILED}, id="stale"),
        pytest.param({"new": TaskState.DONE}, id="unlisted-pair"),
        pytest.param({"actor": "user"}, id="wrong-actor"),
        pytest.param({"task_id": UNKNOWN_TASK}, id="unknown-task"),
    ],
)
def test_a_refused_move_leaves_the_callers_transaction_open(conn, store, refused):
    task_id = _insert(store)
    before = store.get_task(task_id)

    with transaction(conn):
        _insert_run(conn)
        with pytest.raises(EvalwrightError) as raised:
            _apply(conn, **({"task_id": task_id} | refused))
        assert raised.value.code is ErrorCode.INVALID_STATE
        assert conn.in_transaction

    assert _runs(conn) == [(3,)]  # this caller went on, so its own row is kept
    assert store.get_task(task_id) == before
    assert _events(conn) == []


def _insert_attempt(conn: sqlite3.Connection, task_id: int) -> None:
    """Add attempt 41."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) "
            "VALUES (41, 'uid-41', ?, 1, 'fake', 'fake', '1.0.0', 'running', 0, 'e')",
            (task_id,),
        )


def _add_identities(conn: sqlite3.Connection, task_id: int) -> None:
    hashes = {IdentityKind.WORKER: "a" * 64, IdentityKind.WORKER_BRIDGE: "b" * 64}
    add_worker_identity_rows(
        conn, owner="user", task_id=task_id, attempt_id=41, token_hashes=hashes, at=2000
    )


def _identities(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT kind, owner, task_id, attempt_id, token_hash, created_at, revoked_at "
        "FROM identities ORDER BY id"
    ).fetchall()


def test_identity_rows_are_part_of_the_callers_transaction(conn, store):
    task_id = _insert(store)
    _insert_attempt(conn, task_id)

    def expected(revoked_at: int | None) -> list[tuple]:
        return [
            ("worker", "user", task_id, 41, "a" * 64, 2000, revoked_at),
            ("worker_bridge", "user", task_id, 41, "b" * 64, 2000, revoked_at),
        ]

    with pytest.raises(LookupError), transaction(conn):
        _add_identities(conn, task_id)
        assert _identities(conn) == expected(None)
        raise LookupError
    assert _identities(conn) == []

    with transaction(conn):
        _add_identities(conn, task_id)
    with pytest.raises(LookupError), transaction(conn):
        revoke_identity_rows(conn, 41, at=2060)
        assert _identities(conn) == expected(2060)
        raise LookupError
    assert _identities(conn) == expected(None)

    for at in (2060, 2070):  # the first time is kept
        with transaction(conn):
            revoke_identity_rows(conn, 41, at=at)
        assert _identities(conn) == expected(2060)


def test_identity_rows_need_an_open_transaction(conn, store):
    task_id = _insert(store)
    _insert_attempt(conn, task_id)
    with pytest.raises(RuntimeError, match="no open transaction"):
        _add_identities(conn, task_id)
    assert not conn.in_transaction
    assert _identities(conn) == []

    with transaction(conn):
        _add_identities(conn, task_id)
    before = _identities(conn)
    with pytest.raises(RuntimeError, match="no open transaction"):
        revoke_identity_rows(conn, 41, at=2060)
    assert not conn.in_transaction
    assert _identities(conn) == before


def test_identities_are_added_all_or_none(conn, store):
    task_id = _insert(store)
    _insert_attempt(conn, task_id)
    same = {IdentityKind.WORKER: "a" * 64, IdentityKind.WORKER_BRIDGE: "a" * 64}
    with pytest.raises(sqlite3.IntegrityError):  # the second row breaks the unique index
        store.add_worker_identities(
            owner="user", task_id=task_id, attempt_id=41, token_hashes=same, at=0
        )
    assert conn.execute("SELECT * FROM identities").fetchall() == []


def test_events_written_in_one_transaction_extend_the_chain(conn, store):
    task_id = _insert(store)
    _start_preflight(store, task_id)
    with transaction(conn):
        _fail_preflight(conn, task_id)
        append_audit(conn, at=2002, task_id=None, actor="user", action="refused", meta={"n": 1})
        append_audit(conn, at=2003, task_id=task_id, actor="user", action="pinned", meta={})

    conn.row_factory = sqlite3.Row
    rows = [dict(row) for row in conn.execute("SELECT * FROM audit ORDER BY seq")]
    assert [row["seq"] for row in rows] == [1, 2, 3, 4]
    prev_hash = "0" * 64
    for row in rows:
        stored = row.pop("hash")
        assert row["prev_hash"] == prev_hash
        text = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        assert stored == hashlib.sha256((prev_hash + text).encode("utf-8")).hexdigest()
        prev_hash = stored
