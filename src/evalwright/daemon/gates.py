"""The owner's signed decisions on gates (SPEC.md#signed-actions).

``decide`` applies a new one and ``verify_stored`` checks a stored one again. ``decide_gate`` and
``list_gates`` are what ``gate.decide`` and ``gate.list`` do. ``task.show`` uses
``verify_decided`` and ``gate_status`` too. A sweep uses ``decision_status`` and ``decision_mark``
before a purge.

A stored decision is unverified, not tampered, if its ``approvals.key_id`` isn't that of the public
key in the config, or if that has no valid key (SPEC.md#task-lifecycle). It can't be checked then,
so nothing is written for it and it never counts as intact.
"""

import base64
import errno
import json
import os
import re
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import GateStatus, TaskState
from evalwright.daemon.log import log
from evalwright.daemon.rpc import InvalidParamsError
from evalwright.security import signing
from evalwright.store.repo import SqliteStore, append_audit, apply_transition, transaction
from evalwright.worker.folders import RUNNER_FILES, hash_artifacts

MAX_AGE_SECONDS = 300
"""How far a payload's ``ts`` may be from now, in either direction."""

UNVERIFIED = "unverified"
"""What is reported for a ``decided`` gate whose decision can't be checked. No row ever has it."""

_KIND = "gate_decision"
_COMMON_FIELDS = {"v", "kind", "key_id", "nonce", "ts"}  # every kind has these
_FIELDS = _COMMON_FIELDS | {"gate_id", "task_id", "decision", "note_sha256", "artifacts"}
_DECISIONS = ("accepted", "edited", "rejected")
_DECIDABLE = ("open", "tampered")
_UNDECIDED = ("open", "closed")
_KEY_PREFIX = "ed25519:"
_KEY_BYTES = 32
_MAX_ID = 2**63 - 1  # SQLite's largest integer
_DECIDE_PARAMS = frozenset({"payload", "sig", "auth"})
_LIST_PARAMS = frozenset({"auth"})

# What opening or reading a file fails with while the process or the system is out of file handles
# or memory. It says nothing about the file.
_SHORTAGES = frozenset({errno.EMFILE, errno.ENFILE, errno.ENOMEM})

# Every column of a gate and of its approval. The payload is first.
_MARKED_COLUMNS = (
    "approvals.payload",
    "approvals.id",
    "approvals.kind",
    "approvals.key_id",
    "approvals.signature",
    "approvals.nonce",
    "approvals.decision",
    "approvals.note_sha256",
    "approvals.at",
    "gates.id",
    "gates.task_id",
    "gates.attempt_id",
    "gates.kind",
    "gates.status",
    "gates.opened_at",
    "gates.decided_at",
    "gates.approval_id",
)


def gate_artifacts(conn: sqlite3.Connection, attempt_id: int) -> dict[str, str]:
    """The path and sha256 of each class output in the attempt's evidence.

    These are the files its gate is about. The runner's own files are left out.

    Raises ``UnicodeDecodeError`` if a path or a sha256 in the evidence, also of a runner's file,
    isn't UTF-8.
    """
    # As bytes, because sqlite3's own error for such a text can't be told from its other ones.
    evidence = conn.execute(
        "SELECT CAST(path AS BLOB), CAST(sha256 AS BLOB) FROM evidence_files "
        "WHERE attempt_id = ? ORDER BY path",
        (attempt_id,),
    )
    decoded = [(path.decode("utf-8"), sha256.decode("utf-8")) for path, sha256 in evidence]
    return {path: sha256 for path, sha256 in decoded if path not in RUNNER_FILES}


def files_match(task_dir: Path, artifacts: Mapping[str, str], *, purged: bool) -> bool:
    """Whether the files in the task's ``artifacts/`` are as signed: each path with its sha256.

    Only a purged task's files may be missing. One that is still there must match. A bad name or
    an unsafe file is False, never an error.

    Raises ``OSError`` only when out of file handles or memory: then it can't tell.
    """
    try:
        found = hash_artifacts(task_dir, artifacts)
    except OSError as error:
        if error.errno in _SHORTAGES:
            raise
        return False
    except ValueError:
        return False
    if not purged and len(found) != len(artifacts):
        return False
    return all(artifacts[name] == sha256 for name, sha256 in found.items())


