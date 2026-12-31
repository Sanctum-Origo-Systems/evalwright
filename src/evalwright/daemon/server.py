"""The daemon's serve loop: it accepts connections, checks who is calling and answers requests.

``listener.py`` binds the socket, ``peer.py`` reads the caller's UID and ``rpc.py`` holds the
protocol. This module joins them, looks up tokens and writes the ``refused`` audit rows for
``rpc.py``, which has no store, and handles ``worker.heartbeat`` and ``worker.report_status``.
What ``worker.finish`` does is in ``finalize.py``, and what ``task.add``, ``task.cancel`` and
``task.pin`` do in ``tasks.py``. What ``task.list`` and ``task.show`` return is in
``task_views.py``, and what ``gate.list`` and ``gate.decide`` do in ``gates.py``. What
``clean.plan`` and ``clean.run`` return is in ``cleaning.py``, and what ``eval.run`` and
``eval.report`` do in ``evals.py``. The checks of ``doctor.daemon`` are in ``doctor.py``.
"""

import contextlib
import errno
import json
import os
import selectors
import signal
import socket
import threading
from collections.abc import Callable, Sequence

from evalwright.adapters.base import Harness
from evalwright.config.load import Config
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode
from evalwright.core.types import Identity
from evalwright.daemon import peer, rpc
from evalwright.daemon.cleaning import plan_clean, run_clean
from evalwright.daemon.doctor import DaemonContext, run_checks
from evalwright.daemon.evals import eval_report, start_eval_run
from evalwright.daemon.finalize import finalize
from evalwright.daemon.gates import decide_gate, list_gates, verify_decided
from evalwright.daemon.identities import UNSIGNED_USER, resolve
from evalwright.daemon.leases import MAX_PID, Leases
from evalwright.daemon.listener import bind_listener
from evalwright.daemon.log import log
from evalwright.daemon.loop import EndpointChooser
from evalwright.daemon.selftests import expected_settings
from evalwright.daemon.task_views import list_tasks, show_task, shown_task_id
from evalwright.daemon.tasks import add_task, cancel_task, pin_task
from evalwright.drivers.base import SourceDriver
from evalwright.drivers.registry import DRIVERS
from evalwright.retention.sweep import Sweep
from evalwright.store import db
from evalwright.store.base import Store
from evalwright.store.repo import SqliteStore, append_audit, transaction

MAX_CONNECTIONS = 16
MAX_STATUS_CHARS = 200
STOP_SIGNALS = frozenset({signal.SIGINT, signal.SIGTERM, signal.SIGHUP})

# What a heartbeat may name as the harness process group, which the daemon may later signal. To
# killpg(), 0 is the daemon's own group and 1 can be every process the user has.
_PGIDS = range(2, MAX_PID + 1)
_STORABLE = range(2**63)  # the start times and attempt IDs that fit in an INTEGER column

# The error codes that get a ``refused`` audit row, with the row's ``reason``.
_REFUSALS = {
    ErrorCode.FORBIDDEN_SCOPE: "forbidden_scope",
    ErrorCode.BAD_TOKEN: "bad_token",
}

# What accept() fails with while the process or the system is out of file descriptors or memory.
_SHORTAGES = frozenset({errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM})
RETRY_SECONDS = 1.0  # the wait before the next accept() during a shortage


