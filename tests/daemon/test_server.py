"""The daemon's serve loop over a real Unix socket (SPEC.md#identities-and-scopes).

The credential readers themselves are tested in ``test_peer.py``. Every test here that doesn't
inject a reader uses the real one.
"""

import contextlib
import errno
import io
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, closing
from itertools import pairwise
from types import SimpleNamespace

import pytest

import evalwright
from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.types import IdentityKind
from evalwright.daemon import rpc, server
from evalwright.daemon.listener import DaemonRunningError, DaemonStartError
from evalwright.daemon.server import Daemon
from evalwright.store import db
from evalwright.store.repo import SqliteStore

WAIT_SECONDS = 30  # far longer than anything here takes
LIMIT = 1_048_576
NOW = 1000
PING_RESULT = {"ok": True, "version": evalwright.__version__, "api": 1, "schema_version": 2}


@pytest.fixture(autouse=True)
def _own_registry(monkeypatch):
    """What a test registers is gone after it."""
    monkeypatch.setattr(rpc, "_methods", dict(rpc._methods))


@pytest.fixture(autouse=True)
def _no_thread_dies(monkeypatch):
    """Fail a test in which a thread ends with a traceback."""
    failures = []
    monkeypatch.setattr(threading, "excepthook", lambda args: failures.append(args.exc_value))
    yield
    assert failures == []


@pytest.fixture
def config(short_tmp):
    return load(short_tmp)


@pytest.fixture
def path(config):
    return config.socket_path()


@pytest.fixture
def conn(config):
    """The test's own connection to the daemon's database."""
    with closing(db.connect(config.db_path())) as connection:
        db.migrate(connection)
        yield connection


@pytest.fixture
def make(config, conn):
    """Build a daemon on the test's home."""

    def build(**options):
        clock = FakeClock(NOW)
        return Daemon(config, SqliteStore(conn, clock), clock, **options)

    return build


@pytest.fixture
def start(make, monkeypatch):
    """Start a daemon in a thread and return both once it listens. It's shut down at the end."""
    with ExitStack() as cleanup:

        def run(**options):
            daemon = make(**options)
            listening = threading.Event()
            bind_listener = server.bind_listener

            def bind(path):
                listener = bind_listener(path)
                listening.set()
                return listener

            thread = threading.Thread(target=daemon.serve_forever, daemon=True)
            with monkeypatch.context() as patch:
                patch.setattr(server, "bind_listener", bind)
                thread.start()
                assert listening.wait(WAIT_SECONDS), "the daemon did not start"
            cleanup.callback(thread.join, WAIT_SECONDS)
            cleanup.callback(daemon.shutdown)
            return daemon, thread

        yield run


class Client:
    """One connection to the daemon."""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(WAIT_SECONDS)
        self.sock.connect(str(path))
        self.stream = self.sock.makefile("rb")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.stream.close()
        self.sock.close()

    def send(self, method="daemon.ping", **fields):
        self.sock.sendall(_line(method, **fields))

    def receive(self):
        line = self.stream.readline()
        assert line.endswith(b"\n"), "the connection closed without an answer"
        return json.loads(line)

    def call(self, method="daemon.ping", **fields):
        self.send(method, **fields)
        return self.receive()

    def assert_ping(self):
        assert self.call() == {"rpc": "2.0", "api": 1, "id": 7, "result": PING_RESULT}

    def assert_closed_unanswered(self):
        try:
            received = self.stream.read()
        except ConnectionResetError:  # it closed with our request still unread
            received = b""
        assert received == b""


def _line(method="daemon.ping", **fields):
    return json.dumps({"rpc": "2.0", "id": 7, "method": method} | fields).encode() + b"\n"


def _assert_serves(path):
    with Client(path) as client:
        client.assert_ping()