def decide(
    store: SqliteStore,
    clock: Clock,
    public_key: str,
    payload: bytes,
    signature: bytes,
    *,
    home: Path,
) -> None:
    """Apply a signed ``gate_decision``: the gate becomes ``decided`` and its task ``done``.

    On a gate whose decision is unverified, it replaces that one. The task was ``done`` and stays
    so, with the same ``finished_at``.

    ``public_key`` is in the config form, ``ed25519:<base64>``. ``payload`` is the canonical JSON
    exactly as signed and ``signature`` its raw Ed25519 signature. ``home`` is the evalwright home,
    which has the task folders.

    The checks run in this order. A refusal writes one ``refused`` audit row and nothing else, so
    its nonce can still be used.

    1. ``BAD_SIGNATURE``: not signed by this key, the payload names another one, or it isn't
       canonical JSON with ``v`` 1 and exactly the fields of its kind.
    2. ``STALE_SIGNATURE``: ``ts`` is more than ``MAX_AGE_SECONDS`` from now.
    3. ``REPLAY``: the nonce belongs to a stored approval.
    4. ``INVALID_STATE``: not a gate decision, or a malformed one.
    5. ``NOT_FOUND`` for an unknown gate or task. ``INVALID_STATE`` if the gate isn't the task's
       or can't be decided, or if the task is purged or not in ``waiting_gate``, or not ``done``
       if the gate's decision is unverified. Also if ``artifacts`` doesn't name exactly the gate's
       artifacts, or doesn't match their files or, for ``accepted``, the evidence. Also if the
       evidence or the task's state isn't UTF-8.

    An ``OSError`` from ``files_match`` isn't a refusal: it is raised and nothing is written.
    """
    now = clock.now()
    try:
        # The checks are in the transaction too, so nothing can change between them and the writes.
        # The files are read in it as well, so a purge can't start halfway.
        with transaction(store.conn):
            fields = _verified_fields(public_key, payload, signature)
            _check_fields(store.conn, fields, now)
            gate = _check_gate(store, public_key, fields["gate_id"], fields["task_id"])
            _check_artifacts(store.conn, fields, home, gate.attempt_id)
            _write(store.conn, fields, payload, signature, gate=gate, at=now)
    except EvalwrightError as refusal:
        with transaction(store.conn):
            append_audit(
                store.conn,
                at=now,
                task_id=None,
                actor="user",
                action="refused",
                # Nothing from the payload: it may not be the owner's.
                meta={"reason": refusal.code.name.lower(), "method": "gate.decide"},
            )
        raise


@dataclass(frozen=True)
class _Newest:
    """The newest decision on each gate at one moment, by gate ID. See ``_has_later_decision``."""

    approvals: dict[int, int]  # the ID of the newest approval whose payload names the gate
    audited: dict[int, object]  # the approval_id in its newest audit row, which may be anything


def verify_stored(
    store: SqliteStore,
    clock: Clock,
    public_key: str,
    gate_id: int,
    *,
    home: Path,
    newest: _Newest | None = None,
) -> bool:
    """Whether the gate's stored decision still holds. If it fails, its task is reopened.

    It holds, and nothing is written, if the stored signature is this key's over the stored
    payload, the payload matches the gate and the approval's other columns, no other decision on
    the gate came later, and the files are as signed. Its age doesn't matter. ``public_key`` and
    ``home`` are as for ``decide``.

    An unverified decision is False too, but nothing is written, whatever else is wrong with it:
    with the right key back it is checked again.

    Otherwise the gate becomes ``tampered`` and its task goes from ``done`` back to
    ``waiting_gate``, with one ``gate_tampered`` audit row. A purged task, or one that isn't
    ``done``, stays as it is. A gate whose task doesn't exist is tampered too, whatever else
    matches, and the audit row has the task ID that the gate names. A gate that is already
    ``tampered`` is False and nothing is written, whatever is stored: only a new decision moves it
    on.

    The write lock is taken only if the first check fails: a decision that holds never makes
    another writer wait. ``newest`` saves that check from reading the later decisions itself. It
    may be out of date, so the check that leads to a write doesn't use it.

    Raises, writing nothing, ``NOT_FOUND`` for an unknown gate, ``INVALID_STATE`` for an ``open``
    or ``closed`` one, which has no decision that counts, and ``OSError`` as ``files_match`` does.
    """
    now = clock.now()
    with _snapshot(store.conn):
        stored = _check_stored(store.conn, public_key, gate_id, home, newest)
    if not stored.fails:
        return stored.holds
    # Checked again in the transaction that writes. Since the first time, a purge may have set
    # purged_at and deleted files, or another call may have written this already. The gate may
    # also have a new decision that newest doesn't have.
    with transaction(store.conn):
        stored = _check_stored(store.conn, public_key, gate_id, home)
        if not stored.fails:
            return stored.holds
        store.conn.execute("UPDATE gates SET status = 'tampered' WHERE id = ?", (gate_id,))
        event = {
            "at": now,
            "task_id": stored.task_id,
            "actor": "core",
            "action": "gate_tampered",
            "meta": {"gate_id": gate_id, "approval_id": stored.approval_id},
        }
        if stored.is_reopenable:
            apply_transition(
                store.conn, expected=TaskState.DONE, new=TaskState.WAITING_GATE, **event
            )
        else:
            append_audit(store.conn, **event)
        return False


