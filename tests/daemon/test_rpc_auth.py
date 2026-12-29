"""Tokens on the daemon's socket (SPEC.md#identities-and-scopes, SPEC.md#workerfinish)."""

import hashlib
import json
import socket
import threading
from contextlib import closing
from typing import NamedTuple

import pytest

from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.types import IdentityKind, TaskLabel
from evalwright.daemon import rpc
from evalwright.daemon.identities import issue_tokens, revoke_attempt
from evalwright.daemon.server import Daemon
from evalwright.store import db
from evalwright.store.repo import SqliteStore, transaction

WAIT_SECONDS = 30  # far longer than anything here takes
NOW = 1000
ATTEMPT = 41
OTHER_ATTEMPT = 42

FORBIDDEN_SCOPE = 1001
BAD_TOKEN = 1002
LEASE_LOST = 1008
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
REASONS = {FORBIDDEN_SCOPE: "forbidden_scope", BAD_TOKEN: "bad_token"}

RUNNER_METHODS = ["worker.finish", "worker.heartbeat"]
MARKER = "marker-from-the-caller"


class Tokens(NamedTuple):
    runner: str
    bridge: str


class Recorder:
    """A handler that records its calls."""

    def __init__(self):
        self.calls = []

    def __call__(self, params, identity):
        self.calls.append((params["attempt_id"], identity.kind, identity.attempt_id))
        return {"done": True}


@pytest.fixture(autouse=True)
def _own_registry(monkeypatch):
    """What the daemon or a test registers is gone after the test."""
    monkeypatch.setattr(rpc, "_methods", dict(rpc._methods))


@pytest.fixture
def clock():
    return FakeClock(NOW)


@pytest.fixture
def config(short_tmp):
    return load(short_tmp)


@pytest.fixture
def conn(config):
    """The test's own connection to the daemon's database."""
    with closing(db.connect(config.db_path())) as connection:
        db.migrate(connection)
        yield connection


@pytest.fixture
def store(conn, clock):
    return SqliteStore(conn, clock)


@pytest.fixture
def tokens(conn, store, clock, capsys):
    """The tokens of two running attempts with a lease each, by attempt ID.

    At the end, no audit row and no log line may hold a token or its hash.
    """
    issued = {}
    for attempt_id in (ATTEMPT, OTHER_ATTEMPT):
        task_id = store.insert_task(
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
                (attempt_id, f"uid-{attempt_id}", task_id),
            )
            conn.execute(
                "INSERT INTO leases (attempt_id, task_id, holder_pid, holder_started_at, "
                "expires_at, heartbeat_at) VALUES (?, ?, 1, 0, 2000, 0)",
                (attempt_id, task_id),
            )
        issued[attempt_id] = Tokens(*issue_tokens(store, task_id, attempt_id, clock))
    yield issued
    written = repr(conn.execute("SELECT * FROM audit").fetchall()) + capsys.readouterr().err
    for token in (token for pair in issued.values() for token in pair):
        assert token not in written
        assert hashlib.sha256(token.encode()).hexdigest() not in written


@pytest.fixture
def daemon(config, store, clock):
    """A daemon that serves in a thread."""
    server = Daemon(config, store, clock)
    ready = threading.Event()
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"on_ready": ready.set}, daemon=True
    )
    thread.start()
    assert ready.wait(WAIT_SECONDS), "the daemon did not start"
    yield server
    server.shutdown()
    thread.join(WAIT_SECONDS)


@pytest.fixture
def client(daemon, config):
    """One connection to the daemon."""
    with Client(config.socket_path()) as connected:
        yield connected


class Client:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(WAIT_SECONDS)
        self.sock.connect(str(path))
        self.stream = self.sock.makefile("rb")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stream.close()
        self.sock.close()

    def send(self, method, params):
        request = {"rpc": "2.0", "id": 7, "method": method, "params": params}
        self.sock.sendall(json.dumps(request).encode() + b"\n")

    def call(self, method, token=None, **params):
        """The response to a call, made with ``token`` unless it is None."""
        if token is not None:
            params["auth"] = {"token": token}
        self.send(method, params)
        line = self.stream.readline()
        assert line.endswith(b"\n"), "the connection closed without an answer"
        response = json.loads(line)
        assert response["id"] == 7
        return response

    def assert_usable(self):
        assert self.call("daemon.ping")["result"]["ok"] is True


