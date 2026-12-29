"""``evalwright launch``: start a harness in its own process group, with the ID on disk first.

The runner spawns this instead of the harness (SPEC.md, "Who holds a lease"). It execs the
harness only after the pgid file is safely written, so no harness runs without one, and only if
the runner is still alive then, so no harness starts that nobody would stop.
"""

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

PGID_FILE_MODE = 0o600
RUNNER_VARIABLE = "EVALWRIGHT_RUNNER"
"""Holds the runner's PID and start time, written as in the pgid file. It's for the launcher only,
which removes it from the environment before it starts the harness."""


def launch(pgid_file: Path, argv: Sequence[str]) -> int:
    """Become a session leader, record the PID and start time, then exec ``argv``.

    Returns only on failure, always 1. The exec keeps the PID, which is also the group ID.
    If ``RUNNER_VARIABLE`` is set, it is a failure if the runner it names isn't alive.
    """
    runner = os.environ.pop(RUNNER_VARIABLE, None)
    try:
        os.setsid()
        pid = os.getpid()
        _write_in_one_step(pgid_file, f"{pid} {process_start_time(pid)}")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return _fail(f"cannot record the process group in {str(pgid_file)!r}: {error}")
    # Only now that the file is there: the daemon looks at the runner first and at the file
    # second, so if the runner dies after this check, the daemon still finds the harness.
    try:
        if runner is not None and not _names_a_live_process(runner):
            return _fail("the runner has ended, so the harness isn't started")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return _fail(f"cannot tell whether the runner is alive: {error}")
    # Python ignores these, and an ignored signal stays ignored after an exec.
    ignored = [signal.SIGPIPE]
    if hasattr(signal, "SIGXFSZ"):
        ignored.append(signal.SIGXFSZ)
    previous = {number: signal.signal(number, signal.SIG_DFL) for number in ignored}
    try:
        os.execvp(argv[0], argv)
    except OSError as error:
        reason = error.strerror
    except ValueError as error:  # an argument no program can be given, such as one with a NUL byte
        reason = str(error)
    finally:  # reached only if the exec failed
        for number, handler in previous.items():
            signal.signal(number, handler)
    return _fail(f"cannot run {argv[0]!r}: {reason}")


def process_start_time(pid: int) -> int:
    """When a process started, as an integer that tells a reused PID apart.

    The unit differs by platform: clock ticks since boot on Linux, Unix seconds on macOS.
    Compare values only with others from this function on the same machine.
    """
    if sys.platform == "darwin":
        return _start_time_from_ps(pid)
    return _start_time_from_stat(Path(f"/proc/{pid}/stat").read_bytes())


def process_alive(pid: int, started_at: int) -> bool:
    """Whether a process with this PID and start time exists and hasn't ended.

    One that has ended isn't alive, even if it wasn't reaped.
    """
    # The state comes first: if the PID is reused in between, the start time tells.
    state = unless_gone(_process_state, pid)
    if state is None or state.startswith("Z"):
        return False
    return unless_gone(process_start_time, pid) == started_at


def unless_gone[T](look: Callable[[int], T], pid: int) -> T | None:
    """What ``look`` finds out about a process, or None if there is no such process."""
    try:
        return look(pid)
    except (FileNotFoundError, ProcessLookupError):  # Linux; the second if it goes meanwhile
        # On macOS, a missing `ps` would be a FileNotFoundError too, and says nothing about pid.
        if sys.platform == "darwin":
            raise
        return None
    except subprocess.CalledProcessError as error:  # macOS
        if error.returncode != 1:  # `ps` exits with 1 if no process matches
            raise
        return None


def _names_a_live_process(value: str) -> bool:
    """``process_alive`` for a ``<pid> <started_at>``. Raises ``ValueError`` for any other text."""
    pid, started_at = map(int, value.split())
    return process_alive(pid, started_at)


def _process_state(pid: int) -> str:
    """The state of a process, which starts with ``Z`` if it has ended but wasn't reaped."""
    if sys.platform == "darwin":
        done = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=True
        )
        return done.stdout.strip()
    # Field 3 is the first one after the command name, which may itself hold a ")".
    return Path(f"/proc/{pid}/stat").read_text(errors="replace").rpartition(")")[2].split()[0]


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


def _write_in_one_step(path: Path, text: str) -> None:
    """Put a synced file holding ``text`` at ``path``, which never shows it empty or partial.

    A symlink at ``path`` is replaced, not followed. If this raises, the temporary file is gone
    and ``path`` is as it was, unless only the last step, syncing the folder, failed.
    """
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    # Opened first, so that a folder that can't be opened fails before anything changes.
    folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temporary, flags, PGID_FILE_MODE)
        try:
            with open(fd, "w", encoding="ascii") as file:
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        except BaseException:
            with contextlib.suppress(OSError):  # the first error is the one to report
                os.unlink(temporary)
            raise
        os.fsync(folder)
    finally:
        os.close(folder)


def _fail(message: str) -> int:
    print(f"evalwright launch: {message}", file=sys.stderr)
    return 1