def decide_gate(
    store: SqliteStore, clock: Clock, public_key: str, params: Mapping[str, object], *, home: Path
) -> dict[str, object]:
    """Apply the decision in ``params``. Returns its ``gate_id``, ``task_id`` and new ``state``.

    ``payload`` is the signed text and ``sig`` its signature in base64. Raises as ``decide`` does,
    which also refuses a ``sig`` that isn't base64, as ``BAD_SIGNATURE``. Raises
    ``InvalidParamsError``, writing nothing, for params it can't use.
    """
    if params.keys() - _DECIDE_PARAMS:
        # The message doesn't name the key, which may be any text.
        raise InvalidParamsError("a param is not one of payload, sig and auth")
    text, encoded = params.get("payload"), params.get("sig")
    if not isinstance(text, str) or not isinstance(encoded, str):
        raise InvalidParamsError("payload or sig is not a string")
    # A JSON string may hold a lone surrogate. Its bytes aren't UTF-8, so decide() refuses them.
    payload = text.encode("utf-8", "surrogatepass")
    try:
        signature = base64.b64decode(encoded, validate=True)
    except ValueError:
        signature = b""  # no key makes this one, so decide() refuses it and audits that
    decide(store, clock, public_key, payload, signature, home=home)
    fields = json.loads(payload)
    return {
        "gate_id": fields["gate_id"],
        "task_id": fields["task_id"],
        "state": TaskState.DONE,
    }


def list_gates(
    store: SqliteStore, clock: Clock, public_key: str, params: Mapping[str, object], *, home: Path
) -> dict[str, object]:
    """``{"gates": [...]}``: every ``open``, ``tampered`` or ``unverified`` gate, by task ID.

    Every stored decision is verified first, so one that fails now is in the list. A ``decided``
    gate whose decision can't be checked is ``unverified`` here. A task that
    ``_done_without_decision`` finds is one ``tampered`` entry without artifacts, whatever its gate
    rows say. ``artifacts`` has the hashes in the evidence, never content.

    A gate whose evidence or whose task's state isn't UTF-8 is listed without artifacts, also if
    its decision holds: then its status is ``decided``. The log gets a line for it, and ``decide``
    refuses it.

    Raises ``InvalidParamsError`` for params it can't use, and ``OSError`` as ``verify_stored``
    does.
    """
    if params.keys() - _LIST_PARAMS:
        raise InvalidParamsError("a param is not auth")
    verify_decided(store, clock, public_key, home=home)
    conn = store.conn
    damaged = []
    with _snapshot(conn):
        undecided = _done_without_decision(conn)
        entries = [
            {"gate_id": gate_id, "task_id": task_id, "status": GateStatus.TAMPERED, "artifacts": {}}
            for task_id, gate_id in undecided.items()
        ]
        rows = conn.execute(
            "SELECT id, task_id, status, attempt_id, approval_id FROM gates "
            "WHERE status IN (?, ?, ?) ORDER BY id",
            (*_DECIDABLE, GateStatus.DECIDED),
        )
        for gate_id, task_id, status, attempt_id, approval_id in rows:
            if task_id in undecided:
                continue
            if status == GateStatus.DECIDED and _is_unverified(conn, public_key, approval_id):
                status = UNVERIFIED
            is_readable = _has_readable_state(conn, task_id)
            if is_readable and status == GateStatus.DECIDED:
                continue
            artifacts = {}
            if is_readable:
                try:
                    artifacts = gate_artifacts(conn, attempt_id)
                except UnicodeDecodeError:
                    is_readable = False
            if not is_readable:
                damaged.append(gate_id)
            entries.append(
                {"gate_id": gate_id, "task_id": task_id, "status": status, "artifacts": artifacts}
            )
    for gate_id in damaged:
        # Nothing from the row, which may hold any text.
        log(f"gate.list: gate {gate_id} has a damaged row: listed without artifacts")
    return {"gates": sorted(entries, key=lambda entry: entry["task_id"])}


