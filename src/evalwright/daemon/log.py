"""The daemon's log: lines on stderr, and in ``logs/daemon.log`` while the daemon has it open.

SPEC.md#home-folder. Callers log metadata only: the redaction of the file is a second safeguard.

A write to a paused terminal, or to a full pipe that nobody reads, blocks. So from ``open_log`` on,
a thread of its own writes what goes to stderr and stdout, and only that one waits. A process that
isn't a daemon, like a worker, writes its lines directly.
"""

import contextlib
import os
import stat
import sys
import threading
import time
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import TextIO

from evalwright.adapters.redact import redact
from evalwright.core.clock import Clock

LOG_FILE = "logs/daemon.log"  # in the home folder
MAX_BYTES = 1_048_576
LOG_MODE = 0o600
MAX_QUEUED = 1000  # lines, with the one being written
FLUSH_SECONDS = 1.0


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
    global _file, _writer
    if _writer is None:
        _writer = _Writer()
    with _lock:
        _file = _LogFile(home / LOG_FILE, clock)
        _file.open()


def close_log(message: str) -> None:
    """Log ``message``, close the file and ``flush``. No other thread gets a line in after it."""
    global _file
    _to_stderr(message)
    with _lock:
        if _file is not None:
            _file.write(message)
            _file.close()
            _file = None
    flush()


def print_line(line: str, stream: TextIO | None) -> None:
    """Write one line to ``stream``, stdout or stderr, in order with those of ``log``.

    If ``stream`` can't be written, the line is dropped. After ``open_log``, this doesn't block.
    """
    if stream is None:  # it was closed before Python started
        return
    if _writer is None:
        _write(stream, line)
    else:
        _writer.put(stream, line)


def flush() -> None:
    """Wait until every line is written to stdout or stderr, but at most ``FLUSH_SECONDS``."""
    if _writer is not None:
        _writer.wait(FLUSH_SECONDS)


class _Writer:
    """Writes lines in a thread of its own, which starts with the first line."""

    def __init__(self) -> None:
        self._changed = threading.Condition()  # guards the rest
        self._lines: deque[tuple[TextIO, str]] = deque()  # the first one is being written
        self._dropped = 0  # how many lines found the queue full and weren't reported yet
        self._thread: threading.Thread | None = None

    def put(self, stream: TextIO, line: str) -> None:
        """Queue one line, or count it as dropped if the queue is full."""
        with self._changed:
            if len(self._lines) < MAX_QUEUED:
                self._lines.append((stream, line))
            else:
                self._dropped += 1
            if self._thread is None:
                # A daemon thread, so that a write that blocks can't keep the process alive.
                thread = threading.Thread(target=self._run, name="evalwright-log", daemon=True)
                with contextlib.suppress(RuntimeError):  # out of threads: the next line tries again
                    thread.start()
                    self._thread = thread
            self._changed.notify_all()

    def wait(self, seconds: float) -> None:
        """Wait until everything is written, but at most ``seconds``."""
        with self._changed:
            self._changed.wait_for(lambda: not self._pending(), seconds)

    def _pending(self) -> bool:
        return bool(self._lines or self._dropped)

    def _run(self) -> None:
        while True:
            with self._changed:
                self._changed.wait_for(self._pending)
                dropped = 0
                if self._lines:
                    stream, line = self._lines[0]
                else:
                    dropped = self._dropped
                    text = f"lines dropped while the output was blocked: {dropped}: see {LOG_FILE}"
                    stream, line = sys.stderr, _line(text)
            if stream is not None:
                _write(stream, line)
            with self._changed:
                if dropped:
                    self._dropped -= dropped  # more may have been dropped since
                else:
                    self._lines.popleft()
                self._changed.notify_all()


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
_writer: _Writer | None = None  # set by the first ``open_log``, and kept after ``close_log``


def _line(message: str) -> str:
    return f"evalwright: {message}"


def _to_stderr(message: str) -> None:
    print_line(_line(message), sys.stderr)


def _write(stream: TextIO, line: str) -> None:
    """Write one line to ``stream``, or drop it if that fails."""
    line = f"{line}\n"
    with contextlib.suppress(OSError, ValueError):  # ValueError: the stream is closed
        # Past the buffer, if there is one: it would keep a line that failed, and Python would
        # flush it again at exit, fail and exit 120.
        raw = getattr(getattr(stream, "buffer", None), "raw", None)
        # One write, so that lines from two threads don't mix.
        if raw is None:
            stream.write(line)
            stream.flush()
        else:
            data = line.encode()
            # A signal can end a write that blocks after a part of the line. None: nothing of a
            # non-blocking stream could be written.
            while data and (written := raw.write(data)) is not None:
                data = data[written:]
