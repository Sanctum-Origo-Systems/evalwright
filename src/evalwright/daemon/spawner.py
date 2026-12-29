"""The daemon's real ``Spawner``: it starts workers, and looks at and signals real processes.

SPEC.md#leases-retries-and-caps.
"""

import contextlib
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import IO

from evalwright.cli.launch import process_start_time
from evalwright.core.types import Attempt, Task
from evalwright.daemon.leases import MAX_PID
from evalwright.worker.context import write_context
from evalwright.worker.runner import AttemptContext

# Only the daemon's own git and ssh may use the agent (SPEC.md#gitlab-driver).
_AGENT_VARIABLES = frozenset({"SSH_AUTH_SOCK", "SSH_AGENT_PID"})

ContextBuilder = Callable[[Task, Attempt, str, str], AttemptContext]
"""Takes the arguments of ``Spawner.spawn``. The scheduler's transaction is open while it runs, so
it must not use the database."""


class ProcessSpawner:
    """Starts ``python -m evalwright.worker`` as a plain child, in the daemon's process group.

    The worker gets its context on stdin, the runner token included, which goes nowhere else.
    ``popen`` is for tests.
    """

    def __init__(
        self,
        build_context: ContextBuilder,
        socket_path: Path,
        *,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    ) -> None:
        self._build_context = build_context
        self._socket_path = socket_path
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
        runner = self._popen(
            [sys.executable, "-m", "evalwright.worker"], stdin=subprocess.PIPE, env=_runner_env()
        )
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
        return _unless_gone(process_start_time, pid)

    def process_alive(self, pid: int, started_at: int) -> bool:
        """Whether a process with this PID and start time exists and hasn't ended.

        A runner started here that has ended is reaped.
        """
        runner = self._runners.get(pid)
        if runner is not None and runner.poll() is not None:
            del self._runners[pid]
            return False
        # The state comes first: if the PID is reused in between, the start time tells.
        state = _unless_gone(_process_state, pid)
        if state is None or state.startswith("Z"):
            return False
        return self.process_started_at(pid) == started_at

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


def _unless_gone[T](look: Callable[[int], T], pid: int) -> T | None:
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


def _process_state(pid: int) -> str:
    """The state of a process, which starts with ``Z`` if it has ended but wasn't reaped."""
    if sys.platform == "darwin":
        done = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=True
        )
        return done.stdout.strip()
    # Field 3 is the first one after the command name, which may itself hold a ")".
    return Path(f"/proc/{pid}/stat").read_text(errors="replace").rpartition(")")[2].split()[0]
