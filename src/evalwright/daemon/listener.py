"""The daemon's listening socket: one Unix socket, bound so that only its owner can connect.

Accepting connections, checking peers and removing the socket file at shutdown are the server's
job.
"""

import fcntl
import os
import socket
import stat
import sys
from pathlib import Path

from evalwright.config.load import socket_path_ok

SOCKET_MODE = 0o600
LOCK_MODE = 0o600

# Without a timeout, connecting to a listener whose backlog is full would block on Linux.
_PROBE_TIMEOUT_SECONDS = 1.0


class DaemonStartError(Exception):
    """The daemon can't start. The message says what failed, then how to fix it."""


class DaemonRunningError(DaemonStartError):
    """Another daemon already listens on the socket."""


def bind_listener(path: Path) -> socket.socket:
    """A listening ``AF_UNIX`` stream socket at ``path``, whose file has mode 0600.

    A socket file that nothing listens on is replaced. Raises ``DaemonRunningError`` if something
    does listen on it, and ``DaemonStartError`` if the path is too long for the platform, holds
    anything else or can't be bound. Neither changes what is at ``path``.

    Daemons that start together take turns through a lock file next to the socket, which stays.
    """
    check = socket_path_ok(path, sys.platform)
    if not check.ok:
        raise DaemonStartError(f"config: {check.hint}")
    # Held from the probe until the socket listens: before that, another daemon would take the
    # socket for a stale one and replace it.
    lock = _lock(path)
    try:
        if _is_stale(path):
            path.unlink()
        return _listen(path)
    except OSError as error:
        raise DaemonStartError(
            f"cannot bind the socket {path}: {_reason(error)}: check its folder and permissions"
        ) from error
    finally:
        os.close(lock)


def _lock(path: Path) -> int:
    """Wait for the lock on the socket ``path``. Closing the returned descriptor releases it."""
    lock_path = f"{path}.lock"
    try:
        # Never delete the lock file: a daemon could then lock a new file while another still
        # holds the deleted one, and both would replace the socket.
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, LOCK_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            raise
    except OSError as error:
        raise DaemonStartError(
            f"cannot lock {lock_path}: {_reason(error)}: "
            "check its folder and permissions, and that it is not a symlink"
        ) from error
    return fd


def _is_stale(path: Path) -> bool:
    """Whether ``path`` is a socket file without a listener. False if nothing is there."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(mode):
        raise DaemonStartError(
            f"{path} exists and is not a socket: "
            "move it away, or set socket: in config.yaml to another path"
        )
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(_PROBE_TIMEOUT_SECONDS)
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            return True
        except OSError as error:
            raise DaemonStartError(
                f"cannot tell whether a daemon is running on {path}: {_reason(error)}: "
                "check that socket and its permissions"
            ) from error
    raise DaemonRunningError(f"a daemon is already running on {path}: stop it first")


def _listen(path: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(path))
        # Before listen, so that nobody can connect while the file still has the umask's mode.
        os.chmod(path, SOCKET_MODE)
        sock.listen()
    except BaseException:
        sock.close()
        raise
    return sock


def _reason(error: OSError) -> str:
    return error.strerror or str(error)  # a timeout has no strerror
