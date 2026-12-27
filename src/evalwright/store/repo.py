"""The SQLite store: tasks, their transitions and the hash-chained audit log.

SPEC.md#schema-audit declares the chain. An event's ``hash`` is the sha256 hex digest of its
``prev_hash`` followed by one canonical JSON object holding every other column, ``prev_hash``
included. ``meta`` is in that object as the string that is stored, not as a nested object.
"""

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import fields, replace

from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.states import check
from evalwright.core.types import Task, TaskLabel, TaskState

FIRST_PREV_HASH = "0" * 64

# The closed list of SPEC.md#schema-audit. A new action is a change to that section.
AUDIT_ACTIONS = frozenset(
    {
        "queued",
        "requeued",
        "preflight_started",
        "preflight_reset",
        "label_set",
        "label_raised",
        "label_lowered",
        "label_voided",
        "preflight_ok",
        "preflight_failed",
        "attempt_started",
        "attempt_ended",
        "lease_stuck",
        "gate_opened",
        "gate_decided",
        "gate_tampered",
        "gate_closed",
        "refused",
        "deleted",
        "pinned",
        "unpinned",
        "cancelled",
        "failed",
        "graded",
        "eval_started",
        "eval_finished",
        "baseline_updated",
        "finish_conflict",
    }
)

# In field order. ``class_`` is the ``class`` column.
_TASK_COLUMNS = ", ".join(field.name.rstrip("_") for field in fields(Task))


class SqliteStore:
    """The ``Store`` on a connection from ``db.connect``, already migrated.

    Each write is a transaction of its own, so it fails if one is already open on ``conn``.
    """

    def __init__(self, conn: sqlite3.Connection, clock: Clock) -> None:
        self._conn = conn
        self._clock = clock

    def insert_task(
        self,
        *,
        owner: str,
        class_: str,
        template: str,
        spec_path: str,
        spec_sha256: str,
        label: TaskLabel,
        source: str | None = None,
        source_key: str | None = None,
        eval_run_id: int | None = None,
    ) -> int:
        """Add a ``queued`` task, created now, and return its ID. Adds no audit event."""
        with _transaction(self._conn):
            cursor = self._conn.execute(
                "INSERT INTO tasks (owner, class, template, source, source_key, spec_path, "
                "spec_sha256, label, state, eval_run_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    owner,
                    class_,
                    template,
                    source,
                    source_key,
                    spec_path,
                    spec_sha256,
                    label,
                    TaskState.QUEUED,
                    eval_run_id,
                    self._clock.now(),
                ),
            )
        return cursor.lastrowid

    def get_task(self, task_id: int) -> Task:
        """The task with this ID. Raises ``NOT_FOUND`` if there is none."""
        row = self._conn.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise EvalwrightError(ErrorCode.NOT_FOUND, f"there is no task {task_id}")
        task = Task(*row)
        return replace(task, label=TaskLabel(task.label), state=TaskState(task.state))

    def transition(
        self,
        task_id: int,
        expected: TaskState,
        new: TaskState,
        *,
        actor: str,
        action: str,
        meta: dict,
    ) -> None:
        """See ``Store.transition``. Raises ``ValueError`` for an action not in the closed list."""
        check(expected, new, actor)
        with _transaction(self._conn):
            updated = self._conn.execute(
                "UPDATE tasks SET state = ? WHERE id = ? AND state = ?", (new, task_id, expected)
            ).rowcount
            if not updated:
                raise EvalwrightError(
                    ErrorCode.INVALID_STATE, f"task {task_id} is not in {expected}"
                )
            append_audit(
                self._conn,
                at=self._clock.now(),
                task_id=task_id,
                actor=actor,
                action=action,
                meta=meta,
            )


def append_audit(
    conn: sqlite3.Connection,
    *,
    at: int,
    task_id: int | None,
    actor: str,
    action: str,
    meta: dict,
) -> int:
    """Add the next event to the audit chain and return its ``seq``. Committing is up to the caller.

    Raises ``ValueError``, writing nothing, if ``action`` isn't in the closed list.
    """
    if action not in AUDIT_ACTIONS:
        raise ValueError(f"not an audit action: {action!r}")
    last = conn.execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
    last_seq, prev_hash = last or (0, FIRST_PREV_HASH)
    row = {
        "seq": last_seq + 1,
        "at": at,
        "task_id": task_id,
        "actor": actor,
        "action": action,
        "meta": _canonical_json(meta),
        "prev_hash": prev_hash,
    }
    conn.execute(
        "INSERT INTO audit (seq, at, task_id, actor, action, meta, prev_hash, hash) "
        "VALUES (:seq, :at, :task_id, :actor, :action, :meta, :prev_hash, :hash)",
        row | {"hash": _audit_hash(row)},
    )
    return row["seq"]


def _audit_hash(row: dict[str, object]) -> str:
    """The ``hash`` of an audit row, given as its other columns by name."""
    return hashlib.sha256(f"{row['prev_hash']}{_canonical_json(row)}".encode()).hexdigest()


def _canonical_json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Commit what the block writes, or roll all of it back if the block raises."""
    # IMMEDIATE takes the write lock first, so no other process can append to the audit log
    # between reading its last row and adding the next.
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:  # some errors make SQLite roll back by itself
            conn.execute("ROLLBACK")
        raise
