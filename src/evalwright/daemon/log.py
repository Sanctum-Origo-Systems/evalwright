"""The daemon's log: lines on stderr, and in ``logs/daemon.log`` while the daemon has it open.

SPEC.md#home-folder. Callers log metadata only: the redaction of the file is a second safeguard.
"""

import contextlib
import os
import stat
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from evalwright.adapters.redact import redact
from evalwright.core.clock import Clock

LOG_FILE = "logs/daemon.log"  # in the home folder
MAX_BYTES = 1_048_576
LOG_MODE = 0o600


def log(message: str) -> None:
    """Write one line to stderr, and to the log file if it is open.

    A place that can't be written doesn't get the line. Nothing is raised.
    """
    _to_stderr(message)
    with _lock:
        if _file is not None:
            _file.write(message)


def open_log(home: Path, clock: Clock) -> None:
    """From now on, ``log`` writes to ``logs/daemon.log`` in ``home`` too, with ``clock``'s time.

    Only for a daemon that holds the socket of ``home``. A file that can't be opened is reported on
    stderr, and tried again at each line.
    """
    global _file
    with _lock:
        _file = _LogFile(home / LOG_FILE, clock)
        _file.open()


def close_log(message: str) -> None:
    """Log ``message`` and close the file. No other thread gets a line in after it."""
    global _file
    _to_stderr(message)
    with _lock:
        if _file is not None:
            _file.write(message)
            _file.close()
            _file = None


class _LogFile:
    """The file at ``path``, and ``<path>.1`` with the older lines. Not safe for threads."""

    def __init__(self, path: Path, clock: Clock) -> None:
        self._path = path
        self._clock = clock
        # Kept open: a line about a lack of file descriptors couldn't open the file.
        self._fd: int | None = None
        self._failed = False  # whether the last try failed, which has been reported

    def open(self) -> None:
        with self._reported():
            self._open()

    def write(self, message: str) -> None:
        """Add one line, in a new file if this one would grow past ``MAX_BYTES``."""
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._clock.now()))
        line = f"{at} {_line(redact(message))}\n".encode(errors="backslashreplace")
        with self._reported():
            if not self._is_at_path():
                self._open()
            size = os.fstat(self._fd).st_size
            if size and size + len(line) > MAX_BYTES:
                os.replace(self._path, f"{self._path}.1")
                self._open()
                size = 0
            self._append(line, size)

    def close(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            with contextlib.suppress(OSError):
                os.close(fd)

    @contextlib.contextmanager
    def _reported(self) -> Iterator[None]:
        """Report an ``OSError`` on stderr instead of raising it, once until a try succeeds."""
        try:
            yield
        except OSError as error:
            if not self._failed:
                reason = error.strerror or type(error).__name__
                _to_stderr(f"cannot write {LOG_FILE}: {reason}: check it and its folder")
            self._failed = True
        else:
            self._failed = False

    def _open(self) -> None:
        self.close()
        # Without O_NONBLOCK, opening a FIFO would wait for a reader.
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        flags |= os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(self._path, flags, LOG_MODE)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(None, "not a regular file")
            os.fchmod(fd, LOG_MODE)  # it may be there already, with another mode
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def _is_at_path(self) -> bool:
        """Whether the open file is still the one at the path.

        It isn't if the user deleted it, or if a new daemon has rotated it: this one gives up the
        socket before its last line. Moving the new daemon's file away would lose the older lines.
        """
        if self._fd is None:
            return False
        try:
            return os.path.samestat(os.fstat(self._fd), os.lstat(self._path))
        except FileNotFoundError:
            return False

    def _append(self, line: bytes, size: int) -> None:
        """Write the whole line, or leave the file at its ``size``."""
        try:
            while line:
                line = line[os.write(self._fd, line) :]
        except OSError:
            # A full disk may have taken a part, which the next line would be added to.
            with contextlib.suppress(OSError):
                os.ftruncate(self._fd, size)
            raise


_lock = threading.Lock()  # guards _file and what it does
_file: _LogFile | None = None


def _line(message: str) -> str:
    return f"evalwright: {message}"


def _to_stderr(message: str) -> None:
    """Write one line to stderr, or drop it if stderr can't be written."""
    line = f"{_line(message)}\n"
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
