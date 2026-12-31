"""The doctor's checks of the daemon (FR-3), asked over the socket of a daemon that serves.

What the daemon looks at, ``/proc``, ``lsof``, the platform and the SQLite version, are fakes.
"""

import json
import os
import subprocess
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from fake_daemon import fake_daemon, saying, silent
from task_daemon import NOW, serve

from evalwright import SCHEMA_VERSION
from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode
from evalwright.core.types import TaskLabel, TaskState
from evalwright.daemon.doctor import DaemonContext
from evalwright.daemon.identities import issue_tokens
from evalwright.daemon.leases import FakeSpawner, Leases
from evalwright.doctor import checks
from evalwright.doctor.checks import CHECKS, CheckResult, DoctorContext, Status
from evalwright.store import db
from evalwright.store.repo import transaction

SECRET = "fictitious secret text"
START = "start it with evalwright daemon --foreground and the same home"
FROM_THE_DAEMON = ["db_schema", "no_inet_listener", "lease_stuck"]
TABLES = ["tcp", "tcp6", "udp", "udp6"]

PID = 4321  # the daemon's, as the fakes have it
UNIX_INODE, INET_INODE, OTHER_INODE = 501, 502, 503
RUNNER, GROUP = 1001, 2002

# As Linux writes them. The inode is the tenth field.
TABLE_HEADER = (
    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
    "   uid  timeout inode\n"
)
TABLE_LINE = (
    "   0: 0100007F:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000"
    "  1000        0 {inode} 1 0000000000000000 100 0 0 10 0\n"
)
LSOF_HEADER = b"COMMAND  PID USER   FD   TYPE DEVICE SIZE/OFF NODE NAME\n"


def _refuse(*args: object) -> None:
    raise AssertionError(f"a check used {args}")


def _ctx(home: Path, **changes: object) -> DoctorContext:
    """The client's side. No check of the daemon uses its tools: the daemon has its own."""
    fields = {
        "config": None if "config" in changes else load(home),
        "home": home,
        "platform": "linux",
        "clock": FakeClock(NOW),
        "which": _refuse,
        "run": _refuse,
        "key_store": None,
    }
    return DoctorContext(**fields | changes)


def _proc(home: Path) -> Path:
    """A ``/proc`` in which the daemon has a Unix socket, and another process a TCP one."""
    process = home / "proc" / str(PID)
    (process / "fd").mkdir(parents=True)
    (process / "net").mkdir()
    (process / "fd/0").symlink_to("/dev/null")
    (process / "fd/3").symlink_to(f"socket:[{UNIX_INODE}]")
    for table in TABLES:
        (process / "net" / table).write_text(TABLE_HEADER)
    (process / "net/tcp").write_text(TABLE_HEADER + TABLE_LINE.format(inode=OTHER_INODE))
    return home / "proc"


@pytest.fixture
def linux(short_tmp) -> DaemonContext:
    """What a healthy daemon on Linux looks at."""
    return DaemonContext(
        db_path=short_tmp / "evalwright.db",
        pid=PID,
        platform="linux",
        proc=_proc(short_tmp),
        run=_refuse,
        sqlite_version=(3, 37, 0),
    )


def _macos(home: Path, answer: subprocess.CompletedProcess | Exception, calls: list):
    """What a daemon on macOS looks at, if ``lsof`` gives ``answer``. It adds to ``calls``."""

    def run(argv: list[str], stdin: bytes) -> subprocess.CompletedProcess:
        calls.append(argv)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return DaemonContext(
        db_path=home / "evalwright.db",
        pid=PID,
        platform="darwin",
        proc=home / "no-proc",
        run=run,
    )


def _lsof(code: int, stdout: bytes = b"", stderr: bytes = b"") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["lsof"], code, stdout, stderr)


def _failed(result: CheckResult, name: str) -> str:
    """The hint of a check that failed, which is always one line."""
    assert (result.name, result.status) == (name, Status.FAIL)
    assert result.hint.strip()
    assert result.hint.isprintable()
    return result.hint


def _inet(home: Path, inside: DaemonContext) -> CheckResult:
    with serve(home, doctor=inside):
        return checks.no_inet_listener(_ctx(home))


# With and without a daemon