def verify_decided(
    store: SqliteStore, clock: Clock, public_key: str, *, home: Path, task_id: int | None = None
) -> None:
    """Call ``verify_stored`` for every ``decided`` gate, or only for those of one task.

    Each is verified on its own, not all at one moment. A task that doesn't exist has none. Raises
    ``OSError`` as ``verify_stored`` does.
    """
    if task_id is not None and not _is_id(task_id):
        return  # Python can't pass SQLite a larger one
    decided = store.conn.execute(
        "SELECT id FROM gates WHERE status = ? AND (? IS NULL OR task_id = ?) ORDER BY id",
        (GateStatus.DECIDED, task_id, task_id),
    ).fetchall()
    newest = None
    if task_id is None:
        # Read once for all gates: if each read them itself, the time would grow with the square
        # of the number of decisions, which are never deleted.
        with _snapshot(store.conn):
            newest = _newest_decisions(store.conn)
    for (gate_id,) in decided:
        # NOT_FOUND or INVALID_STATE: the gate has changed since the query, for example because
        # another call found it tampered and its task was then cancelled. So it has no decision.
        with suppress(EvalwrightError):
            verify_stored(store, clock, public_key, gate_id, home=home, newest=newest)


def gate_status(conn: sqlite3.Connection, public_key: str, task_id: int) -> str | None:
    """The status of the task's newest gate, None without one, or ``tampered`` if any gate is.

    It is ``tampered`` for a task that ``_done_without_decision`` finds too. Else it is
    ``unverified`` if any gate has a decision that can't be checked with ``public_key``. No
    signature is verified here: call ``verify_decided`` first.
    """
    rows = conn.execute(
        "SELECT status, approval_id FROM gates WHERE task_id = ? ORDER BY id DESC", (task_id,)
    ).fetchall()
    statuses = [status for status, _ in rows]
    if GateStatus.TAMPERED in statuses or task_id in _done_without_decision(conn):
        return GateStatus.TAMPERED
    if any(
        status == GateStatus.DECIDED and _is_unverified(conn, public_key, approval_id)
        for status, approval_id in rows
    ):
        return UNVERIFIED
    return statuses[0] if statuses else None


def decision_status(conn: sqlite3.Connection, public_key: str, task_id: int, *, home: Path) -> str:
    """The gate status that ``task.show`` would give for a ``done`` task after its check.

    That is ``gate_status`` after ``verify_decided``, but nothing is written and the write lock
    isn't taken. Only ``decided`` means that the decision is intact. Raises ``OSError`` as
    ``files_match`` does.
    """
    with _snapshot(conn):
        if _has_failing_decision(conn, public_key, task_id, home):
            return GateStatus.TAMPERED
        return gate_status(conn, public_key, task_id)


def would_reopen(conn: sqlite3.Connection, public_key: str, task_id: int, *, home: Path) -> bool:
    """Whether ``verify_decided`` would reopen this ``done`` task. Writes nothing.

    It wouldn't reopen one that is ``tampered`` only because no gate of it is ``decided``. Raises
    ``OSError`` as ``files_match`` does.
    """
    with _snapshot(conn):
        return _has_failing_decision(conn, public_key, task_id, home)


def _has_failing_decision(
    conn: sqlite3.Connection, public_key: str, task_id: int, home: Path
) -> bool:
    """Whether a ``decided`` gate of the task fails its check. The caller has a transaction open."""
    decided = conn.execute(
        "SELECT id FROM gates WHERE status = ? AND task_id = ?", (GateStatus.DECIDED, task_id)
    ).fetchall()
    return any(_check_stored(conn, public_key, gate_id, home).fails for (gate_id,) in decided)


def decision_mark(conn: sqlite3.Connection, task_id: int, *, home: Path) -> object:
    """What the check of the task's decision depends on. Two are equal if nothing has changed.

    It has the rows of the task's gates and of their approvals, and the inode, size, mtime and
    ctime of each file that an approval names. Not the atime, which the check itself changes. No
    file is opened, so this is quick enough for a transaction. It works in one or without.

    A file that is missing or can't be looked at is in the mark as such. Raises ``OSError`` only
    when out of file handles or memory.
    """
    # As bytes, because a changed column may not be UTF-8, which sqlite3 can't return as text.
    columns = ", ".join(f"CAST({column} AS BLOB)" for column in _MARKED_COLUMNS)
    rows = conn.execute(
        f"SELECT {columns} FROM gates LEFT JOIN approvals ON approvals.id = gates.approval_id "
        "WHERE gates.task_id = ? ORDER BY gates.id",
        (task_id,),
    ).fetchall()
    names: set[str] = set()
    for payload, *_ in rows:
        artifacts = _json_fields(payload or b"").get("artifacts")
        if isinstance(artifacts, dict):
            names.update(artifacts)
    return rows, _file_marks(home, task_id, sorted(names))