@contextlib.contextmanager
def _may_be_closed():
    """Accept only the errors of a send on a connection that the daemon has already closed."""
    try:
        yield
    except ConnectionError:
        pass
    except OSError as error:
        if error.errno != errno.ENOTCONN:  # macOS can raise it, and it's no ConnectionError
            raise


def _audit(conn):
    rows = conn.execute("SELECT at, task_id, actor, action, meta FROM audit ORDER BY seq")
    return [(*row[:4], json.loads(row[4])) for row in rows]


def _leave_stale_socket(path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(path))
    assert path.is_socket()


@pytest.fixture
def dispatched(monkeypatch):
    """The requests that reach ``dispatch``."""
    requests = []
    dispatch = rpc.dispatch

    def record(request, identity):
        requests.append(request)
        return dispatch(request, identity)

    monkeypatch.setattr(rpc, "dispatch", record)
    return requests


# Startup


def test_it_answers_ping_on_a_private_socket(start, path, conn):
    start()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with Client(path) as client:
        client.assert_ping()
        client.assert_ping()  # the connection stays open
    assert _audit(conn) == []


def test_on_ready_is_called_once_clients_can_connect(make, path):
    daemon = make()
    calls = []

    def on_ready():
        calls.append(threading.current_thread())
        Client(path).close()
        daemon.shutdown()

    daemon.serve_forever(on_ready=on_ready)
    assert calls == [threading.current_thread()]


def test_an_error_in_on_ready_still_removes_the_socket(make, path):
    def on_ready():
        raise BrokenPipeError

    with pytest.raises(BrokenPipeError):
        make().serve_forever(on_ready=on_ready)
    assert not os.path.lexists(path)


def test_a_second_daemon_is_refused_and_the_first_keeps_serving(start, make, path):
    start()
    inode = path.stat().st_ino
    with pytest.raises(DaemonRunningError):
        make().serve_forever()
    assert path.stat().st_ino == inode
    _assert_serves(path)


def test_a_stale_socket_is_replaced(start, path):
    _leave_stale_socket(path)
    start()
    _assert_serves(path)


def test_any_other_probe_error_fails_startup_and_keeps_the_file(make, path, monkeypatch):
    _leave_stale_socket(path)
    inode = path.stat().st_ino

    def connect(self, address):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(socket.socket, "connect", connect)
    with pytest.raises(DaemonStartError) as caught:
        make().serve_forever()
    assert not isinstance(caught.value, DaemonRunningError)
    assert path.stat().st_ino == inode


def test_a_too_long_socket_path_is_a_one_line_start_error(short_tmp, monkeypatch):
    home = short_tmp / ("s" * 120)
    home.mkdir()
    bound = []
    monkeypatch.setattr(socket.socket, "bind", lambda self, address: bound.append(address))
    clock = FakeClock(NOW)
    with pytest.raises(DaemonStartError) as caught:
        Daemon(load(home), None, clock).serve_forever()
    assert len(str(caught.value).splitlines()) == 1
    assert "socket:" in str(caught.value)
    assert bound == []
    assert list(home.iterdir()) == []


def test_only_unix_sockets_are_created(start, path, monkeypatch):
    _leave_stale_socket(path)  # so that startup probes it too
    families = []

    class Recorded(socket.socket):
        def __init__(self, family=-1, *args, **kwargs):
            families.append(family)
            super().__init__(family, *args, **kwargs)

    monkeypatch.setattr(socket, "socket", Recorded)
    start()
    _assert_serves(path)
    assert set(families) == {socket.AF_UNIX}


# The peer check


def test_another_uid_is_closed_unanswered_and_audited(start, path, conn, dispatched):
    start(peer_uid=lambda sock: os.geteuid() + 1)
    with Client(path) as client:
        try:
            client.send()
        except ConnectionError:
            pass  # already closed
        client.assert_closed_unanswered()
    assert _audit(conn) == [(NOW, None, "core", "refused", {"reason": "peer_uid"})]
    assert dispatched == []