@pytest.mark.parametrize("left_over", [False, True])
def test_without_a_daemon_one_check_fails_and_the_others_are_skipped(short_tmp, left_over):
    if left_over:  # the socket file of a daemon that was killed
        with fake_daemon(short_tmp / "evalwright.sock", silent):
            pass
    ctx = _ctx(short_tmp)
    hint = _failed(checks.daemon(ctx), "daemon")
    assert START in hint
    for name in FROM_THE_DAEMON:
        result = CHECKS[name](ctx)
        assert (result.name, result.status) == (name, Status.SKIP)
        assert "the daemon is not running" in result.hint
    assert not (short_tmp / "evalwright.db").exists()


def test_a_healthy_daemon_passes_every_check(short_tmp, linux):
    ctx = _ctx(short_tmp)
    with serve(short_tmp, doctor=linux) as served:
        for name in ("daemon", *FROM_THE_DAEMON):
            assert CHECKS[name](ctx) == CheckResult(name, Status.PASS, "")
        response = served.call("doctor.daemon")
    assert response["result"] == {
        "results": [{"name": name, "status": "pass", "hint": ""} for name in FROM_THE_DAEMON]
    }


def test_by_default_the_daemon_looks_at_itself(short_tmp):
    """Only what it would look at: no check runs, as this machine's ``/proc`` is no fake."""
    with serve(short_tmp) as served:
        looks_at = served.daemon._doctor
    assert looks_at == DaemonContext(db_path=short_tmp / "evalwright.db", pid=os.getpid())


def test_a_token_of_an_attempt_may_not_call_it(short_tmp, linux):
    with serve(short_tmp, doctor=linux) as served:
        task_id = _running_task(served)
        for token in issue_tokens(served.store, task_id, 41, served.clock):
            response = served.call("doctor.daemon", token, attempt_id=41)
            assert response["error"]["code"] == ErrorCode.FORBIDDEN_SCOPE


@pytest.mark.parametrize("name", ["daemon", *FROM_THE_DAEMON])
def test_without_a_config_the_daemon_checks_fail(short_tmp, name):
    assert "config" in _failed(CHECKS[name](_ctx(short_tmp, config=None)), name)


@pytest.mark.parametrize("name", ["daemon", *FROM_THE_DAEMON])
def test_a_socket_path_that_is_too_long_fails(short_tmp, name):
    (short_tmp / "config.yaml").write_text(f"socket: /{'s' * 200}")
    _failed(CHECKS[name](_ctx(short_tmp)), name)


# Answers of no use


def _error(code: int) -> bytes:
    error = {"code": code, "message": SECRET}
    return json.dumps({"rpc": "2.0", "api": 1, "id": 1, "error": error}).encode() + b"\n"


def _results(*results: object) -> bytes:
    answer = {"rpc": "2.0", "api": 1, "id": 1, "result": {"results": results}}
    return json.dumps(answer).encode() + b"\n"


@pytest.mark.parametrize(
    "answer",
    [_error(-32601), _error(ErrorCode.SCHEMA_MISMATCH), b"", SECRET.encode() + b"\n"],
    ids=["method not found", "an error of ours", "nothing", "no JSON"],
)
def test_a_daemon_that_gives_an_error_fails_every_check(short_tmp, answer):
    ctx = _ctx(short_tmp)
    with fake_daemon(short_tmp / "evalwright.sock", saying(answer)):
        for name in ("daemon", *FROM_THE_DAEMON):
            hint = _failed(CHECKS[name](ctx), name)
            assert START in hint
            assert SECRET not in hint


def test_checks_fail_if_the_daemon_answers_only_the_ping(short_tmp):
    def answer(daemon, conn):
        ping = json.loads(daemon.requests[-1])["method"] == "daemon.ping"
        conn.sendall(_results() if ping else _error(-32000))

    ctx = _ctx(short_tmp)
    with fake_daemon(short_tmp / "evalwright.sock", answer):
        assert checks.daemon(ctx).status == Status.PASS
        for name in FROM_THE_DAEMON:
            _failed(CHECKS[name](ctx), name)


@pytest.mark.parametrize(
    "results",
    [
        [],
        [None, "lease_stuck"],
        [{"name": "db_schema", "status": "pass", "hint": ""}],
        [{"name": "lease_stuck", "status": "skip", "hint": "a reason"}],
        [{"name": "lease_stuck", "status": "fail", "hint": ""}],
        [{"name": "lease_stuck", "status": "fail"}],
    ],
)
def test_only_a_pass_from_the_daemon_is_a_pass(short_tmp, results):
    with fake_daemon(short_tmp / "evalwright.sock", saying(_results(*results))):
        _failed(checks.lease_stuck(_ctx(short_tmp)), "lease_stuck")


