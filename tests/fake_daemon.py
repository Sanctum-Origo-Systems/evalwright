"""Daemons that misbehave, for the tests of what calls them.

Each listens on a socket path until its ``with`` block ends. None misbehaves for longer than
``GIVE_UP_SECONDS``, so a client that would wait for ever gets a different failure than the one
its test expects, instead of hanging the test.
"""

import contextlib
import socket
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

GIVE_UP_SECONDS = 20
MIB = 1_048_576


class FakeDaemon:
    """Reads one request per connection and hands the connection to ``answer``."""

    def __init__(self, answer: Callable[["FakeDaemon", socket.socket], None]) -> None:
        self._answer = answer
        self.asked = threading.Event()  # a request has arrived
        self.requests: list[bytes] = []  # each line that has arrived
        self.stopped = threading.Event()
        self.sent = 0  # how many bytes ``endless`` got rid of

    def serve(self, listener: socket.socket) -> None:
        while True:
            conn, _ = listener.accept()
            with conn, contextlib.suppress(OSError):  # the client is gone
                if self.stopped.is_set():
                    return
                conn.settimeout(GIVE_UP_SECONDS)
                with conn.makefile("rb") as stream:
                    self.requests.append(stream.readline())
                self.asked.set()
                self._answer(self, conn)


def silent(daemon: FakeDaemon, conn: socket.socket) -> None:
    """Never answer."""
    daemon.stopped.wait(GIVE_UP_SECONDS)


def silent_until_left(daemon: FakeDaemon, conn: socket.socket) -> None:
    """Never answer, but take the next client once this one has given up."""
    conn.recv(1)


def dripping(daemon: FakeDaemon, conn: socket.socket) -> None:
    """Send a byte now and then, and never a whole line."""
    pause = 0.02
    for _ in range(int(GIVE_UP_SECONDS / pause)):
        conn.sendall(b" ")
        if daemon.stopped.wait(pause):
            return


def endless(daemon: FakeDaemon, conn: socket.socket) -> None:
    """Send a line of 64 MiB."""
    for _ in range(64):
        conn.sendall(b" " * MIB)
        daemon.sent += MIB


def saying(answer: bytes) -> Callable[[FakeDaemon, socket.socket], None]:
    """Send ``answer`` as it is, then close."""
    return lambda daemon, conn: conn.sendall(answer)


@contextlib.contextmanager
def fake_daemon(
    path: Path, answer: Callable[[FakeDaemon, socket.socket], None]
) -> Iterator[FakeDaemon]:
    daemon = FakeDaemon(answer)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen()
        thread = threading.Thread(target=daemon.serve, args=(listener,), daemon=True)
        thread.start()
        try:
            yield daemon
        finally:
            daemon.stopped.set()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as last:
                last.connect(str(path))  # it wakes accept()
            thread.join(GIVE_UP_SECONDS)


@contextlib.contextmanager
def full_daemon(path: Path) -> Iterator[None]:
    """A daemon that accepts nobody and whose backlog is full.

    There, connecting waits on Linux and is refused on macOS.
    """
    with contextlib.ExitStack() as stack:
        listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        listener.bind(str(path))
        listener.listen(0)
        give_up = threading.Timer(GIVE_UP_SECONDS, listener.close)
        give_up.daemon = True
        give_up.start()
        stack.callback(give_up.cancel)
        for _ in range(1000):
            client = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            client.setblocking(False)
            try:
                client.connect(str(path))
            except (BlockingIOError, ConnectionRefusedError):
                break
        else:
            raise AssertionError("the backlog never filled up")
        yield