def _file_marks(home: Path, task_id: int, names: list[str]) -> object:
    """The mark of each file in the task's ``artifacts/``, or the errno if that can't be opened."""
    try:
        folder = os.open(home, os.O_RDONLY | os.O_DIRECTORY)  # the home itself may be a link
        try:
            for name in ("tasks", str(task_id), "artifacts"):
                inner = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
                os.close(folder)
                folder = inner
            return [_file_mark(folder, name) for name in names]
        finally:
            os.close(folder)
    except OSError as error:
        if error.errno in _SHORTAGES:
            raise
        return error.errno


def _file_mark(folder: int, name: str) -> object:
    """The file's inode, size, mtime and ctime, or the errno if it can't be looked at."""
    if "/" in name:  # it could lead out of the folder, and no artifact has such a name
        return None
    try:
        found = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except ValueError:  # no file can have this name
        return None
    except OSError as error:
        if error.errno in _SHORTAGES:
            raise
        return error.errno
    return found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns


def _done_without_decision(conn: sqlite3.Connection) -> dict[int, int | None]:
    """The tasks that are ``done`` without a ``decided`` or ``tampered`` gate, by ID.

    Each has the ID of its newest gate, or None if it has no gate. A task reaches ``done`` only
    through a decided gate (SPEC.md#task-lifecycle), so its rows were changed by hand. That is so
    for one marked as a fixture task too: those end in ``graded``.
    """
    return dict(
        conn.execute(
            "SELECT tasks.id, max(gates.id) FROM tasks LEFT JOIN gates ON gates.task_id = tasks.id "
            "WHERE tasks.state = ? AND tasks.id NOT IN "
            "(SELECT task_id FROM gates WHERE status IN (?, ?)) GROUP BY tasks.id",
            (TaskState.DONE, GateStatus.DECIDED, GateStatus.TAMPERED),
        )
    )


def _is_unverified(conn: sqlite3.Connection, public_key: str, approval_id: int | None) -> bool:
    """Whether a ``decided`` gate's decision, stored as this approval, can't be checked.

    With a valid key, a gate without an approval has nothing that names another key. So that isn't
    unverified: it fails.
    """
    configured = _key_id(public_key)
    if configured is None:
        return True
    # As bytes, because a changed column may not be UTF-8, which sqlite3 can't return as text.
    row = conn.execute(
        "SELECT CAST(key_id AS BLOB) FROM approvals WHERE id = ?", (approval_id,)
    ).fetchone()
    return row is not None and row[0] != configured.encode("ascii")


def _key_id(public_key: str) -> str | None:
    """The ID of a key in the config form, or None if ``signing.verify`` can't use it.

    It is made from the key itself. The config's own ``signing.key_id`` may not belong to it.
    """
    if not public_key.startswith(_KEY_PREFIX):
        return None
    try:
        raw = base64.b64decode(public_key.removeprefix(_KEY_PREFIX), validate=True)
    except ValueError:
        return None
    return signing.key_id(raw) if len(raw) == _KEY_BYTES else None


@contextmanager
def _snapshot(conn: sqlite3.Connection) -> Iterator[None]:
    """Let every query in the block see the same moment, without the write lock."""
    conn.execute("BEGIN")
    try:
        yield
    finally:
        conn.execute("ROLLBACK")


def _has_readable_state(conn: sqlite3.Connection, task_id: int) -> bool:
    """Whether the task's state is UTF-8. A task that doesn't exist has nothing unreadable."""
    row = conn.execute("SELECT CAST(state AS BLOB) FROM tasks WHERE id = ?", (task_id,)).fetchone()
    try:
        if row is not None:
            row[0].decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


@dataclass(frozen=True)
class _Stored:
    """What ``_check_stored`` found."""

    task_id: int  # the one the gate names, which may not exist
    approval_id: int | None
    is_tampered: bool = False  # the gate already was, so nothing else was checked
    is_unverified: bool = False  # it can't be checked, so nothing else was
    holds: bool = False
    is_reopenable: bool = False  # the task is done and not purged

    @property
    def fails(self) -> bool:
        """Whether it was checked and is wrong, which has to be written."""
        return not (self.holds or self.is_tampered or self.is_unverified)


@dataclass(frozen=True)
class _Decidable:
    """A gate that ``_check_gate`` found to take a new decision."""

    attempt_id: int
    is_done: bool  # its task already is, because the decision it has is unverified