def _code(response):
    return response["error"]["code"]


def _audit(conn):
    rows = conn.execute("SELECT at, task_id, actor, action, meta FROM audit ORDER BY seq")
    return [(*row[:4], json.loads(row[4])) for row in rows]


def _refused(code, actor="user", **meta):
    return (NOW, None, actor, "refused", {"reason": REASONS[code]} | meta)


def _work(conn):
    """The rows that a refused call must not change."""
    return [
        conn.execute(f"SELECT * FROM {table}").fetchall()
        for table in ("attempts", "leases", "tasks", "identities")
    ]


# worker.finish and worker.heartbeat


@pytest.mark.parametrize("method", RUNNER_METHODS)
def test_a_live_runner_token_reaches_the_handler_of_its_own_attempt(client, conn, tokens, method):
    handler = Recorder()
    # The scopes given here must not matter: the table decides about its own methods.
    rpc.register(method, handler, {IdentityKind.USER})
    response = client.call(method, tokens[ATTEMPT].runner, attempt_id=ATTEMPT)
    assert response["result"] == {"done": True}
    assert handler.calls == [(ATTEMPT, "worker", ATTEMPT)]
    assert _audit(conn) == []


def test_a_live_runner_token_is_not_refused_without_a_handler_either(
    client, conn, tokens, monkeypatch
):
    monkeypatch.delitem(rpc._methods, "worker.finish")
    response = client.call("worker.finish", tokens[ATTEMPT].runner, attempt_id=ATTEMPT)
    assert _code(response) == METHOD_NOT_FOUND
    assert _audit(conn) == []


# (whose token, which one, revoked, the code on worker.finish, the code on worker.heartbeat)
REFUSED = [
    pytest.param(None, None, False, FORBIDDEN_SCOPE, FORBIDDEN_SCOPE, id="none"),
    pytest.param(None, "unknown", False, BAD_TOKEN, BAD_TOKEN, id="unknown"),
    pytest.param(ATTEMPT, "runner", True, BAD_TOKEN, BAD_TOKEN, id="own-runner-revoked"),
    pytest.param(
        OTHER_ATTEMPT, "runner", False, FORBIDDEN_SCOPE, FORBIDDEN_SCOPE, id="other-runner"
    ),
    pytest.param(
        OTHER_ATTEMPT, "runner", True, FORBIDDEN_SCOPE, BAD_TOKEN, id="other-runner-revoked"
    ),
    pytest.param(ATTEMPT, "bridge", False, FORBIDDEN_SCOPE, FORBIDDEN_SCOPE, id="own-bridge"),
    pytest.param(ATTEMPT, "bridge", True, FORBIDDEN_SCOPE, BAD_TOKEN, id="own-bridge-revoked"),
    pytest.param(
        OTHER_ATTEMPT, "bridge", False, FORBIDDEN_SCOPE, FORBIDDEN_SCOPE, id="other-bridge"
    ),
    pytest.param(
        OTHER_ATTEMPT, "bridge", True, FORBIDDEN_SCOPE, BAD_TOKEN, id="other-bridge-revoked"
    ),
]


@pytest.mark.parametrize(("owner", "which", "revoked", "on_finish", "on_heartbeat"), REFUSED)
@pytest.mark.parametrize("method", RUNNER_METHODS)
def test_any_other_token_is_refused_and_changes_nothing(
    client, conn, store, clock, tokens, method, owner, which, revoked, on_finish, on_heartbeat
):
    handler = Recorder()
    # A revoked runner token gets through to the handler of its own attempt's finish. There the
    # daemon's own handler stays, which has no stored result and refuses it too.
    if (method, owner, which) != ("worker.finish", ATTEMPT, "runner"):
        rpc.register(method, handler, {IdentityKind.WORKER})
    if revoked:
        revoke_attempt(store, owner, clock)
    token = getattr(tokens[owner], which) if owner else which
    before = _work(conn)

    code = _code(client.call(method, token, attempt_id=ATTEMPT))

    assert code == (on_finish if method == "worker.finish" else on_heartbeat)
    actor = f"worker:{owner}" if owner else "user"
    assert _audit(conn) == [_refused(code, actor, method=method, attempt_id=ATTEMPT)]
    assert _work(conn) == before
    assert handler.calls == []
    client.assert_usable()