@pytest.mark.parametrize("error", [OSError("no credentials"), RuntimeError("a bug")])
def test_unreadable_credentials_close_the_connection(start, path, conn, dispatched, error):
    results = [error, os.geteuid()]

    def reader(sock):
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    start(peer_uid=reader)
    with Client(path) as client:
        try:
            client.send()
        except ConnectionError:
            pass  # already closed
        client.assert_closed_unanswered()
    assert dispatched == []
    assert _audit(conn) == []
    _assert_serves(path)


def test_a_peer_refusal_that_cannot_be_audited_still_refuses(start, path, conn, capsys):
    conn.execute("DROP TABLE audit")
    uids = [os.geteuid() + 1, os.geteuid()]
    start(peer_uid=lambda sock: uids.pop(0))
    with Client(path) as client:
        client.assert_closed_unanswered()
    _assert_serves(path)
    [line] = capsys.readouterr().err.splitlines()
    assert "OperationalError" in line


# Requests


def test_a_tokenless_worker_call_is_audited_with_no_param_but_the_attempt(start, path, conn):
    start()
    params = {"attempt_id": 987654, "idempotency_key": "marker-key", "outcome": "marker-outcome"}
    with Client(path) as client:
        response = client.call("worker.finish", params=params)
        assert response["error"]["code"] == 1001
        assert response["api"] == 1
        # Written before the answer, so it's there by now.
        meta = {"reason": "forbidden_scope", "method": "worker.finish", "attempt_id": 987654}
        assert _audit(conn) == [(NOW, None, "user", "refused", meta)]
        client.assert_ping()
    assert len(_audit(conn)) == 1


def test_another_error_is_answered_but_not_audited(start, path, conn):
    start()
    with Client(path) as client:
        assert client.call("no.such")["error"]["code"] == -32601
        client.assert_ping()
    assert _audit(conn) == []


def test_a_refusal_that_cannot_be_audited_is_not_answered(start, path, conn, capsys):
    conn.execute("DROP TABLE audit")
    start()
    with Client(path) as client:
        client.send("worker.finish", params={"outcome": "marker-params"})
        client.assert_closed_unanswered()
    _assert_serves(path)
    [line] = capsys.readouterr().err.splitlines()
    assert "worker.finish" in line
    assert "OperationalError" in line
    assert "marker" not in line


def test_an_oversized_request_is_refused_and_the_connection_stays_usable(start, path):
    start()
    with Client(path) as client:
        client.sock.sendall(_line().rstrip(b"\n").ljust(LIMIT + 1) + b"\n")
        response = client.receive()
        assert response["error"]["code"] == 1014
        assert response["api"] == 1
        client.assert_ping()


def _raise_marker(params, identity):
    raise RuntimeError("marker-message")


@pytest.mark.parametrize(
    ("handler", "error"),
    [
        (_raise_marker, "RuntimeError"),
        (lambda params, identity: {"marker-result"}, "TypeError"),  # a set isn't JSON
        (lambda params, identity: float("nan"), "ValueError"),
    ],
    ids=["raises", "not-json", "nan"],
)
def test_a_handler_bug_ends_only_its_own_connection(start, path, capsys, handler, error):
    rpc.register("test.broken", handler, {IdentityKind.USER})
    start()
    with Client(path) as other, Client(path) as client:
        other.assert_ping()
        client.send("test.broken", params={"text": "marker-params"})
        client.assert_closed_unanswered()
        other.assert_ping()
    [line] = capsys.readouterr().err.splitlines()
    assert "test.broken" in line
    assert error in line
    assert "marker" not in line


def test_handler_bugs_free_their_slots(start, path):
    rpc.register("test.broken", _raise_marker, {IdentityKind.USER})
    start()
    for _ in range(17):
        with Client(path) as client:
            client.send("test.broken")
            client.assert_closed_unanswered()
    _assert_serves(path)