def test_a_daemon_that_never_answers_fails_every_check(short_tmp, monkeypatch, no_hang):
    monkeypatch.setattr(checks, "_PING_SECONDS", 0.05)
    monkeypatch.setattr(checks, "_DAEMON_CHECKS_SECONDS", 0.05)
    ctx = _ctx(short_tmp)
    with fake_daemon(short_tmp / "evalwright.sock", silent):
        for name in ("daemon", *FROM_THE_DAEMON):
            _failed(CHECKS[name](ctx), name)


# db_schema


@pytest.mark.parametrize(
    ("version", "fix"),
    [(SCHEMA_VERSION - 1, "restart the daemon"), (SCHEMA_VERSION + 1, "upgrade evalwright")],
)
def test_db_schema_fails_for_another_stored_version(short_tmp, linux, version, fix):
    with serve(short_tmp, doctor=linux) as served:
        with transaction(served.conn):
            served.conn.execute("UPDATE schema_version SET version = ?", (version,))
        hint = _failed(checks.db_schema(_ctx(short_tmp)), "db_schema")
    assert f"schema {version}, not {SCHEMA_VERSION}" in hint
    assert fix in hint


def test_db_schema_fails_for_an_old_sqlite(short_tmp, linux):
    with serve(short_tmp, doctor=replace(linux, sqlite_version=(3, 36, 9))):
        hint = _failed(checks.db_schema(_ctx(short_tmp)), "db_schema")
    assert "3.36.9" in hint
    assert "3.37" in hint


def test_a_database_that_cannot_be_read_fails_only_the_checks_that_need_it(short_tmp, linux):
    ctx = _ctx(short_tmp)
    with serve(short_tmp, doctor=replace(linux, db_path=short_tmp / "none/evalwright.db")):
        for name in ("db_schema", "lease_stuck"):
            assert "OperationalError" in _failed(CHECKS[name](ctx), name)
        assert checks.no_inet_listener(ctx).status == Status.PASS


# no_inet_listener


@pytest.mark.parametrize("table", TABLES)
def test_a_network_socket_of_the_daemon_fails_on_linux(short_tmp, linux, table):
    process = linux.proc / str(PID)
    (process / "fd/4").symlink_to(f"socket:[{INET_INODE}]")
    lines = "".join(TABLE_LINE.format(inode=inode) for inode in (OTHER_INODE, INET_INODE))
    (process / "net" / table).write_text(TABLE_HEADER + lines)
    assert f"a {table} socket" in _failed(_inet(short_tmp, linux), "no_inet_listener")


def test_a_kernel_without_ipv6_passes(short_tmp, linux):
    for table in ("tcp6", "udp6"):
        (linux.proc / str(PID) / "net" / table).unlink()
    assert _inet(short_tmp, linux).status == Status.PASS


@pytest.mark.parametrize("missing", [".", "fd", "net/tcp", "net/udp"])
def test_a_proc_that_cannot_be_read_fails(short_tmp, linux, missing):
    path = linux.proc / str(PID) / missing
    path.rename(short_tmp / "moved")
    hint = _failed(_inet(short_tmp, linux), "no_inet_listener")
    assert "/proc is mounted and readable" in hint


def test_a_proc_table_of_another_form_fails(short_tmp, linux):
    (linux.proc / str(PID) / "net/udp").write_text(f"{TABLE_HEADER}{SECRET}\n")
    assert SECRET not in _failed(_inet(short_tmp, linux), "no_inet_listener")


def test_lsof_without_a_match_passes_on_macos(short_tmp):
    calls = []
    assert _inet(short_tmp, _macos(short_tmp, _lsof(1), calls)).status == Status.PASS
    assert calls == [["lsof", "-a", "-p", str(PID), "-i"]]


@pytest.mark.parametrize("code", [0, 1])
@pytest.mark.parametrize("node", [b"TCP localhost:8080 (LISTEN)", b"UDP *:5353"])
def test_a_network_socket_of_the_daemon_fails_on_macos(short_tmp, node, code):
    line = b"python  4321 user    5u  IPv4 0x0      0t0  " + node + b"\n"
    inside = _macos(short_tmp, _lsof(code, LSOF_HEADER + line), [])
    assert "TCP or UDP socket" in _failed(_inet(short_tmp, inside), "no_inet_listener")


