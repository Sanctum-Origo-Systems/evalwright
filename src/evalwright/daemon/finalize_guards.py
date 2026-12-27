"""What ``finalize()`` checks before it does any work, and the revocation it ends with.

Steps 1, 2 and 5 of SPEC.md#finalize. Each function that takes a connection opens a transaction
of its own on it, so call it outside one. Only ``check_finish_in`` runs in the caller's.
"""

import hashlib
import json
import sqlite3
from collections.abc import Mapping

from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Identity
from evalwright.security import signing
from evalwright.store.repo import (
    _require_transaction,
    append_audit,
    revoke_identity_rows,
    transaction,
)


def request_sha256(params: Mapping[str, object]) -> str:
    """The ``attempt_results.request_sha256`` of a finish: its canonical params without ``auth``.

    Raises ``ValueError`` or ``RecursionError`` for params that have no canonical form.
    """
    payload = {name: value for name, value in params.items() if name != "auth"}
    return hashlib.sha256(signing.canonical(payload)).hexdigest()


def check_finish(
    conn: sqlite3.Connection, clock: Clock, identity: Identity, params: Mapping[str, object]
) -> dict[str, object] | None:
    """The stored result if this finish is a replay, or None if the attempt can be finished now.

    ``identity`` is the runner token's, revoked or not, and ``rpc.py`` has matched it to
    ``params["attempt_id"]``. ``params["idempotency_key"]`` must be a string.

    A replay gets the stored result whatever has become of the token and the lease. If its params
    aren't the stored ones, that adds one ``finish_conflict`` audit row. Without a stored result
    it raises, changing nothing, ``BAD_TOKEN`` if the token is revoked and ``LEASE_LOST`` if the
    attempt doesn't hold its lease. As for a heartbeat, an expired lease isn't held.

    The answer only holds until this returns: another connection may then end or finish the
    attempt. So ``finalize()`` calls ``check_finish_in`` in the transaction that writes the
    outcome, before the first write.
    """
    # One transaction, so that another connection can't finish or end the attempt between the
    # checks.
    with transaction(conn):
        now = clock.now()  # read under the write lock, which may take a while to get
        return check_finish_in(conn, identity, params, at=now)


def check_finish_in(
    conn: sqlite3.Connection, identity: Identity, params: Mapping[str, object], *, at: int
) -> dict[str, object] | None:
    """``check_finish`` as part of the caller's transaction on ``conn``.

    ``at`` is the time for the lease check and for the audit row. Committing is up to the caller.
    Raises ``RuntimeError`` if no transaction is open.
    """
    _require_transaction(conn)
    result = _replay(conn, identity.attempt_id, params, at)
    if result is None:
        _check_token(conn, identity)
        _check_lease(conn, identity.attempt_id, at)
    return result


def revoke_tokens(conn: sqlite3.Connection, clock: Clock, attempt_id: int) -> None:
    """Revoke both tokens of a finished attempt. ``finalize()`` calls it after its commit."""
    with transaction(conn):
        revoke_identity_rows(conn, attempt_id, at=clock.now())


def revoke_finished_attempts(conn: sqlite3.Connection, clock: Clock) -> None:
    """Revoke the live tokens of every attempt with a terminal reason, all in one transaction.

    For daemon start: the daemon may have died after a commit, before ``revoke_tokens``.
    """
    with transaction(conn):
        attempts = conn.execute(
            "SELECT DISTINCT attempts.id FROM attempts "
            "JOIN identities ON identities.attempt_id = attempts.id "
            "WHERE attempts.terminal_reason IS NOT NULL AND identities.revoked_at IS NULL "
            "ORDER BY attempts.id"
        ).fetchall()
        now = clock.now()
        for (attempt_id,) in attempts:
            revoke_identity_rows(conn, attempt_id, at=now)


def _replay(
    conn: sqlite3.Connection, attempt_id: int, params: Mapping[str, object], now: int
) -> dict[str, object] | None:
    """The result stored for this attempt and key, or None. Audits params that differ."""
    try:
        row = conn.execute(
            "SELECT r.result_json, r.request_sha256, a.task_id, a.n FROM attempt_results AS r "
            "JOIN attempts AS a ON a.id = r.attempt_id "
            "WHERE r.attempt_id = ? AND r.idempotency_key = ?",
            (attempt_id, params["idempotency_key"]),
        ).fetchone()
    except UnicodeEncodeError:
        # The key has a lone surrogate. SQLite can't take one, so no stored row has this key.
        return None
    if row is None:
        return None
    result_json, stored_sha256, task_id, attempt = row
    if not _is_same_request(params, stored_sha256):
        append_audit(
            conn,
            at=now,
            task_id=task_id,
            actor=f"worker:{attempt_id}",
            action="finish_conflict",
            meta={"attempt": attempt},
        )
    return json.loads(result_json)


def _is_same_request(params: Mapping[str, object], stored_sha256: str) -> bool:
    try:
        return request_sha256(params) == stored_sha256
    except (ValueError, RecursionError):
        # JSON can carry a lone surrogate, 1e999 or very deep nesting, which have no canonical
        # form. The stored request had one.
        return False


def _check_token(conn: sqlite3.Connection, identity: Identity) -> None:
    # Read again: lease expiry may have revoked the token since ``identity`` was looked up.
    if not conn.execute(
        "SELECT 1 FROM identities WHERE id = ? AND revoked_at IS NULL", (identity.id,)
    ).fetchone():
        raise EvalwrightError(ErrorCode.BAD_TOKEN, "the token was revoked")


def _check_lease(conn: sqlite3.Connection, attempt_id: int, now: int) -> None:
    if not conn.execute(
        "SELECT 1 FROM leases WHERE attempt_id = ? AND expires_at > ? AND stop_started_at IS NULL",
        (attempt_id, now),
    ).fetchone():
        message = f"attempt {attempt_id} no longer holds its lease"
        raise EvalwrightError(ErrorCode.LEASE_LOST, message)