@pytest.mark.parametrize("while_writing", [False, True], ids=["before", "while-writing"])
def test_a_client_that_leaves_ends_only_its_own_connection(start, path, capsys, while_writing):
    threads = []
    entered, release = threading.Event(), threading.Event()

    def handler(params, identity):
        threads.append(threading.current_thread())
        entered.set()
        assert release.wait(WAIT_SECONDS)
        return "x" * 8_000_000  # more than the socket buffers hold

    rpc.register("test.slow", handler, {IdentityKind.USER})
    start()
    with Client(path) as client:
        client.send("test.slow")
        assert entered.wait(WAIT_SECONDS)
        if while_writing:
            release.set()
            assert client.sock.recv(1) == b"{"
    release.set()
    [thread] = threads
    thread.join(WAIT_SECONDS)
    assert not thread.is_alive()
    assert capsys.readouterr().err == ""
    _assert_serves(path)


def test_a_slow_request_does_not_hold_up_another_connection(start, path):
    entered, release = threading.Event(), threading.Event()

    def handler(params, identity):
        entered.set()
        assert release.wait(WAIT_SECONDS)
        return "done"

    rpc.register("test.slow", handler, {IdentityKind.USER})
    start()
    with Client(path) as slow:
        slow.send("test.slow")
        assert entered.wait(WAIT_SECONDS)
        _assert_serves(path)
        release.set()
        assert slow.receive()["result"] == "done"


# Running out of file descriptors, memory or threads


@pytest.fixture
def accept_errors(monkeypatch):
    """What the next calls of ``accept()`` raise, as errno values. None lets a call through."""
    codes = []
    accept = socket.socket.accept

    def fail_first(self):
        code = codes.pop(0) if codes else None
        if code is not None:
            raise OSError(code, os.strerror(code))
        return accept(self)

    monkeypatch.setattr(socket.socket, "accept", fail_first)
    return codes


@pytest.fixture
def tries(monkeypatch):
    """Make every ``accept()`` fail with EMFILE. The nth event is set at the nth try.

    ``tried_at`` has the time of each.
    """
    events = [threading.Event() for _ in range(4)]
    unset = iter(events)
    tried_at = []

    def fail(self):
        tried_at.append(time.monotonic())
        next(unset, events[-1]).set()
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    monkeypatch.setattr(socket.socket, "accept", fail)
    return SimpleNamespace(events=events, tried_at=tried_at)


@pytest.fixture
def quick_retry(monkeypatch):
    monkeypatch.setattr(server, "RETRY_SECONDS", 0.01)


@pytest.mark.parametrize("name", ["EMFILE", "ENFILE", "ENOBUFS", "ENOMEM"])
def test_a_client_that_waits_out_a_shortage_is_answered(
    start, path, capsys, accept_errors, quick_retry, name
):
    accept_errors += [getattr(errno, name)] * 2
    start()
    _assert_serves(path)
    assert accept_errors == []
    [line] = capsys.readouterr().err.splitlines()
    assert name in line


def test_a_shortage_that_comes_back_is_logged_again(
    start, path, capsys, accept_errors, quick_retry
):
    accept_errors += [errno.EMFILE, errno.EMFILE, None, errno.ENFILE, errno.ENFILE]
    start()
    _assert_serves(path)
    _assert_serves(path)
    assert accept_errors == []
    first, second = capsys.readouterr().err.splitlines()
    assert "EMFILE" in first
    assert "ENFILE" in second


def test_a_shortage_is_not_retried_in_a_busy_loop(start, path, monkeypatch, tries):
    assert server.RETRY_SECONDS == 1.0
    monkeypatch.setattr(server, "RETRY_SECONDS", 0.2)
    start()
    with Client(path):
        assert tries.events[3].wait(WAIT_SECONDS)
    # Between the tries, and not how many there are in some time: a busy machine only adds to it.
    pauses = [later - earlier for earlier, later in pairwise(tries.tried_at)]
    assert min(pauses[:3]) > 0.15


