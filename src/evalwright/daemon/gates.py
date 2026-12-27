"""Applying the owner's signed decision to a gate (SPEC.md#signed-actions)."""

import base64
import json
import re
import sqlite3

from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskState
from evalwright.security import signing
from evalwright.store.repo import SqliteStore, append_audit, apply_transition, transaction

MAX_AGE_SECONDS = 300
"""How far a payload's ``ts`` may be from now, in either direction."""

_KIND = "gate_decision"
_COMMON_FIELDS = {"v", "kind", "key_id", "nonce", "ts"}  # every kind has these
_FIELDS = _COMMON_FIELDS | {"gate_id", "task_id", "decision", "note_sha256"}
_DECISIONS = ("accepted", "edited", "rejected")
_DECIDABLE = ("open", "tampered")
_MAX_ID = 2**63 - 1  # SQLite's largest integer


def decide(
    store: SqliteStore, clock: Clock, public_key: str, payload: bytes, signature: bytes
) -> None:
    """Apply a signed ``gate_decision``: the gate becomes ``decided`` and its task ``done``.

    ``public_key`` is in the config form, ``ed25519:<base64>``. ``payload`` is the canonical JSON
    exactly as signed and ``signature`` its raw Ed25519 signature.

    The checks run in this order. A refusal writes one ``refused`` audit row and nothing else, so
    its nonce can still be used.

    1. ``BAD_SIGNATURE``: not signed by this key, the payload names another one, or it isn't
       canonical JSON with ``v`` 1 and exactly the fields of its kind.
    2. ``STALE_SIGNATURE``: ``ts`` is more than ``MAX_AGE_SECONDS`` from now.
    3. ``REPLAY``: the nonce belongs to a stored approval.
    4. ``INVALID_STATE``: not a gate decision, or a malformed one.
    5. ``NOT_FOUND`` for an unknown gate or task. ``INVALID_STATE`` if the gate isn't the task's
       or can't be decided, or if the task is purged or not in ``waiting_gate``.
    """
    now = clock.now()
    try:
        # The checks are in the transaction too, so nothing can change between them and the writes.
        with transaction(store.conn):
            fields = _verified_fields(public_key, payload, signature)
            _check_fields(store.conn, fields, now)
            attempt_id = _check_gate(store, fields["gate_id"], fields["task_id"])
            _write(store.conn, fields, payload, signature, attempt_id=attempt_id, at=now)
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
    raw_key = base64.b64decode(public_key.removeprefix("ed25519:"))
    if fields.get("key_id") != signing.key_id(raw_key):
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
    has_nonce = _is_hex(nonce, 32)
    if has_nonce and conn.execute("SELECT 1 FROM approvals WHERE nonce = ?", (nonce,)).fetchone():
        raise EvalwrightError(ErrorCode.REPLAY, "the nonce was already used")
    if fields.get("kind") != _KIND or fields.get("decision") not in _DECISIONS:
        raise EvalwrightError(ErrorCode.INVALID_STATE, "the payload is not a gate decision")
    if not has_nonce or not _is_hex(fields.get("note_sha256"), 64):
        raise EvalwrightError(ErrorCode.INVALID_STATE, "nonce or note_sha256 is malformed")


def _check_gate(store: SqliteStore, gate_id: object, task_id: object) -> int:
    """Check 5, except for the task's state, and the ID of the gate's attempt.

    ``apply_transition`` checks the state.
    """
    if not _is_id(gate_id) or not _is_id(task_id):
        raise EvalwrightError(ErrorCode.NOT_FOUND, "there is no such gate or task")
    gate = store.conn.execute(
        "SELECT task_id, attempt_id, status FROM gates WHERE id = ?", (gate_id,)
    ).fetchone()
    if gate is None:
        raise EvalwrightError(ErrorCode.NOT_FOUND, f"there is no gate {gate_id}")
    task = store.get_task(task_id)
    gate_task_id, attempt_id, status = gate
    if gate_task_id != task_id:
        message = f"gate {gate_id} is not a gate of task {task_id}"
        raise EvalwrightError(ErrorCode.INVALID_STATE, message)
    if status not in _DECIDABLE:
        raise EvalwrightError(ErrorCode.INVALID_STATE, f"gate {gate_id} is {status}")
    if task.purged_at is not None:
        raise EvalwrightError(ErrorCode.INVALID_STATE, f"task {task_id} was purged")
    return attempt_id


def _write(
    conn: sqlite3.Connection,
    fields: dict[str, object],
    payload: bytes,
    signature: bytes,
    *,
    attempt_id: int,
    at: int,
) -> None:
    """Store the decision and move the task. ``INVALID_STATE`` if it isn't in ``waiting_gate``."""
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
    apply_transition(
        conn,
        at=at,
        task_id=task_id,
        expected=TaskState.WAITING_GATE,
        new=TaskState.DONE,
        actor="user",
        action="gate_decided",
        meta={"gate_id": gate_id, "approval_id": approval_id, "decision": decision},
    )
    conn.execute(
        "INSERT INTO scores (task_id, attempt_id, name, value_text, source, at) "
        "VALUES (?, ?, 'gate_decision', ?, 'user', ?)",
        (task_id, attempt_id, decision, at),
    )


def _is_hex(value: object, length: int) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(f"[0-9a-fA-F]{{{length}}}", value))


def _is_id(value: object) -> bool:
    """Whether a row could have this ID."""
    return type(value) is int and 0 < value <= _MAX_ID
