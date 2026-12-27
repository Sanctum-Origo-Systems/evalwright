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
from evalwright.core.types import AuditEvent, Task, TaskLabel, TaskState
from evalwright.store import db
from evalwright.store.repo import AUDIT_ACTIONS, SqliteStore, append_audit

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
    seq = append_audit(
        conn, at=2000, task_id=None, actor="user", action="refused", meta={"method": "é"}
    )
    conn.commit()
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