def test_shutdown_ends_the_wait_of_a_shortage(start, path, monkeypatch, tries):
    monkeypatch.setattr(server, "RETRY_SECONDS", 10 * WAIT_SECONDS)
    daemon, thread = start()
    with Client(path):
        assert tries.events[0].wait(WAIT_SECONDS)
        daemon.shutdown()
        thread.join(WAIT_SECONDS)
        assert not thread.is_alive()
        assert not os.path.lexists(path)


def test_any_other_accept_error_ends_the_daemon(start, path, monkeypatch, accept_errors):
    raised = []
    monkeypatch.setattr(threading, "excepthook", lambda args: raised.append(args.exc_value))
    accept_errors.append(errno.EINVAL)
    _, thread = start()
    with Client(path):
        thread.join(WAIT_SECONDS)
        assert not thread.is_alive()
    [error] = raised
    assert isinstance(error, OSError)
    assert error.errno == errno.EINVAL
    assert not os.path.lexists(path)


@pytest.mark.parametrize("not_connected", [False, True], ids=["real-send", "ENOTCONN"])
def test_threads_that_cannot_start_free_their_slots(
    start, path, capsys, monkeypatch, not_connected
):
    start()
    failures = [RuntimeError("can't start new thread") for _ in range(17)]
    start_thread = threading.Thread.start

    def fail_first(self):
        if failures:
            raise failures.pop()
        start_thread(self)

    def send_not_connected():
        raise OSError(errno.ENOTCONN, os.strerror(errno.ENOTCONN))

    monkeypatch.setattr(threading.Thread, "start", fail_first)
    for _ in range(17):
        with Client(path) as client:
            if not_connected:
                monkeypatch.setattr(client, "send", send_not_connected)
            with _may_be_closed():
                client.send()
            client.assert_closed_unanswered()
    assert failures == []
    _assert_serves(path)
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 17
    assert all("RuntimeError" in line for line in lines)


@pytest.mark.parametrize(
    "error",
    [TimeoutError("timed out"), OSError(errno.EBADF, os.strerror(errno.EBADF))],
    ids=["timeout", "EBADF"],
)
def test_an_error_that_does_not_mean_closed_is_not_accepted(error):
    with pytest.raises(OSError) as caught, _may_be_closed():
        raise error
    assert caught.value is error


# Log lines that can't be written


class _BrokenStream:
    """A stderr whose reader is gone."""

    def write(self, text):
        raise BrokenPipeError(errno.EPIPE, os.strerror(errno.EPIPE))


def _closed_stream():
    stream = io.StringIO()
    stream.close()
    return stream


def _fail_once():
    """A credential reader that fails for the first connection only."""
    errors = [OSError("no credentials")]

    def reader(sock):
        if errors:
            raise errors.pop()
        return os.geteuid()

    return reader


@pytest.mark.parametrize(
    "stderr", [_BrokenStream(), None, _closed_stream()], ids=["broken", "none", "closed"]
)
def test_a_log_line_that_cannot_be_written_is_dropped(start, path, monkeypatch, stderr):
    rpc.register("test.broken", _raise_marker, {IdentityKind.USER})
    monkeypatch.setattr(sys, "stderr", stderr)
    start(peer_uid=_fail_once())
    with Client(path) as client:
        client.assert_closed_unanswered()
    with Client(path) as other, Client(path) as client:
        other.assert_ping()
        client.send("test.broken")
        client.assert_closed_unanswered()
        other.assert_ping()
    _assert_serves(path)