def _check_stored(
    conn: sqlite3.Connection,
    public_key: str,
    gate_id: int,
    home: Path,
    newest: _Newest | None = None,
) -> _Stored:
    """The checks of ``verify_stored``, which says what they are and what this raises.

    Writes nothing. The caller must have a transaction open, so that every query sees the same
    moment.
    """
    gate = conn.execute(
        "SELECT task_id, status, approval_id FROM gates WHERE id = ?", (gate_id,)
    ).fetchone()
    if gate is None:
        raise EvalwrightError(ErrorCode.NOT_FOUND, f"there is no gate {gate_id}")
    task_id, status, approval_id = gate
    if status in _UNDECIDED:
        message = f"gate {gate_id} is {status}, so it has no decision to verify"
        raise EvalwrightError(ErrorCode.INVALID_STATE, message)
    if status == GateStatus.TAMPERED:
        return _Stored(task_id, approval_id, is_tampered=True)
    if _is_unverified(conn, public_key, approval_id):
        return _Stored(task_id, approval_id, is_unverified=True)
    # Only these columns, and the state is only compared: any text may have been changed to one
    # that isn't UTF-8, which sqlite3 can't return.
    task = conn.execute(
        "SELECT state = ?, purged_at FROM tasks WHERE id = ?", (TaskState.DONE, task_id)
    ).fetchone()
    is_done, purged_at = task or (False, None)
    purged = purged_at is not None
    signed = _stored_fields(conn, public_key, approval_id)
    holds = (
        task is not None
        and signed is not None
        and _is_id(signed["gate_id"])  # True and 1.0 equal 1 too
        and _is_id(signed["task_id"])
        and (signed["gate_id"], signed["task_id"]) == (gate_id, task_id)
        and not _has_later_decision(conn, gate_id, approval_id, newest)
        and files_match(home / "tasks" / str(task_id), signed["artifacts"], purged=purged)
    )
    return _Stored(task_id, approval_id, holds=holds, is_reopenable=bool(is_done) and not purged)


def _stored_fields(
    conn: sqlite3.Connection, public_key: str, approval_id: int | None
) -> dict[str, object] | None:
    """The signed fields of a stored gate decision, or None if the row isn't as it was signed.

    The IDs in them have not been checked.
    """
    # As bytes, because a changed column may not be UTF-8, which sqlite3 can't return as text.
    row = conn.execute(
        "SELECT CAST(payload AS BLOB), CAST(signature AS BLOB), CAST(kind AS BLOB), "
        "CAST(key_id AS BLOB), CAST(nonce AS BLOB), CAST(decision AS BLOB), "
        "CAST(note_sha256 AS BLOB) FROM approvals WHERE id = ?",
        (approval_id,),
    ).fetchone()
    if row is None:
        return None
    payload, encoded, *columns = row
    try:
        signature = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    # Other base64 texts decode to the same bytes, but decide() stored this one.
    if base64.b64encode(signature) != encoded:
        return None
    try:
        fields = _verified_fields(public_key, payload, signature)
        _check_decision(fields)
    except EvalwrightError:
        return None
    signed = [fields[name] for name in ("kind", "key_id", "nonce", "decision", "note_sha256")]
    return fields if columns == [value.encode("utf-8") for value in signed] else None


def _has_later_decision(
    conn: sqlite3.Connection, gate_id: int, approval_id: int, newest: _Newest | None
) -> bool:
    """Whether another decision on the gate came after this approval.

    A later ``approvals`` row shows one if it is a decision whose payload names the gate. So does
    the gate's newest ``gate_decided`` audit row if it names another approval, also when the later
    decision was deleted or changed. Without such an audit row, nothing is compared with it.

    The answer comes from ``newest`` if it is given, else from the rows as they are now.
    """
    if newest is not None:
        return (
            newest.approvals.get(gate_id, approval_id) > approval_id
            or newest.audited.get(gate_id, approval_id) != approval_id
        )
    # As bytes, because a changed column may not be UTF-8, which sqlite3 can't return as text.
    later = conn.execute(
        "SELECT CAST(payload AS BLOB) FROM approvals WHERE kind = ? AND id > ?",
        (_KIND, approval_id),
    )
    if any(_named_gate(_json_fields(payload)) == gate_id for (payload,) in later):
        return True
    audited = conn.execute(
        "SELECT CAST(meta AS BLOB) FROM audit WHERE action = 'gate_decided' ORDER BY seq DESC"
    )
    for (meta,) in audited:
        fields = _json_fields(meta)
        if _named_gate(fields) == gate_id:
            return fields.get("approval_id") != approval_id
    return False


