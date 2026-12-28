"""The daemon's log: lines on stderr."""

import contextlib
import sys


def log(message: str) -> None:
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
