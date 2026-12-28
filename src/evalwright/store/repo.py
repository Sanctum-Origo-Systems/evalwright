"""The SQLite store: tasks, their transitions, identities and the hash-chained audit log.

SPEC.md#schema-audit declares the chain. An event's ``hash`` is the sha256 hex digest of its
``prev_hash`` followed by one canonical JSON object holding every other column, ``prev_hash``
included. ``meta`` is in that object as the string that is stored, not as a nested object.
"""

import hashlib
import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import fields, replace

from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.states import check
from evalwright.core.types import (
    TERMINAL_STATES,
    Identity,
    IdentityKind,
    Task,
    TaskLabel,
    TaskState,
)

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
_IDENTITY_COLUMNS = ", ".join(field.name for field in fields(Identity))


class SqliteStore:
    """The ``Store`` on a connection from ``db.connect``, already migrated.

    Each write is a transaction of its own, so it fails if one is already open on ``conn``. To
    write more in the same transaction, use ``transaction`` with the functions below.
    """

    def __init__(self, conn: sqlite3.Connection, clock: Clock) -> None:
        self._conn = conn
        self._clock = clock

    @property
    def conn(self) -> sqlite3.Connection:
        """The connection the store works on, for ``transaction`` and the functions below."""
        return self._conn

    @property
    def clock(self) -> Clock:
        """The clock of the store's timestamps, for those who write through ``conn``."""
        return self._clock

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
        with transaction(self._conn):
            task_id = insert_task_row(
                self._conn,
                at=self._clock.now(),
                owner=owner,
                class_=class_,
                template=template,
                spec_path=spec_path,
                spec_sha256=spec_sha256,
                label=label,
                source=source,
                source_key=source_key,
                eval_run_id=eval_run_id,
            )
        return task_id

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
        with transaction(self._conn):
            apply_transition(
                self._conn,
                at=self._clock.now(),
                task_id=task_id,
                expected=expected,
                new=new,
                actor=actor,
                action=action,
                meta=meta,
            )

    def add_worker_identities(
        self,
        *,
        owner: str,
        task_id: int,
        attempt_id: int,
        token_hashes: Mapping[IdentityKind, str],
        at: int,
    ) -> None:
        """See ``Store.add_worker_identities``. The task and the attempt must exist."""
        with transaction(self._conn):
            add_worker_identity_rows(
                self._conn,
                owner=owner,
                task_id=task_id,
                attempt_id=attempt_id,
                token_hashes=token_hashes,
                at=at,
            )

    def identity_by_token_hash(self, token_hash: str) -> Identity | None:
        """See ``Store.identity_by_token_hash``."""
        row = self._conn.execute(
            f"SELECT {_IDENTITY_COLUMNS} FROM identities WHERE token_hash = ?", (token_hash,)
        ).fetchone()
        if row is None:
            return None
        identity = Identity(*row)
        return replace(identity, kind=IdentityKind(identity.kind))

    def revoke_identities(self, attempt_id: int, *, at: int) -> None:
        """See ``Store.revoke_identities``."""
        with transaction(self._conn):
            revoke_identity_rows(self._conn, attempt_id, at=at)


def insert_task_row(
    conn: sqlite3.Connection,
    *,
    at: int,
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
    """Add a ``queued`` task, created ``at``, and return its ID. Adds no audit event.

    Committing is up to the caller. Raises ``RuntimeError`` if no transaction is open.
    """
    _require_transaction(conn)
    cursor = conn.execute(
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
            at,
        ),
    )
    return cursor.lastrowid


def add_worker_identity_rows(
    conn: sqlite3.Connection,
    *,
    owner: str,
    task_id: int,
    attempt_id: int,
    token_hashes: Mapping[IdentityKind, str],
    at: int,
) -> None:
    """Add one identity per kind in ``token_hashes``, created ``at``.

    Raises ``INVALID_STATE``, writing nothing, if the attempt already has an identity, revoked or
    not. The task and the attempt must exist. After any other error some rows may have been added,
    so the caller must roll back. Committing is up to the caller. Raises ``RuntimeError`` if no
    transaction is open.
    """
    _require_transaction(conn)
    if conn.execute("SELECT 1 FROM identities WHERE attempt_id = ?", (attempt_id,)).fetchone():
        message = f"attempt {attempt_id} already has its tokens"
        raise EvalwrightError(ErrorCode.INVALID_STATE, message)
    conn.executemany(
        "INSERT INTO identities (kind, owner, task_id, attempt_id, token_hash, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (kind, owner, task_id, attempt_id, token_hash, at)
            for kind, token_hash in token_hashes.items()
        ],
    )


def revoke_identity_rows(conn: sqlite3.Connection, attempt_id: int, *, at: int) -> None:
    """Set ``revoked_at`` on those of the attempt's identities that aren't revoked yet.

    Committing is up to the caller. Raises ``RuntimeError`` if no transaction is open.
    """
    _require_transaction(conn)
    conn.execute(
        "UPDATE identities SET revoked_at = ? WHERE attempt_id = ? AND revoked_at IS NULL",
        (at, attempt_id),
    )


def apply_transition(
    conn: sqlite3.Connection,
    *,
    at: int,
    task_id: int,
    expected: TaskState,
    new: TaskState,
    actor: str,
    action: str,
    meta: dict,
) -> None:
    """Move a task from ``expected`` to ``new`` and add its audit event.

    Sets ``finished_at`` to ``at`` on a move into a terminal state and clears it on a move out of
    one. A refused move raises ``INVALID_STATE``, writes nothing and leaves the transaction open.
    After any other error the state may have changed without its event, so the caller must roll
    back. Committing is up to the caller. Raises ``RuntimeError`` if no transaction is open.
    """
    _require_transaction(conn)
    check(expected, new, actor)
    finishes = new in TERMINAL_STATES
    reopens = expected in TERMINAL_STATES and not finishes
    updated = conn.execute(
        "UPDATE tasks SET state = ?, finished_at = CASE WHEN ? THEN ? ELSE finished_at END "
        "WHERE id = ? AND state = ?",
        (new, finishes or reopens, at if finishes else None, task_id, expected),
    ).rowcount
    if not updated:
        raise EvalwrightError(ErrorCode.INVALID_STATE, f"task {task_id} is not in {expected}")
    append_audit(conn, at=at, task_id=task_id, actor=actor, action=action, meta=meta)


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

    Raises, writing nothing, ``RuntimeError`` if no transaction is open and ``ValueError`` if
    ``action`` isn't in the closed list.
    """
    _require_transaction(conn)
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


def _require_transaction(conn: sqlite3.Connection) -> None:
    """Without it, each statement of a forgotten ``transaction`` could be committed by itself."""
    if not conn.in_transaction:
        raise RuntimeError("no open transaction: call this inside transaction(conn)")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Commit what the block writes, or roll all of it back if the block raises.

    It doesn't nest: SQLite raises an error if a transaction is already open on ``conn``.
    """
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