# worker.heartbeat with the daemon's own handler


def _lease(conn, attempt_id):
    return conn.execute(
        "SELECT heartbeat_at, expires_at, harness_pgid, harness_started_at FROM leases "
        "WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()


def test_a_heartbeat_extends_the_lease_of_its_own_attempt_only(client, conn, clock, tokens):
    token, other = tokens[ATTEMPT].runner, _lease(conn, OTHER_ATTEMPT)
    for harness in [{"harness_pgid": 500, "harness_started_at": 77}, {}]:
        clock.advance(600)
        response = client.call("worker.heartbeat", token, attempt_id=ATTEMPT, **harness)
        assert response["result"] == {"ok": True}
        assert _lease(conn, ATTEMPT) == (clock.now(), clock.now() + 1500, 500, 77)
    assert _lease(conn, OTHER_ATTEMPT) == other
    assert _audit(conn) == []


def test_a_heartbeat_on_an_expired_lease_is_lease_lost(client, conn, clock, tokens):
    clock.advance(1000)
    before = _work(conn)
    response = client.call("worker.heartbeat", tokens[ATTEMPT].runner, attempt_id=ATTEMPT)
    assert _code(response) == LEASE_LOST
    assert _work(conn) == before
    assert _audit(conn) == []
    client.assert_usable()


@pytest.mark.parametrize(
    ("pgid", "started_at"),
    [
        (500, None),
        (None, 77),
        # To killpg(), 0 is the caller's own group and 1 can be every process.
        *((pgid, 77) for pgid in (-1, 0, 1, True, "500", 500.0, 2**31)),
        *((500, started_at) for started_at in (-1, True, "77", 77.0, 2**63)),
    ],
)
def test_a_heartbeat_with_an_unusable_process_group_is_invalid(
    client, conn, tokens, pgid, started_at
):
    before = _work(conn)
    response = client.call(
        "worker.heartbeat",
        tokens[ATTEMPT].runner,
        attempt_id=ATTEMPT,
        harness_pgid=pgid,
        harness_started_at=started_at,
    )
    assert _code(response) == INVALID_PARAMS
    assert _work(conn) == before


def test_a_heartbeat_reports_that_the_sandbox_of_its_own_attempt_is_off(
    client, conn, clock, tokens
):
    clock.advance(600)
    response = client.call(
        "worker.heartbeat", tokens[ATTEMPT].runner, attempt_id=ATTEMPT, sandbox_off=True
    )
    assert response["result"] == {"ok": True}
    assert _lease(conn, ATTEMPT) == (clock.now(), clock.now() + 1500, None, None)
    codes = conn.execute("SELECT id, error_code FROM attempts ORDER BY id").fetchall()
    assert codes == [(ATTEMPT, "SANDBOX_OFF"), (OTHER_ATTEMPT, None)]


@pytest.mark.parametrize("sandbox_off", [False, None, 0, 1, "true", {}, [True]])
def test_a_heartbeat_with_any_other_sandbox_off_is_invalid(client, conn, tokens, sandbox_off):
    before = _work(conn)
    response = client.call(
        "worker.heartbeat", tokens[ATTEMPT].runner, attempt_id=ATTEMPT, sandbox_off=sandbox_off
    )
    assert _code(response) == INVALID_PARAMS
    assert _work(conn) == before


@pytest.mark.parametrize(("owner", "which", "revoked", "_on_finish", "code"), REFUSED)
def test_a_refused_heartbeat_leaves_the_lease_unchanged(
    client, conn, store, clock, tokens, owner, which, revoked, _on_finish, code
):
    if revoked:
        revoke_attempt(store, owner, clock)
    token = getattr(tokens[owner], which) if owner else which
    before = _work(conn)

    response = client.call(
        "worker.heartbeat", token, attempt_id=ATTEMPT, harness_pgid=500, harness_started_at=77
    )

    assert _code(response) == code
    actor = f"worker:{owner}" if owner else "user"
    assert _audit(conn) == [_refused(code, actor, method="worker.heartbeat", attempt_id=ATTEMPT)]
    assert _work(conn) == before


# All other calls


@pytest.mark.parametrize("which", ["runner", "bridge"])
@pytest.mark.parametrize("method", ["daemon.ping", "task.list"])
def test_a_token_never_gets_the_users_methods(client, conn, tokens, method, which):
    token = getattr(tokens[ATTEMPT], which)
    response = client.call(method, token, attempt_id=ATTEMPT)
    assert _code(response) == FORBIDDEN_SCOPE
    refused = [_refused(FORBIDDEN_SCOPE, f"worker:{ATTEMPT}", method=method, attempt_id=ATTEMPT)]
    assert _audit(conn) == refused
    assert "result" in client.call(method)
    assert _audit(conn) == refused


@pytest.mark.parametrize("which", ["runner", "bridge", "unknown"])
def test_a_revoked_or_unknown_token_is_bad_on_a_user_method(
    client, conn, store, clock, tokens, which
):
    revoke_attempt(store, ATTEMPT, clock)
    token = getattr(tokens[ATTEMPT], which, which)
    assert _code(client.call("task.list", token)) == BAD_TOKEN
    actor = "user" if which == "unknown" else f"worker:{ATTEMPT}"
    assert _audit(conn) == [_refused(BAD_TOKEN, actor, method="task.list")]


@pytest.mark.parametrize("auth", [{}, {"token": None}])
def test_an_auth_without_a_token_is_a_call_without_one(client, conn, auth):
    assert "result" in client.call("daemon.ping", auth=auth)
    assert _audit(conn) == []


def test_note_propose_is_not_built_yet(client, conn, tokens):
    response = client.call("note.propose", tokens[ATTEMPT].bridge, attempt_id=ATTEMPT)
    assert _code(response) == METHOD_NOT_FOUND
    assert _audit(conn) == []


# Bad tokens


@pytest.mark.parametrize(
    "auth",
    [
        *({"token": token} for token in (5, 0, True, False, ["x"], [], {"a": 1}, {}, "", "\ud800")),
        *("x", None, 5, False, []),
    ],
    ids=repr,
)
@pytest.mark.parametrize("method", ["worker.heartbeat", "daemon.ping"])
def test_a_malformed_token_is_a_bad_one(client, conn, method, auth):
    assert _code(client.call(method, auth=auth, attempt_id=ATTEMPT)) == BAD_TOKEN
    assert _audit(conn) == [_refused(BAD_TOKEN, method=method, attempt_id=ATTEMPT)]
    client.assert_usable()


def test_a_valid_token_in_place_of_the_auth_object_is_a_bad_one(client, conn, tokens):
    token = tokens[ATTEMPT].runner
    response = client.call("worker.heartbeat", auth=token, attempt_id=ATTEMPT)
    assert _code(response) == BAD_TOKEN
    assert _audit(conn) == [_refused(BAD_TOKEN, method="worker.heartbeat", attempt_id=ATTEMPT)]


@pytest.mark.parametrize("method", ["worker.heartbeat", "daemon.ping"])
def test_a_token_with_a_damaged_row_is_a_bad_one(client, conn, tokens, method):
    conn.execute("PRAGMA ignore_check_constraints = ON")
    with transaction(conn):
        conn.execute("UPDATE identities SET kind = 'ghost'")
    response = client.call(method, tokens[ATTEMPT].runner, attempt_id=ATTEMPT)
    assert _code(response) == BAD_TOKEN
    assert _audit(conn) == [_refused(BAD_TOKEN, method=method, attempt_id=ATTEMPT)]
    client.assert_usable()


def test_a_database_error_is_not_a_bad_token(client, conn, tokens, capsys):
    conn.execute("DROP TABLE identities")
    client.send(MARKER, {"auth": {"token": tokens[ATTEMPT].runner}})
    assert client.stream.read() == b""  # closed without an answer, like any other bug
    assert _audit(conn) == []
    [line] = capsys.readouterr().err.splitlines()
    assert "OperationalError" in line
    assert MARKER not in line


@pytest.mark.parametrize("token", ["unknown", 5])
@pytest.mark.parametrize(
    ("method", "attempt_id", "meta"),
    [
        (MARKER, ATTEMPT, {"attempt_id": ATTEMPT}),
        ("worker.finish", MARKER, {"method": "worker.finish"}),
        ("worker.finish", [MARKER], {"method": "worker.finish"}),
        ("worker.finish", True, {"method": "worker.finish"}),
    ],
)
def test_the_text_of_a_call_with_a_bad_token_is_not_kept(
    client, conn, capsys, token, method, attempt_id, meta
):
    assert _code(client.call(method, token, attempt_id=attempt_id)) == BAD_TOKEN
    assert _audit(conn) == [_refused(BAD_TOKEN, **meta)]
    assert capsys.readouterr().err == ""
    client.assert_usable()


def test_a_bad_token_whose_refusal_cannot_be_audited_does_not_log_the_text(client, conn, capsys):
    conn.execute("DROP TABLE audit")
    client.send(MARKER, {"auth": {"token": 5}, "attempt_id": MARKER})
    assert client.stream.read() == b""
    [line] = capsys.readouterr().err.splitlines()
    assert "OperationalError" in line
    assert MARKER not in line


def test_a_live_token_on_an_unknown_method_is_forbidden(client, conn, tokens):
    """Unlike a call without a token, which gets "method not found"."""
    response = client.call(MARKER, tokens[ATTEMPT].runner, attempt_id=ATTEMPT)
    assert _code(response) == FORBIDDEN_SCOPE
    assert _audit(conn) == [_refused(FORBIDDEN_SCOPE, f"worker:{ATTEMPT}", attempt_id=ATTEMPT)]
    assert _code(client.call(MARKER)) == METHOD_NOT_FOUND
    assert len(_audit(conn)) == 1


# worker.report_status


def _report(client, token, text, attempt_id=ATTEMPT):
    return client.call("worker.report_status", token, attempt_id=attempt_id, text=text)


def test_the_latest_status_of_each_attempt_is_kept_in_memory_only(
    client, daemon, config, conn, tokens
):
    for attempt_id, text in [
        (OTHER_ATTEMPT, "status-of-the-other"),
        (ATTEMPT, "status-one"),
        (ATTEMPT, "status-two"),
    ]:
        response = _report(client, tokens[attempt_id].bridge, text, attempt_id)
        assert response["result"] == {"ok": True}
    assert daemon.statuses == {ATTEMPT: "status-two", OTHER_ATTEMPT: "status-of-the-other"}
    assert _audit(conn) == []
    # Read while a connection is open: closing the last one would remove the -wal file.
    path = config.db_path()
    wal = path.with_name(path.name + "-wal")
    stored = path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")
    assert b"uid-41" in stored  # so what is searched holds the latest rows
    assert b"status-" not in stored


def test_a_status_of_200_characters_is_the_longest(client, daemon, conn, tokens):
    longest = "\u00e9" * 200  # 400 bytes
    assert _report(client, tokens[ATTEMPT].bridge, longest)["result"] == {"ok": True}
    assert _code(_report(client, tokens[ATTEMPT].bridge, "x" * 201)) == INVALID_PARAMS
    assert daemon.statuses == {ATTEMPT: longest}
    assert _audit(conn) == []


@pytest.mark.parametrize("params", [{}, {"text": None}, {"text": 5}, {"text": ["x"]}])
def test_a_status_that_is_not_a_string_is_invalid(client, daemon, tokens, params):
    token = tokens[ATTEMPT].bridge
    response = client.call("worker.report_status", token, attempt_id=ATTEMPT, **params)
    assert _code(response) == INVALID_PARAMS
    assert daemon.statuses == {}


@pytest.mark.parametrize(
    ("owner", "which", "revoked", "code"),
    [
        (None, None, False, FORBIDDEN_SCOPE),
        (None, "unknown", False, BAD_TOKEN),
        (ATTEMPT, "runner", False, FORBIDDEN_SCOPE),
        (OTHER_ATTEMPT, "bridge", False, FORBIDDEN_SCOPE),
        (ATTEMPT, "runner", True, BAD_TOKEN),
        (ATTEMPT, "bridge", True, BAD_TOKEN),
    ],
)
def test_a_refused_status_does_not_replace_the_last_one(
    client, daemon, conn, store, clock, tokens, owner, which, revoked, code
):
    _report(client, tokens[ATTEMPT].bridge, "kept")
    if revoked:
        revoke_attempt(store, owner, clock)
    token = getattr(tokens[owner], which) if owner else which

    assert _code(_report(client, token, "refused")) == code

    actor = f"worker:{owner}" if owner else "user"
    meta = {"method": "worker.report_status", "attempt_id": ATTEMPT}
    assert _audit(conn) == [_refused(code, actor, **meta)]
    assert daemon.statuses == {ATTEMPT: "kept"}