@pytest.mark.parametrize(
    "answer",
    [
        FileNotFoundError(2, SECRET),
        PermissionError(13, SECRET),
        _lsof(1, stderr=SECRET.encode()),
        _lsof(2),
        _lsof(0),
        _lsof(1, stdout=LSOF_HEADER),
    ],
    ids=["missing", "not allowed", "error text", "exit 2", "exit 0", "no socket line"],
)
def test_lsof_without_a_usable_answer_fails(short_tmp, answer):
    hint = _failed(_inet(short_tmp, _macos(short_tmp, answer, [])), "no_inet_listener")
    assert "lsof" in hint
    assert SECRET not in hint


# lease_stuck


def _running_task(served, attempt_id: int = 41) -> int:
    """Add a running task whose attempt has a lease that expires now, and return its ID."""
    task_id = served.store.insert_task(
        owner="user",
        class_="research",
        template="research",
        spec_path="spec.md",
        spec_sha256="a" * 64,
        label=TaskLabel.PRIVATE,
    )
    for old, new in (
        (TaskState.QUEUED, TaskState.PREFLIGHT),
        (TaskState.PREFLIGHT, TaskState.RUNNING),
    ):
        served.store.transition(task_id, old, new, actor="core", action="attempt_started", meta={})
    with transaction(served.conn):
        served.conn.execute(
            "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, "
            "state, started_at, evidence_dir) "
            "VALUES (?, ?, ?, 1, 'fake', 'fake', '1', 'running', 0, 'e')",
            (attempt_id, f"uid-{attempt_id}", task_id),
        )
        served.conn.execute(
            "INSERT INTO leases (attempt_id, task_id, holder_pid, holder_started_at, "
            "harness_pgid, harness_started_at, expires_at, heartbeat_at) "
            "VALUES (?, ?, ?, 7, ?, 8, ?, 0)",
            (attempt_id, task_id, RUNNER, GROUP, NOW),
        )
    return task_id


@pytest.mark.parametrize(
    ("alive", "survivors"),
    [
        ({RUNNER: 7, GROUP: 8}, f"PID {RUNNER}, process group {GROUP}"),
        ({RUNNER: 7}, f"PID {RUNNER}, process group unknown"),
        ({GROUP: 8}, f"PID unknown, process group {GROUP}"),
    ],
)
def test_a_stuck_lease_fails_until_it_is_deleted(short_tmp, linux, alive, survivors):
    ctx = _ctx(short_tmp)
    with serve(short_tmp, doctor=linux) as served, closing(db.connect(linux.db_path)) as conn:
        task_id = _running_task(served)
        leases, spawner = Leases(conn, served.clock, served.config), FakeSpawner(served.clock)
        spawner.processes |= alive
        spawner.groups_gone[GROUP] = GROUP not in alive

        leases.expire(NOW, spawner)
        assert checks.lease_stuck(ctx).status == Status.PASS  # it is being stopped
        leases.expire(NOW + 90, spawner)
        hint = _failed(checks.lease_stuck(ctx), "lease_stuck")
        assert f"task {task_id} ({survivors})" in hint

        spawner.processes.clear()
        spawner.groups_gone[GROUP] = True
        leases.expire(NOW + 100, spawner)
        assert [row[3] for row in served.audit()].count("lease_stuck") == 1
        assert checks.lease_stuck(ctx).status == Status.PASS


def test_every_stuck_lease_is_named_and_a_cleared_one_is_not(short_tmp, linux):
    with serve(short_tmp, doctor=linux) as served, closing(db.connect(linux.db_path)) as conn:
        cleared, *stuck = [_running_task(served, attempt_id) for attempt_id in (41, 42, 43)]
        spawner = FakeSpawner(served.clock)
        spawner.processes |= {RUNNER: 7, GROUP: 8}
        for now in (NOW, NOW + 90):
            Leases(conn, served.clock, served.config).expire(now, spawner)
        with transaction(conn):
            conn.execute("DELETE FROM leases WHERE task_id = ?", (cleared,))
        hint = _failed(checks.lease_stuck(_ctx(short_tmp)), "lease_stuck")
    assert all(f"task {task_id} (" in hint for task_id in stuck)
    assert f"task {cleared} (" not in hint
