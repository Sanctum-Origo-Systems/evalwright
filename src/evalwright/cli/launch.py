"""``evalwright launch``: start a harness in its own process group, with the ID on disk first.

The runner spawns this instead of the harness (SPEC.md, "Who holds a lease"). It execs the
harness only after the pgid file is safely written, so no harness runs without one.
"""

import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path


def launch(pgid_file: Path, argv: Sequence[str]) -> int:
    """Become a session leader, record the PID and start time, then exec ``argv``.

    Returns only on failure, always 1. The exec keeps the PID, which is also the group ID.
    """
    try:
        os.setsid()
        pid = os.getpid()
        _write_synced(pgid_file, f"{pid} {process_start_time(pid)}")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return _fail(f"cannot record the process group in {str(pgid_file)!r}: {error}")
    try:
        os.execvp(argv[0], argv)
    except OSError as error:
        return _fail(f"cannot run {argv[0]!r}: {error.strerror}")
    except ValueError as error:  # an argument no program can be given, such as one with a NUL byte
        return _fail(f"cannot run {argv[0]!r}: {error}")


def process_start_time(pid: int) -> int:
    """When a process started, as an integer that tells a reused PID apart.

    The unit differs by platform: clock ticks since boot on Linux, Unix seconds on macOS.
    Compare values only with others from this function on the same machine.
    """
    if sys.platform == "darwin":
        return _start_time_from_ps(pid)
    return _start_time_from_stat(Path(f"/proc/{pid}/stat").read_bytes())


def _start_time_from_stat(stat: bytes) -> int:
    """Field 22 of a ``/proc/<pid>/stat`` line.

    Field 2 is the command name in parentheses and may itself hold spaces and ``)``, so the
    fields are counted from the last ``)``: the first one after it is field 3.
    """
    fields = stat.rpartition(b")")[2].split()
    if len(fields) < 20:
        raise ValueError("unexpected /proc stat line")
    return int(fields[19])


def _start_time_from_ps(pid: int) -> int:
    """``ps``'s start time, which is local time in the C locale's format, as Unix seconds."""
    done = subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(pid)],
        env={**os.environ, "LC_ALL": "C"},
        capture_output=True,
        text=True,
        check=True,
    )
    return int(time.mktime(time.strptime(done.stdout.strip(), "%a %b %d %H:%M:%S %Y")))


def _write_synced(path: Path, text: str) -> None:
    with open(path, "w", encoding="ascii") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())


def _fail(message: str) -> int:
    print(f"evalwright launch: {message}", file=sys.stderr)
    return 1
