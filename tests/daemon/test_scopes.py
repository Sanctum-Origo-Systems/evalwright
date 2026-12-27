"""The scope table and ``authorize`` (SPEC.md#identities-and-scopes)."""

import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Identity, IdentityKind
from evalwright.daemon.scopes import SCOPES, authorize
from evalwright.store import db
from evalwright.store.repo import append_audit, transaction

ATTEMPT = 1  # equal to True and 1.0, which are not attempt IDs

USER_METHODS = {
    "task.add",
    "task.list",
    "task.show",
    "task.cancel",
    "task.pin",
    "label.raise",
    "gate.list",
    "audit.get",
    "audit.verify",
    "clean.plan",
    "clean.run",
    "doctor.daemon",
    "eval.run",
    "eval.report",
    "daemon.ping",
}
EXPECTED = {
    "user": USER_METHODS,
    "user_signed": USER_METHODS | {"gate.decide", "label.lower"},
    "worker": {"worker.heartbeat", "worker.finish"},
    "worker_bridge": {"worker.report_status", "note.propose"},
    "personal_agent": set(),
}
METHODS = [*sorted(set().union(*EXPECTED.values())), "no.such"]

USER = Identity(
    id=1,
    kind=IdentityKind.USER,
    owner="user",
    task_id=None,
    attempt_id=None,
    token_hash=None,
    public_key=None,
    key_id=None,
    created_at=0,
    revoked_at=None,
)
WORKER = replace(USER, kind=IdentityKind.WORKER, task_id=7, attempt_id=ATTEMPT, token_hash="a" * 64)
BRIDGE = replace(WORKER, kind=IdentityKind.WORKER_BRIDGE)
IDENTITIES = {
    "user": USER,
    "user_signed": replace(USER, public_key="ed25519:AAAA"),
    "worker": WORKER,
    "worker_bridge": BRIDGE,
    "personal_agent": replace(USER, kind=IdentityKind.PERSONAL_AGENT, token_hash="b" * 64),
}


def _assert_forbidden(identity: Identity, method: str, params: dict[str, object]) -> None:
    with pytest.raises(EvalwrightError) as caught:
        authorize(identity, method, params)
    assert caught.value.code is ErrorCode.FORBIDDEN_SCOPE


def test_the_table():
    assert SCOPES == EXPECTED


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("name", IDENTITIES)
def test_an_identity_may_call_its_listed_methods_and_no_other(name, method):
    params = {"attempt_id": ATTEMPT}
    if method in EXPECTED[name]:
        assert authorize(IDENTITIES[name], method, params) is None
    else:
        _assert_forbidden(IDENTITIES[name], method, params)


def test_a_user_needs_no_attempt():
    assert authorize(USER, "task.list", {}) is None


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"attempt_id": 2},
        {"attempt_id": None},
        {"attempt_id": "1"},
        {"attempt_id": True},
        {"attempt_id": 1.0},
    ],
)
@pytest.mark.parametrize(
    ("identity", "method"),
    [
        pytest.param(WORKER, "worker.heartbeat", id="worker.heartbeat"),
        pytest.param(WORKER, "worker.finish", id="worker.finish"),
        pytest.param(BRIDGE, "worker.report_status", id="worker.report_status"),
        pytest.param(BRIDGE, "note.propose", id="note.propose"),
    ],
)
def test_a_worker_is_refused_without_its_own_attempt(identity, method, params):
    _assert_forbidden(identity, method, params)


@pytest.mark.parametrize("params", [{}, {"attempt_id": None}])
def test_a_worker_without_an_attempt_is_refused_when_the_params_have_none_either(params):
    _assert_forbidden(replace(WORKER, attempt_id=None), "worker.finish", params)


@pytest.mark.parametrize("method", ["worker.heartbeat", "worker.finish"])
def test_a_bridge_token_cannot_act_as_the_runner(method):
    _assert_forbidden(BRIDGE, method, {"attempt_id": ATTEMPT})


@pytest.mark.parametrize("method", ["gate.decide", "label.lower"])
def test_a_signature_in_the_params_grants_nothing(method):
    params = {"payload": "{}", "sig": "AAAA", "public_key": "ed25519:AAAA"}
    _assert_forbidden(USER, method, params)


@pytest.mark.parametrize("public_key", [None, "ed25519:AAAA"])
@pytest.mark.parametrize("method", ["task.list", "gate.decide"])
def test_a_token_never_gets_the_users_scope(method, public_key):
    _assert_forbidden(replace(USER, token_hash="c" * 64, public_key=public_key), method, {})


def test_revocation_is_left_to_the_caller():
    revoked = replace(WORKER, revoked_at=1000)
    assert authorize(revoked, "worker.finish", {"attempt_id": ATTEMPT}) is None


def test_a_refusal_writes_no_audit_row(tmp_path):
    def audit(conn: sqlite3.Connection) -> list[tuple]:
        return conn.execute("SELECT * FROM audit").fetchall()

    with closing(db.connect(tmp_path / "evalwright.db")) as conn:
        db.migrate(conn)
        with transaction(conn):
            append_audit(conn, at=0, task_id=None, actor="core", action="queued", meta={})
        before = audit(conn)
        _assert_forbidden(BRIDGE, "worker.finish", {"attempt_id": ATTEMPT})
        assert len(before) == 1
        assert audit(conn) == before
