"""The daemon's real ``Spawner``: it starts workers, and looks at and signals real processes.

SPEC.md#leases-retries-and-caps.
"""

import contextlib
import ctypes
import itertools
import os
import struct
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import IO

from evalwright.cli.launch import process_alive, process_start_time, unless_gone
from evalwright.core.types import Attempt, Task
from evalwright.daemon.leases import MAX_PID
from evalwright.worker.context import write_context
from evalwright.worker.runner import AttemptContext

# Only the daemon's own git and ssh may use the agent (SPEC.md#gitlab-driver).
_AGENT_VARIABLES = frozenset({"SSH_AUTH_SOCK", "SSH_AGENT_PID"})

# From macOS's <sys/sysctl.h>.
_CTL_KERN = 1
_KERN_BOOTTIME = 21
_KERN_PROCARGS2 = 49

ContextBuilder = Callable[[Task, Attempt, str, str], AttemptContext]
"""Takes the arguments of ``Spawner.spawn``. The scheduler's transaction is open while it runs, so
it must not use the database."""


class ProcessSpawner:
    """Starts ``python -m evalwright.worker`` as a plain child, in the daemon's process group.

    The worker gets its context on stdin, the runner token included, which goes nowhere else.
    With ``debug``, a worker that ends early prints its stack trace too. ``popen`` is for tests.
    """

    def __init__(
        self,
        build_context: ContextBuilder,
        socket_path: Path,
        *,
        debug: bool = False,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    ) -> None:
        self._build_context = build_context
        self._socket_path = socket_path
        # An argument, not a variable, so that the harness never sees it.
        self._argv = [sys.executable, "-m", "evalwright.worker", *(["--debug"] if debug else [])]
        self._popen = popen
        # The runners started here, by PID, until they're seen to have ended. Until then nobody
        # reaps them, so their PIDs aren't reused.
        self._runners: dict[int, subprocess.Popen] = {}

    def spawn(self, task: Task, attempt: Attempt, runner_token: str, bridge_token: str) -> int:
        """Start the attempt's runner and return its PID, without waiting for it to read.

        If this raises, there is no runner: none was started, or it has been killed and reaped.
        """
        # Nobody asks again about a runner that has finished, so it would stay a zombie.
        self._runners = {pid: one for pid, one in self._runners.items() if one.poll() is None}
        ctx = self._build_context(task, attempt, runner_token, bridge_token)
        data = write_context(ctx, self._socket_path)
        runner = self._popen(self._argv, stdin=subprocess.PIPE, env=_runner_env())
        try:
            # A pipe may hold less than the context, so writing here could block the daemon.
            threading.Thread(target=_write, args=(runner.stdin, data), daemon=True).start()
            self._runners[runner.pid] = runner
        except BaseException:
            runner.kill()
            runner.wait()
            with contextlib.suppress(OSError):
                runner.stdin.close()
            raise
        return runner.pid

    def process_started_at(self, pid: int) -> int | None:
        """The start time of the process with this PID, or None if there is none.

        One that has ended but wasn't reaped still has its start time.
        """
        return unless_gone(process_start_time, pid)

    def process_alive(self, pid: int, started_at: int) -> bool:
        """Whether a process with this PID and start time exists and hasn't ended.

        A runner started here that has ended is reaped.
        """
        runner = self._runners.get(pid)
        if runner is not None and runner.poll() is not None:
            del self._runners[pid]
            return False
        return process_alive(pid, started_at)

    def group_gone(self, pgid: int) -> bool:
        """Whether no process is left in this process group. If that's unclear, it isn't gone.

        The system can't be asked about an ID above ``MAX_PID``, so that is unclear too.
        """
        if pgid > MAX_PID:
            return False
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return False

    def group_has_tmpdir(self, pgid: int, tmpdir: Path) -> bool:
        """Whether a process in this group was started with ``tmpdir`` as its ``TMPDIR``.

        One that has ended or whose environment can't be read doesn't count. Raises ``OSError`` or
        ``subprocess.SubprocessError`` if the processes can't be listed.
        """
        return any(_has_tmpdir(pid, tmpdir) for pid in _pids() if _is_in_group(pid, pgid))

    def restarted_since(self, at: int) -> bool:
        """Whether the computer was started after ``at``, in Unix seconds.

        Raises ``OSError`` or ``ValueError`` if the time of the boot can't be found out.
        """
        return at < _boot_time()

    def signal(self, pid_or_pgid: int, sig: int, group: bool) -> None:
        """Send ``sig`` to a process or, if ``group``, to a whole process group.

        A target that is gone or may not be signalled is not an error. Raises ``ValueError``,
        sending nothing, for an ID below 2 or above ``MAX_PID`` and for the daemon's own group.
        """
        # To the system, IDs below 2 mean init, the caller's own group or every process.
        if not 2 <= pid_or_pgid <= MAX_PID or (group and pid_or_pgid == os.getpgrp()):
            raise ValueError(f"refusing to signal {pid_or_pgid}")
        send = os.killpg if group else os.kill
        with contextlib.suppress(ProcessLookupError, PermissionError):
            send(pid_or_pgid, sig)