def _newest_decisions(conn: sqlite3.Connection) -> _Newest:
    """What ``_has_later_decision`` compares with, for every gate that a row names.

    The caller must have a transaction open, so that both queries see the same moment.
    """
    newest = _Newest({}, {})
    # Oldest first, so that the newest row of each gate stays. As bytes, as above.
    approvals = conn.execute(
        "SELECT id, CAST(payload AS BLOB) FROM approvals WHERE kind = ? ORDER BY id", (_KIND,)
    )
    for approval_id, payload in approvals:
        gate_id = _named_gate(_json_fields(payload))
        if gate_id is not None:
            newest.approvals[gate_id] = approval_id
    audited = conn.execute(
        "SELECT CAST(meta AS BLOB) FROM audit WHERE action = 'gate_decided' ORDER BY seq"
    )
    for (meta,) in audited:
        fields = _json_fields(meta)
        gate_id = _named_gate(fields)
        if gate_id is not None:
            newest.audited[gate_id] = fields.get("approval_id")
    return newest


def _json_fields(data: bytes) -> dict[str, object]:
    """The fields of a stored JSON object. Empty if it can't be read or isn't an object."""
    try:
        fields = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):  # RecursionError: nested too deeply
        return {}
    return fields if isinstance(fields, dict) else {}


def _named_gate(fields: Mapping[str, object]) -> int | None:
    """The ID of the gate that the fields name, or None if they name none."""
    named = fields.get("gate_id")
    return named if _is_id(named) else None  # True and 1.0 equal 1 too


def _verified_fields(public_key: str, payload: bytes, signature: bytes) -> dict[str, object]:
    """The payload's fields, once it is known to be canonical and signed by the key.

    A ``gate_decision`` has all of its fields, but only ``v`` and ``key_id`` have been checked for
    what they hold. Another kind, which check 4 refuses, is only sure to have the common fields.
    """
    if not signing.verify(public_key, payload, signature):
        raise EvalwrightError(ErrorCode.BAD_SIGNATURE, "the signature is not valid for this key")
    try:
        # Decoded here because json.loads() would also take UTF-16 and UTF-32 bytes.
        fields = json.loads(payload.decode("utf-8"))
        is_canonical = isinstance(fields, dict) and signing.canonical(fields) == payload
    except (ValueError, RecursionError):  # RecursionError: nested too deeply
        is_canonical = False
    if not is_canonical:
        raise EvalwrightError(ErrorCode.BAD_SIGNATURE, "the payload is not canonical JSON")
    if fields.get("key_id") != _key_id(public_key):
        raise EvalwrightError(ErrorCode.BAD_SIGNATURE, "the payload does not name this key")
    version = fields.get("v")
    if type(version) is not int or version != 1:  # True and 1.0 equal 1 too
        raise EvalwrightError(ErrorCode.BAD_SIGNATURE, "the payload's v is not 1")
    names = fields.keys()
    if not names >= _COMMON_FIELDS or (fields["kind"] == _KIND and names != _FIELDS):
        message = "the payload does not have exactly the fields of its kind"
        raise EvalwrightError(ErrorCode.BAD_SIGNATURE, message)
    return fields


def _check_fields(conn: sqlite3.Connection, fields: dict[str, object], now: int) -> None:
    """Checks 2 to 4: everything that doesn't depend on a gate or a task."""
    ts = fields.get("ts")
    if type(ts) is not int or abs(now - ts) > MAX_AGE_SECONDS:  # True is an instance of int too
        message = f"the payload was not signed within {MAX_AGE_SECONDS} s of now"
        raise EvalwrightError(ErrorCode.STALE_SIGNATURE, message)
    nonce = fields.get("nonce")
    is_hex = _is_hex(nonce, 32)
    if is_hex and conn.execute("SELECT 1 FROM approvals WHERE nonce = ?", (nonce,)).fetchone():
        raise EvalwrightError(ErrorCode.REPLAY, "the nonce was already used")
    _check_decision(fields)


def _check_decision(fields: dict[str, object]) -> None:
    """Check 4: it is a gate decision, and its fields other than the IDs are well formed."""
    if fields.get("kind") != _KIND or fields.get("decision") not in _DECISIONS:
        raise EvalwrightError(ErrorCode.INVALID_STATE, "the payload is not a gate decision")
    if not _is_hex(fields.get("nonce"), 32) or not _is_hex(fields.get("note_sha256"), 64):
        raise EvalwrightError(ErrorCode.INVALID_STATE, "nonce or note_sha256 is malformed")
    artifacts = fields.get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        raise EvalwrightError(ErrorCode.INVALID_STATE, "artifacts names no files")
    if not all(_is_sha256(value) for value in artifacts.values()):
        raise EvalwrightError(ErrorCode.INVALID_STATE, "a hash in artifacts is malformed")


