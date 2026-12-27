"""The daemon's serve loop: it accepts connections, checks who is calling and answers requests.

``listener.py`` binds the socket, ``peer.py`` reads the caller's UID and ``rpc.py`` holds the
protocol. This module joins them and writes the ``refused`` audit rows that ``rpc.py`` can't.
"""

import contextlib
import errno
import json
import os
import selectors
import signal
import socket
import sys
import threading
from collections.abc import Callable

from evalwright.config.load import Config
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode
from evalwright.core.types import Identity, IdentityKind
from evalwright.daemon import peer, rpc
from evalwright.daemon.listener import bind_listener
from evalwright.store import db
from evalwright.store.base import Store
from evalwright.store.repo import append_audit, transaction

MAX_CONNECTIONS = 16
STOP_SIGNALS = frozenset({signal.SIGINT, signal.SIGTERM})

# What accept() fails with while the process or the system is out of file descriptors or memory.
_SHORTAGES = frozenset({errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM})
RETRY_SECONDS = 1.0  # the wait before the next accept() during a shortage

# The caller without a token. It has no row in ``identities``.
_UNSIGNED_USER = Identity(
    id=0,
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


class Daemon:
    """Serves the API on ``config.socket_path()``. An instance serves once.

    Every call is made as the unsigned ``user``: looking up a worker's token isn't built yet.

    ``store`` is for the methods to come. Its SQLite connection only works in the thread that
    opened it, so the audit rows written here go through connections of their own to
    ``config.db_path()``, whose schema must already be migrated.
    """

    def __init__(
        self,
        config: Config,
        store: Store,
        clock: Clock,
        *,
        peer_uid: Callable[[socket.socket], int] = peer.peer_uid,
    ) -> None:
        self._config = config
        self._store = store
        self._clock = clock
        self._peer_uid = peer_uid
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
                _log(f"accept failed: {errno.errorcode[error.errno]}: will keep trying")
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
            _log(f"thread start failed: {type(error).__name__}: closed the connection")
            self._release(conn)

    def _is_same_user(self, conn: socket.socket) -> bool:
        """Whether the peer has this process's UID. A foreign one is audited."""
        try:
            if self._peer_uid(conn) == os.geteuid():
                return True
            self._audit_refusal("core", {"reason": "peer_uid"})
        except Exception as error:  # whatever went wrong, refuse the peer and keep serving
            _log(f"peer check failed: {type(error).__name__}: closed the connection")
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
        try:
            response = rpc.handle_line(line, _UNSIGNED_USER)
            error = response.get("error")
            if error and error["code"] == ErrorCode.FORBIDDEN_SCOPE:
                method = _method_name(line)
                self._audit_refusal("user", {"reason": "forbidden_scope", "method": method})
            return json.dumps(response, allow_nan=False).encode() + b"\n"
        except Exception as bug:
            # Neither the message nor the params, which may be private.
            _log(f"{_method_name(line)} failed: {type(bug).__name__}: closed the connection")
            return None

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


def _method_name(line: bytes) -> str:
    """The method of a request that was refused by scope or reached its handler.

    Such a request parsed, and its method is a known name, so it's safe to log and audit.
    """
    return json.loads(line.decode("utf-8"))["method"]


def _log(message: str) -> None:
    """Write one line to stderr, or drop it if stderr can't be written."""
    line = f"evalwright: {message}\n"
    stream = sys.stderr
    if stream is None:  # it was closed before Python started
        return
    with contextlib.suppress(OSError, ValueError):  # ValueError: the stream is closed
        # Past the buffer, if there is one: it would keep a line that failed, and Python would
        # flush it again at exit, fail and exit 120.
        raw = getattr(getattr(stream, "buffer", None), "raw", None)
        # One write, so that lines from two threads don't mix.
        if raw is None:
            stream.write(line)
        else:
            raw.write(line.encode())