class Daemon:
    """Serves the API on ``config.socket_path()``. An instance serves once.

    A call with a token is made as that token's identity, any other as the unsigned ``user``.

    ``store`` is for the methods to come. Its SQLite connection only works in the thread that
    opened it, so tokens are looked up, tasks added, read, cancelled and pinned, eval runs started
    and reported, gates listed and decided, old files deleted, leases extended, attempts finished
    and audit rows written through connections of their own to ``config.db_path()``, whose schema
    must already be migrated.

    ``drivers`` are the source drivers for new tasks. The first that handles a source is used.

    ``after_call`` is called with the method's name after each request that gets a ``result``, just
    before that is sent. It runs in the connection's thread, so it must not block or raise.

    ``doctor`` is what the checks of ``doctor.daemon`` look at, by default this process.

    ``harness`` is what the tasks run in. With it, the answer to a ``daemon.ping`` that names an
    ``endpoint`` also has what a self-test of that endpoint must have run with to count here. A
    live eval run needs it, to look up the self-test of its endpoint.

    ``sweep`` is what ``clean.plan`` and ``clean.run`` use, by default one with this ``config`` and
    ``clock``. A home needs a single one: only then does a sweep wait for the one before it.

    ``statuses`` holds each attempt's latest ``worker.report_status`` text, by attempt ID and
    exactly as sent. It is kept nowhere else, and only until ``drop_ended_statuses`` finds that the
    attempt has ended.
    """

    def __init__(
        self,
        config: Config,
        store: Store,
        clock: Clock,
        *,
        peer_uid: Callable[[socket.socket], int] = peer.peer_uid,
        drivers: Sequence[SourceDriver] = DRIVERS,
        after_call: Callable[[str], None] | None = None,
        doctor: DaemonContext | None = None,
        harness: Harness | None = None,
        sweep: Sweep | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._clock = clock
        self._peer_uid = peer_uid
        self._drivers = drivers
        self._after_call = after_call
        self._doctor = doctor or DaemonContext(db_path=config.db_path(), pid=os.getpid())
        self._harness = harness
        self._sweep = sweep or Sweep(config, clock)
        self.statuses: dict[int, str] = {}
        self._lock = threading.Lock()
        self._connections: set[socket.socket] = set()  # those being served; guarded by _lock
        self._in_shortage = False  # only the serve loop uses it
        # A byte sent to this pair wakes the serve loop and ends it.
        self._wake_receiver, self._wake_sender = socket.socketpair()
        self._wake_sender.setblocking(False)

    def serve_forever(
        self,
        *,
        on_ready: Callable[[], object] | None = None,
        signals: socket.socket | None = None,
    ) -> None:
        """Bind the socket and serve until ``shutdown``, then remove the socket file.

        ``on_ready`` is called once, in this thread, as soon as clients can connect.

        ``signals`` is the other end of the socket given to ``signal.set_wakeup_fd``. A signal
        in ``STOP_SIGNALS`` that arrives on it ends the loop too, and any other is ignored.

        Raises ``DaemonStartError``, or its subclass ``DaemonRunningError``, if it can't start.
        """
        path = self._config.socket_path()
        with self._wake_receiver, self._wake_sender, bind_listener(path) as listener:
            try:
                # Not in __init__: the registry is shared by the whole process, so only a daemon
                # that got the socket may put its own handlers there.
                for method, handler in (
                    ("clean.plan", self._plan_clean),
                    ("clean.run", self._run_clean),
                    ("daemon.ping", self._ping),
                    ("doctor.daemon", self._run_doctor),
                    ("eval.report", self._report_eval),
                    ("eval.run", self._run_eval),
                    ("gate.decide", self._decide_gate),
                    ("gate.list", self._list_gates),
                    ("task.add", self._add_task),
                    ("task.cancel", self._cancel_task),
                    ("task.list", self._list_tasks),
                    ("task.pin", self._pin_task),
                    ("task.show", self._show_task),
                    ("worker.finish", self._finish),
                    ("worker.heartbeat", self._heartbeat),
                    ("worker.report_status", self._report_status),
                ):
                    rpc.register(method, handler, rpc.METHOD_SCOPES[method])
                if on_ready is not None:
                    on_ready()
                self._accept_until_shutdown(listener, signals)
            finally:
                self._end_connections()
                # Before the listener closes: after that, the file could be another daemon's.
                path.unlink(missing_ok=True)

    def shutdown(self) -> None:
        """Make ``serve_forever`` return, now or as soon as it starts. Doesn't wait for it.

        Open connections are closed, and a request still being handled gets no answer. Safe to
        call from any thread or a signal handler, and more than once.
        """
        with contextlib.suppress(OSError):  # already shut down
            self._wake_sender.send(b"x")

    def drop_ended_statuses(self) -> None:
        """Forget the status text of every attempt whose tokens are revoked.

        Safe to call from any thread.
        """
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            ended = conn.execute(
                "SELECT DISTINCT attempt_id FROM identities WHERE revoked_at IS NOT NULL"
            ).fetchall()
        for (attempt_id,) in ended:
            self.statuses.pop(attempt_id, None)

    def _accept_until_shutdown(
        self, listener: socket.socket, signals: socket.socket | None
    ) -> None:
        listener.setblocking(False)  # a client may be gone between select and accept
        # Both are opened now: during a shortage there may be no file descriptor for a new one.
        with selectors.DefaultSelector() as selector, selectors.DefaultSelector() as wake_only:
            selector.register(listener, selectors.EVENT_READ)
            selector.register(self._wake_receiver, selectors.EVENT_READ)
            wake_only.register(self._wake_receiver, selectors.EVENT_READ)
            if signals is not None:
                selector.register(signals, selectors.EVENT_READ)
                wake_only.register(signals, selectors.EVENT_READ)
            while True:
                ready = [key.fileobj for key, _ in selector.select()]
                if self._wake_receiver in ready:
                    return
                # Each byte is the number of one signal.
                if signals in ready and not STOP_SIGNALS.isdisjoint(signals.recv(4096)):
                    return
                if listener in ready:
                    self._accept(listener)
                if self._in_shortage:
                    # The waiting client keeps the listener readable, so don't select on it.
                    wake_only.select(RETRY_SECONDS)

    def _accept(self, listener: socket.socket) -> None:
        try:
            conn, _ = listener.accept()
        except (BlockingIOError, ConnectionAbortedError):
            return
        except OSError as error:
            if error.errno not in _SHORTAGES:
                raise
            if not self._in_shortage:
                log(f"accept failed: {errno.errorcode[error.errno]}: will keep trying")
            self._in_shortage = True
            return
        self._in_shortage = False
        conn.setblocking(True)  # on macOS it inherits the listener's non-blocking mode
        if not self._is_same_user(conn) or not self._take_slot(conn):
            conn.close()
            return
        # A daemon thread, so that a stuck handler can't keep the process alive.
        thread = threading.Thread(target=self._serve, args=(conn,), daemon=True)
        try:
            thread.start()
        except RuntimeError as error:  # out of threads
            log(f"thread start failed: {type(error).__name__}: closed the connection")
            self._release(conn)

    def _is_same_user(self, conn: socket.socket) -> bool:
        """Whether the peer has this process's UID. A foreign one is audited."""
        try:
            if self._peer_uid(conn) == os.geteuid():
                return True
            self._audit_refusal("core", {"reason": "peer_uid"})
        except Exception as error:  # whatever went wrong, refuse the peer and keep serving
            log(f"peer check failed: {type(error).__name__}: closed the connection")
        return False

    def _take_slot(self, conn: socket.socket) -> bool:
        with self._lock:
            if len(self._connections) >= MAX_CONNECTIONS:
                return False
            self._connections.add(conn)
            return True

    def _release(self, conn: socket.socket) -> None:
        """Free the connection's slot and close it."""
        # In this order, a client that sees the connection close knows its slot is free.
        with self._lock:
            self._connections.remove(conn)
        conn.close()

    def _serve(self, conn: socket.socket) -> None:
        """Answer one connection's requests, one at a time, until either side ends it."""
        try:
            with conn.makefile("rb") as stream:
                while (line := rpc.read_line(stream)) is not None:
                    answer = self._answer(line)
                    if answer is None:
                        break
                    conn.sendall(answer)
        except OSError:
            pass  # the client is gone, or the daemon is shutting down
        finally:
            self._release(conn)

    def _answer(self, line: bytes) -> bytes | None:
        """The response line, or None if handling the request hit a bug, which is logged."""
        caller = UNSIGNED_USER

        def identify(token: object) -> Identity:
            nonlocal caller
            with contextlib.closing(db.connect(self._config.db_path())) as conn:
                caller = resolve(SqliteStore(conn, self._clock), token)
            return caller

        try:
            response = rpc.handle_line(line, UNSIGNED_USER, identify)
            error = response.get("error")
            if error and error["code"] in _REFUSALS:
                meta = {"reason": _REFUSALS[error["code"]]} | _call_meta(line)
                self._audit_refusal(_actor(caller), meta)
            answer = json.dumps(response, allow_nan=False).encode() + b"\n"
            # Not after the answer is sent: the call has had its effect even if the client is gone.
            if self._after_call is not None and "result" in response:
                self._after_call(_method(line))
            return answer
        except Exception as bug:
            # Neither the message nor the params, which may be private.
            log(f"{_log_name(line)} failed: {type(bug).__name__}: closed the connection")
            return None

    def _public_key(self) -> str:
        """The owner's key in the config, or the empty string, which verifies nothing."""
        return self._config.data["signing"]["public_key"]

    def _ping(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        answer = rpc.ping(params, identity)
        if self._harness is not None and "endpoint" in params:
            expected = expected_settings(self._config, self._harness, params["endpoint"])
            answer["selftest"] = expected
        return answer

    def _plan_clean(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            return plan_clean(conn, self._sweep, params)

    def _run_clean(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            return run_clean(conn, self._sweep, params)

    def _run_doctor(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        return run_checks(self._doctor)

    def _run_eval(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            # Not the scheduler's, whose connection works only in the scheduler's thread.
            chooser = EndpointChooser(self._config, SqliteStore(conn, self._clock), self._harness)
            return start_eval_run(
                conn,
                self._clock,
                self._config.home,
                params,
                owner=identity.owner,
                endpoint_ids=[endpoint["id"] for endpoint in self._config.data["endpoints"]],
                choose=chooser.choose,
                choose_named=chooser.choose_named,
                harness_version=chooser.tested_version,
            )

    def _report_eval(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            return eval_report(conn, params)

    def _decide_gate(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            store = SqliteStore(conn, self._clock)
            home = self._config.home
            return decide_gate(store, self._clock, self._public_key(), params, home=home)

    def _list_gates(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            store = SqliteStore(conn, self._clock)
            home = self._config.home
            return list_gates(store, self._clock, self._public_key(), params, home=home)

    def _add_task(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            return add_task(
                conn,
                self._clock,
                self._config.home,
                params,
                owner=identity.owner,
                rules=self._config.data["labels"]["rules"],
                drivers=self._drivers,
            )

    def _cancel_task(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            return cancel_task(conn, self._clock, params)

    def _list_tasks(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            return list_tasks(conn, params)

    def _pin_task(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            return pin_task(conn, self._clock, params)

    def _show_task(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        task_id = shown_task_id(params)
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            store = SqliteStore(conn, self._clock)
            home, public_key = self._config.home, self._public_key()
            verify_decided(store, self._clock, public_key, home=home, task_id=task_id)
            return show_task(conn, params, self.statuses, public_key=public_key)

    def _finish(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            result = finalize(conn, self._clock, self._config, identity, params)
        self.drop_ended_statuses()
        return result

    def _heartbeat(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        pgid, started_at = params.get("harness_pgid"), params.get("harness_started_at")
        if (pgid, started_at) != (None, None) and not (
            _is_int_in(pgid, _PGIDS) and _is_int_in(started_at, _STORABLE)
        ):
            message = "harness_pgid and harness_started_at are not a process group and its start"
            raise rpc.InvalidParamsError(message)
        sandbox_off = "sandbox_off" in params
        if sandbox_off and params["sandbox_off"] is not True:
            raise rpc.InvalidParamsError("sandbox_off is not true")
        with contextlib.closing(db.connect(self._config.db_path())) as conn:
            leases = Leases(conn, self._clock, self._config)
            cancelled = leases.heartbeat(identity.attempt_id, pgid, started_at, sandbox_off)
        # Not an error: the runner still has to stop the harness and send its worker.finish.
        return {"ok": True, "cancelled": True} if cancelled else {"ok": True}

    def _report_status(self, params: dict[str, object], identity: Identity) -> dict[str, object]:
        text = params.get("text")
        if not isinstance(text, str) or len(text) > MAX_STATUS_CHARS:
            message = f"text is not a string of at most {MAX_STATUS_CHARS} characters"
            raise rpc.InvalidParamsError(message)
        self.statuses[identity.attempt_id] = text
        return {"ok": True}

    def _audit_refusal(self, actor: str, meta: dict[str, object]) -> None:
        with contextlib.closing(db.connect(self._config.db_path())) as conn, transaction(conn):
            append_audit(
                conn,
                at=self._clock.now(),
                task_id=None,
                actor=actor,
                action="refused",
                meta=meta,
            )

    def _end_connections(self) -> None:
        with self._lock:
            for conn in self._connections:
                with contextlib.suppress(OSError):  # the client is already gone
                    conn.shutdown(socket.SHUT_RDWR)  # its thread wakes up and closes it


def _is_int_in(value: object, allowed: range) -> bool:
    return type(value) is int and value in allowed  # True is an instance of int too


def _actor(caller: Identity) -> str:
    """The audit ``actor`` of a call: ``worker:<attempt ID>`` for either token of an attempt.

    A token that stands for nobody proves no more than the caller's UID does: that is the user's.
    """
    return "user" if caller.attempt_id is None else f"worker:{caller.attempt_id}"


def _call_meta(line: bytes) -> dict[str, object]:
    """What the audit row of a refused request says about the call.

    Such a request parsed, but its method's name and its params may be any text. Only a name in
    the scope table and an ``attempt_id`` that could be one are safe to keep: an integer of any
    size could carry thousands of digits of the caller's choice.
    """
    request = json.loads(line.decode("utf-8"))
    meta = {}
    if request["method"] in rpc.METHOD_SCOPES:
        meta["method"] = request["method"]
    params = request.get("params")
    attempt_id = params.get("attempt_id") if isinstance(params, dict) else None
    if _is_int_in(attempt_id, _STORABLE):
        meta["attempt_id"] = attempt_id
    return meta


def _method(line: bytes) -> str:
    """The method that a request which parsed asks for. It may be any text."""
    return json.loads(line.decode("utf-8"))["method"]


def _log_name(line: bytes) -> str:
    """What the log calls a request that parsed: its method, if that is a known name."""
    name = _method(line)
    return name if rpc.is_known(name) else "an unknown method"