def _pids() -> list[int]:
    """The ID of every process."""
    if sys.platform == "darwin":
        done = subprocess.run(
            ["ps", "-A", "-o", "pid="], capture_output=True, text=True, check=True
        )
        return [int(pid) for pid in done.stdout.split()]
    return [int(name) for name in os.listdir("/proc") if name.isdecimal()]


def _is_in_group(pid: int, pgid: int) -> bool:
    try:
        return os.getpgid(pid) == pgid
    except ProcessLookupError:  # it has just ended
        return False


def _has_tmpdir(pid: int, tmpdir: Path) -> bool:
    """Whether the process has ``tmpdir`` as its ``TMPDIR``, by this or another path to its home.

    Only the home is resolved: the harness can put links in place of the folders of its task.
    """
    entry = _tmpdir_entry(pid)
    if entry is None:
        return False
    found = Path(os.fsdecode(entry.removeprefix(b"TMPDIR=")))
    if found == tmpdir:
        return True
    try:
        return (
            found.is_absolute()
            and found.parts[-4:] == tmpdir.parts[-4:]  # tasks/<id>/work/tmp
            and os.path.samefile(found.parents[3], tmpdir.parents[3])
        )
    except OSError:  # one of them isn't there
        return False


def _tmpdir_entry(pid: int) -> bytes | None:
    """The process's ``TMPDIR=<value>``, or None if it has none or that isn't known.

    The rest of the environment may hold secrets, so it goes nowhere from here.
    """
    try:
        environment = _environment(pid)
    except OSError:  # it has ended, or it may not be looked at
        return None
    return next((entry for entry in environment if entry.startswith(b"TMPDIR=")), None)


def _environment(pid: int) -> list[bytes]:
    """The ``NAME=value`` entries that the process was started with."""
    if sys.platform == "darwin":
        # Not from `ps -E`: it puts blanks between the entries, and a path may hold some too.
        size = os.sysconf("SC_ARG_MAX")
        return _environment_from_procargs(_sysctl(_CTL_KERN, _KERN_PROCARGS2, pid, size=size))
    return Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")


def _environment_from_procargs(data: bytes) -> list[bytes]:
    """The environment in macOS's ``KERN_PROCARGS2``.

    That is the number of arguments as a C int, the program's path, some NUL bytes, then each
    argument and each entry of the environment with a NUL byte after it. An empty entry is the end.
    """
    arguments = int.from_bytes(data[:4], sys.byteorder)
    _, _, rest = data[4:].partition(b"\0")
    entries = rest.lstrip(b"\0").split(b"\0")[arguments:]
    return list(itertools.takewhile(bool, entries))


def _boot_time() -> int:
    """When the computer was started, in Unix seconds by its present clock."""
    if sys.platform == "darwin":
        # A struct timeval, which starts with the seconds as a 64-bit integer.
        [seconds] = struct.unpack_from("=q", _sysctl(_CTL_KERN, _KERN_BOOTTIME, size=16))
        return seconds
    for line in Path("/proc/stat").read_text().splitlines():
        if line.startswith("btime "):
            return int(line.split()[1])
    raise ValueError("no btime in /proc/stat")


def _sysctl(*name: int, size: int) -> bytes:
    """What macOS's ``sysctl(3)`` has under this name, up to ``size`` bytes."""
    libc = ctypes.CDLL(None, use_errno=True)
    numbers = (ctypes.c_int * len(name))(*name)
    buffer = ctypes.create_string_buffer(size)
    length = ctypes.c_size_t(size)
    failed = libc.sysctl(
        numbers,
        ctypes.c_uint(len(name)),
        buffer,
        ctypes.byref(length),
        None,
        ctypes.c_size_t(0),
    )
    if failed:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))
    return buffer.raw[: length.value]


def _runner_env() -> dict[str, str]:
    """The daemon's environment without the SSH agent."""
    env = {name: value for name, value in os.environ.items() if name not in _AGENT_VARIABLES}
    # Without this, `python -m` would import from the daemon's current folder first.
    env["PYTHONSAFEPATH"] = "1"
    return env


def _write(stdin: IO[bytes], data: bytes) -> None:
    """Write the context and close stdin, whatever happens.

    An error is dropped. The runner has ended, or it gets a cut-off context, which it refuses.
    Either way it is dead soon, and the next tick ends the attempt.
    """
    with contextlib.suppress(OSError), stdin:
        stdin.write(data)