def test_logging_goes_on_once_stderr_works_again(start, path, monkeypatch):
    class Disk(io.RawIOBase):
        full = True
        written = b""

        def writable(self):
            return True

        def write(self, data):
            if self.full:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            self.written += bytes(data)
            return len(data)

    disk = Disk()
    # Buffered in the same way as the real stderr.
    stderr = io.TextIOWrapper(io.BufferedWriter(disk), encoding="utf-8", line_buffering=True)
    monkeypatch.setattr(sys, "stderr", stderr)
    rpc.register("test.broken", _raise_marker, {IdentityKind.USER})
    start(peer_uid=_fail_once())
    with Client(path) as client:
        client.assert_closed_unanswered()
    disk.full = False
    with Client(path) as client:
        client.send("test.broken")
        client.assert_closed_unanswered()
    line = b"evalwright: test.broken failed: RuntimeError: closed the connection\n"
    assert disk.written == line  # the first line was dropped, not kept for later


# A daemon that fails its first peer check. SIGTERM shuts it down. As in the real command, the
# signal also arrives on a socket: Python may only run the handler after the wait for a client.
_DAEMON_PROCESS = """
import os, signal, socket, sys
from pathlib import Path
from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.daemon import server

errors = [OSError("no credentials")]

def peer_uid(sock):
    if errors:
        raise errors.pop()
    return os.geteuid()

bind_listener = server.bind_listener

def bind(path):
    listener = bind_listener(path)
    print("listening", flush=True)
    return listener

server.bind_listener = bind
daemon = server.Daemon(load(Path(sys.argv[1])), None, FakeClock(0), peer_uid=peer_uid)
signals, wakeup = socket.socketpair()
wakeup.setblocking(False)
signal.set_wakeup_fd(wakeup.fileno())
signal.signal(signal.SIGTERM, lambda *_: daemon.shutdown())
daemon.serve_forever(signals=signals)
"""


def test_a_failed_log_line_does_not_change_the_exit_code(short_tmp, path):
    reader, writer = os.pipe()
    os.close(reader)
    try:
        # -I ignores PYTHONUNBUFFERED, which would hide a line left in the buffer.
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", _DAEMON_PROCESS, str(short_tmp)],
            stdout=subprocess.PIPE,
            stderr=writer,
        )
    finally:
        os.close(writer)
    with process:
        try:
            assert process.stdout.readline() == b"listening\n"
            with Client(path) as client:
                client.assert_closed_unanswered()  # and logged
            _assert_serves(path)
            process.send_signal(signal.SIGTERM)
            assert process.wait(WAIT_SECONDS) == 0
        finally:
            process.kill()


# Limits and shutdown


def test_a_17th_connection_is_closed_until_a_slot_is_free(start, path):
    start()
    with ExitStack() as stack:
        clients = [stack.enter_context(Client(path)) for _ in range(16)]
        for client in clients:
            client.assert_ping()
        with Client(path) as extra:
            extra.assert_closed_unanswered()
        for client in clients:
            client.assert_ping()

        # Ending only our half shows when the daemon has closed its own, and so freed the slot.
        clients[0].sock.shutdown(socket.SHUT_WR)
        clients[0].assert_closed_unanswered()
        stack.enter_context(Client(path)).assert_ping()
        with Client(path) as extra:
            extra.assert_closed_unanswered()


def test_shutdown_ends_the_loop_and_removes_the_socket(start, path):
    daemon, thread = start()
    with Client(path) as client:
        client.assert_ping()
        daemon.shutdown()
        thread.join(WAIT_SECONDS)
        assert not thread.is_alive()
        assert not os.path.lexists(path)
        client.assert_closed_unanswered()
    daemon.shutdown()  # a second one does nothing


def test_a_daemon_can_start_again_after_a_shutdown(start, path):
    daemon, thread = start()
    daemon.shutdown()
    thread.join(WAIT_SECONDS)
    start()
    _assert_serves(path)


def test_a_shutdown_before_the_start_is_not_lost(make, path):
    daemon = make()
    daemon.shutdown()
    thread = threading.Thread(target=daemon.serve_forever, daemon=True)
    thread.start()
    thread.join(WAIT_SECONDS)
    assert not thread.is_alive()
    assert not os.path.lexists(path)