def _check_gate(
    store: SqliteStore, public_key: str, gate_id: object, task_id: object
) -> _Decidable:
    """Check 5 for the gate and its task.

    ``_check_artifacts`` checks the files, and ``apply_transition`` the state of a task that has
    to move.
    """
    if not _is_id(gate_id) or not _is_id(task_id):
        raise EvalwrightError(ErrorCode.NOT_FOUND, "there is no such gate or task")
    gate = store.conn.execute(
        "SELECT task_id, attempt_id, status, approval_id FROM gates WHERE id = ?", (gate_id,)
    ).fetchone()
    if gate is None:
        raise EvalwrightError(ErrorCode.NOT_FOUND, f"there is no gate {gate_id}")
    if not _has_readable_state(store.conn, task_id):  # get_task() can't return such a task
        raise EvalwrightError(ErrorCode.INVALID_STATE, f"the state of task {task_id} is damaged")
    task = store.get_task(task_id)
    gate_task_id, attempt_id, status, approval_id = gate
    if gate_task_id != task_id:
        message = f"gate {gate_id} is not a gate of task {task_id}"
        raise EvalwrightError(ErrorCode.INVALID_STATE, message)
    is_unverified = status == GateStatus.DECIDED and _is_unverified(
        store.conn, public_key, approval_id
    )
    if status not in _DECIDABLE and not is_unverified:
        raise EvalwrightError(ErrorCode.INVALID_STATE, f"gate {gate_id} is {status}")
    if task.purged_at is not None:
        raise EvalwrightError(ErrorCode.INVALID_STATE, f"task {task_id} was purged")
    if is_unverified and task.state is not TaskState.DONE:  # its row was changed by hand
        message = f"gate {gate_id} is decided, but task {task_id} is not done"
        raise EvalwrightError(ErrorCode.INVALID_STATE, message)
    return _Decidable(attempt_id, is_done=is_unverified)


def _check_artifacts(
    conn: sqlite3.Connection, fields: dict[str, object], home: Path, attempt_id: int
) -> None:
    """The rest of check 5: the signed hashes are those of the gate's artifacts.

    No message holds a path or a hash from the payload.
    """
    signed = fields["artifacts"]
    try:
        evidence = gate_artifacts(conn, attempt_id)
    except UnicodeDecodeError:
        message = "the gate's evidence is damaged"
        raise EvalwrightError(ErrorCode.INVALID_STATE, message) from None
    if signed.keys() != evidence.keys():
        message = "the payload does not name exactly the gate's artifacts"
        raise EvalwrightError(ErrorCode.INVALID_STATE, message)
    if fields["decision"] == "accepted" and signed != evidence:
        raise EvalwrightError(
            ErrorCode.INVALID_STATE,
            "the draft was changed after the attempt",
            {"hint": "approve a changed draft with --edited"},
        )
    if not files_match(home / "tasks" / str(fields["task_id"]), signed, purged=False):
        message = "the files are not the ones that were signed"
        raise EvalwrightError(ErrorCode.INVALID_STATE, message)


def _write(
    conn: sqlite3.Connection,
    fields: dict[str, object],
    payload: bytes,
    signature: bytes,
    *,
    gate: _Decidable,
    at: int,
) -> None:
    """Store the decision and move the task, unless that is already ``done``.

    ``INVALID_STATE`` if a task that has to move isn't in ``waiting_gate``.
    """
    gate_id, task_id, decision = fields["gate_id"], fields["task_id"], fields["decision"]
    approval_id = conn.execute(
        "INSERT INTO approvals (kind, key_id, payload, signature, nonce, decision, note_sha256, "
        "at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            _KIND,
            fields["key_id"],
            payload.decode("utf-8"),
            base64.b64encode(signature).decode("ascii"),
            fields["nonce"],
            decision,
            fields["note_sha256"],
            at,
        ),
    ).lastrowid
    conn.execute(
        "UPDATE gates SET status = 'decided', decided_at = ?, approval_id = ? WHERE id = ?",
        (at, approval_id, gate_id),
    )
    event = {
        "at": at,
        "task_id": task_id,
        "actor": "user",
        "action": "gate_decided",
        "meta": {"gate_id": gate_id, "approval_id": approval_id, "decision": decision},
    }
    if gate.is_done:
        append_audit(conn, **event)
    else:
        apply_transition(conn, expected=TaskState.WAITING_GATE, new=TaskState.DONE, **event)
    conn.execute(
        "INSERT INTO scores (task_id, attempt_id, name, value_text, source, at) "
        "VALUES (?, ?, 'gate_decision', ?, 'user', ?)",
        (task_id, gate.attempt_id, decision, at),
    )


def _is_hex(value: object, length: int) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(f"[0-9a-fA-F]{{{length}}}", value))


def _is_sha256(value: object) -> bool:
    """Whether it is a sha256 as the store writes one, in lower case."""
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


def _is_id(value: object) -> bool:
    """Whether a row could have this ID."""
    return type(value) is int and 0 < value <= _MAX_ID
