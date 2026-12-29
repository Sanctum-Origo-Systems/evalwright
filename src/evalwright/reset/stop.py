"""No daemon on the home during a reset: end the running one, then keep every other one out.

``stop_daemon`` comes first, ``keep_daemons_out`` second. A daemon may start in between, and the
second then refuses. Neither starts a daemon. Both refuse while another reset is in one of them.
"""

import fcntl
import os
import signal
import socket
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from evalwright.cli.client import _connect
from evalwright.cli.launch import process_alive, process_start_time, unless_gone
from evalwright.config.load import Config
from evalwright.daemon.listener import LOCK_MODE, bind_listener
from evalwright.daemon.peer import peer_pid, peer_uid
from evalwright.reset.checks import _refusal, check_containment
from evalwright.reset.plan import ResetRefused

_CONNECT_SECONDS = 5.0
_POLL_SECONDS = 0.1  # between two looks at a process that is ending

_BY_HAND = "stop the daemon by hand, then try again"
# What the functions of cli/launch.py raise if they can't find out about a process.
_LOOK_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


def stop_daemon(
    config: Config, *, timeout_s: float = 30, pid_of: Callable[[socket.socket], int] = peer_pid
) -> None:
    """End the daemon that listens on the home's socket, and return once its process has ended.

    Returns at once if there is none. ``pid_of`` reads the daemon's PID from a socket that is
    connected to it. The daemon gets one SIGTERM and never a SIGKILL. Raises ``ResetRefused`` if its
    PID can't be found or another reset works on the home, and then signals nothing, or if it hasn't
    ended after ``timeout_s``.
    """
    path = config.socket_path()
    with _only_reset(config) as home_exists:
        if not home_exists:
            return
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            try:
                _connect(sock, path, time.monotonic() + _CONNECT_SECONDS)
            except (FileNotFoundError, ConnectionRefusedError):
                return
            except OSError as error:
                # A timeout has no strerror, and the one of ``_connect`` no text at all.
                reason = error.strerror or str(error) or "timed out"
                raise _refusal(
                    f"cannot connect to the socket {path}: {reason}", _BY_HAND
                ) from error
            pid = _daemon_pid(sock, path, pid_of)
        try:
            started_at = unless_gone(process_start_time, pid)
        except _LOOK_ERRORS as error:
            raise _refusal(
                f"can't tell when the daemon on {path} (PID {pid}) started "
                f"({type(error).__name__})",
                _BY_HAND,
            ) from error
        if started_at is not None:  # else it has just ended
            _end(pid, started_at, timeout_s)


@contextmanager
def keep_daemons_out(config: Config) -> Iterator[None]:
    """Hold the home's socket and the lock of its database, so that no daemon works on the home.

    Raises ``ResetRefused`` if the database is really outside the home, another reset works on the
    home or a daemon still has the database's lock, and what ``bind_listener`` does if the socket
    can't be had. At the end the socket file is gone. The two lock files stay: deleting one would
    let two daemons run.
    """
    check_containment(config, ())  # first: the lock file is made next to the database
    path = config.socket_path()
    with _only_reset(config):  # without a home, ``bind_listener`` raises
        # The socket itself, not just its lock: a daemon opens the database before it waits for
        # that lock, and would go on with the deleted one. With the socket taken, it exits.
        listener = bind_listener(path)
        bound = lock = None
        try:
            bound = path.lstat()
            lock = _lock_database(config.db_path())
            yield
        finally:
            try:
                # Before the listener closes: after that, the file could be a daemon's.
                _remove_socket(path, bound)
            finally:
                listener.close()
                if lock is not None:
                    os.close(lock)


@contextmanager
def _only_reset(config: Config) -> Iterator[bool]:
    """Lock the home's folder. Refuses if another reset has it. Yields False if there is no folder.

    A reset listens on the socket too, so without this the next one would take it for the daemon
    and end it. Locked before the socket is looked at, and no file is made.
    """
    try:
        fd = os.open(config.home, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        fd = None
    except OSError as error:
        raise _refusal(
            f"cannot open the home {config.home}: {error.strerror}",
            "check it and its permissions",
        ) from error
    if fd is None:
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise _refusal(
                f"another reset works on the home {config.home}",
                "wait until it has ended, then try again",
            ) from error
        except OSError as error:
            raise _refusal(
                f"cannot lock the home {config.home}: {error.strerror}",
                "check that its file system supports locks",
            ) from error
        yield True
    finally:
        os.close(fd)


def _remove_socket(path: Path, bound: os.stat_result | None) -> None:
    """Remove the socket file, unless the one at ``path`` is no longer ``bound``.

    If the home is a link that was turned to another home, it is the socket of that one's daemon.
    """
    try:
        if bound is None or os.path.samestat(path.lstat(), bound):
            path.unlink()
    except FileNotFoundError:
        pass


def _daemon_pid(sock: socket.socket, path: Path, pid_of: Callable[[socket.socket], int]) -> int:
    """The PID of the daemon that ``sock`` is connected to. Refuses if there is any doubt."""
    try:
        uid, pid = peer_uid(sock), pid_of(sock)
    except Exception as error:  # whatever it is, the PID isn't known
        raise _unknown_pid(path, type(error).__name__) from error
    if uid != os.geteuid():
        raise _unknown_pid(path, "it runs as another user")
    if pid < 2 or pid == os.getpid():
        raise _unknown_pid(path, f"the system says {pid}")
    return pid


def _unknown_pid(path: Path, reason: str) -> ResetRefused:
    return _refusal(f"can't find the PID of the daemon on {path} ({reason})", _BY_HAND)


def _end(pid: int, started_at: int, timeout_s: float) -> None:
    """Send SIGTERM once and wait until the process has ended.

    Its socket says too little: a daemon removes that first, and its scheduler may still start a
    worker after that.
    """
    daemon = f"the daemon (PID {pid})"
    deadline = time.monotonic() + timeout_s
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError as error:
        raise _refusal(f"cannot stop {daemon}: {error.strerror}", _BY_HAND) from error
    while _alive(pid, started_at, daemon):
        left = deadline - time.monotonic()
        if left <= 0:
            raise _refusal(
                f"{daemon} hasn't ended {timeout_s:g} s after SIGTERM",
                "wait until it has ended or end it by hand, then try again",
            )
        time.sleep(min(_POLL_SECONDS, left))


def _alive(pid: int, started_at: int, daemon: str) -> bool:
    try:
        return process_alive(pid, started_at)
    except _LOOK_ERRORS as error:
        raise _refusal(
            f"can't tell whether {daemon} has ended ({type(error).__name__})", _BY_HAND
        ) from error


def _lock_database(database: Path) -> int | None:
    """Take the lock that a daemon's scheduler keeps until its process ends, without waiting.

    Closing the returned descriptor releases it. None if there is no database: then no lock file
    is made either.
    """
    lock_path = f"{database}.lock"
    try:
        try:
            database.stat()
        except FileNotFoundError:
            return None
        # Opened as in ``_lock`` of daemon/listener.py, which would wait for the lock.
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, LOCK_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(fd)
            raise
    except BlockingIOError as error:
        raise _refusal(
            f"a daemon still works on the database {database}: it holds {lock_path}",
            "wait until it has ended or stop it by hand, then try again",
        ) from error
    except OSError as error:
        raise _refusal(
            f"cannot lock {lock_path}: {error.strerror}",
            "check its folder and permissions, and that it is not a symlink",
        ) from error
    return fd
