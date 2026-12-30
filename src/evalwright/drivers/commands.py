"""Runs ``git`` and ``ssh`` for the drivers of real hosts, confined as SPEC.md says.

SPEC.md#gitlab-driver has the rules, and SPEC.md#github-driver what is different over HTTPS.
Nothing else in the drivers starts a process. This module decides the arguments that confine the
two programs, their environment and their end. It knows nothing about merge requests.
"""

import contextlib
import io
import itertools
import math
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import BinaryIO, Literal

from evalwright.core.clock import Clock

Kind = Literal["exit", "missing", "timeout", "folder", "memory", "output", "closed"]
Transport = Literal["ssh", "https"]

_PASSED_ON: dict[Transport, tuple[str, ...]] = {
    "ssh": ("PATH", "HOME", "USER", "LOGNAME", "LANG", "TMPDIR", "SSH_AUTH_SOCK"),
    "https": ("PATH", "LANG", "TMPDIR"),
}

_SSH = (
    "ssh",
    *("-o", "BatchMode=yes"),
    *("-o", "StrictHostKeyChecking=yes"),
    # On by default, it adds every further key that a known host announces to known_hosts.
    *("-o", "UpdateHostKeys=no"),
    # Never opens a shared connection, which could outlive the group. One that is open is used.
    *("-o", "ControlMaster=no"),
    *("-o", "ConnectTimeout=15"),
    *("-o", "ForwardAgent=no"),
    *("-o", "ClearAllForwardings=yes"),
)
_SSH_FAILED = 255  # ssh's own failure; any other code comes from the host

_GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_NO_LAZY_FETCH": "1",
}
_TRANSPORT_ENV: dict[Transport, dict[str, str]] = {
    "ssh": {
        "GIT_ALLOW_PROTOCOL": "ssh",
        # git runs this through a shell, so it's a constant. No word of it needs quotes.
        "GIT_SSH_COMMAND": " ".join(_SSH),
    },
    "https": {
        "GIT_ALLOW_PROTOCOL": "https",
        # git reads a login for the host from ~/.netrc, even without a credential helper.
        "HOME": "/nonexistent",
    },
}
_GIT_CONFIG = (
    # Without it, git reads a file under HOME, even when it reads no config there.
    *("-c", "core.attributesFile=/dev/null"),
    *("-c", "core.hooksPath=/dev/null"),
    *("-c", "credential.helper="),
    *("-c", "gc.auto=0"),
    *("-c", "maintenance.auto=false"),
    *("-c", "submodule.recurse=false"),
)
_TRANSPORT_CONFIG: dict[Transport, tuple[str, ...]] = {
    "ssh": (),
    "https": ("-c", "http.followRedirects=false"),  # no other host is asked
}

_PROC = "/proc"
_PS = "/bin/ps"
_PS_EVERY_S = 0.5  # it lists every process of the system
_PS_TIMEOUT_S = 5


class CommandError(Exception):
    """A command that failed or was ended. It never says which one, or what it printed.

    ``exit_code`` is only set for ``exit``. As in ``subprocess``, it's negative for a signal.
    """

    def __init__(self, kind: Kind, exit_code: int | None = None) -> None:
        super().__init__(kind, exit_code)
        self.kind = kind
        self.exit_code = exit_code

    def __str__(self) -> str:
        return self.kind if self.exit_code is None else f"{self.kind} {self.exit_code}"


class Budget:
    """One time limit that several commands share, and a limit on what they put in ``folder``.

    The time starts now. Without a ``folder``, ``max_bytes`` means nothing.

    ``max_memory`` is in bytes, for each command with all its children. ``Commands`` looks at it
    every ``poll_s``, and on macOS at most twice a second. So a command can pass it for a moment,
    and one that ends before the next look isn't noticed.
    """

    def __init__(
        self,
        clock: Clock,
        seconds: int,
        *,
        folder: Path | None = None,
        max_bytes: int = 0,
        max_memory: int = 3 << 30,
    ) -> None:
        self._clock = clock
        self._ends_at = clock.monotonic_ms() + seconds * 1000
        self._folder = folder
        self._max_bytes = max_bytes
        self.max_memory = max_memory

    def exceeded(self) -> Kind | None:
        """The limit that is passed: ``timeout``, ``folder`` or none.

        Not ``memory``: that is a limit on one command, and this knows none.
        """
        if self._clock.monotonic_ms() >= self._ends_at:
            return "timeout"
        return "folder" if self.folder_is_full() else None

    def folder_is_full(self) -> bool:
        """Whether more than ``max_bytes`` are on disk under the folder.

        One that can't be measured counts as full: nothing would limit it any more.
        """
        if self._folder is None:
            return False
        try:
            return _is_larger(self._folder, self._max_bytes)
        except OSError:
            return True


class Commands:
    """Runs ``git`` and ``ssh`` with the few variables of ``environ`` that they may have.

    git reaches a host only over ``transport``. With ``https`` it gets no login of any kind, and
    ``ssh`` isn't used.

    Every method raises ``CommandError``. Nothing is retried.
    """

    def __init__(
        self, environ: Mapping[str, str], *, poll_s: float = 0.1, transport: Transport = "ssh"
    ) -> None:
        passed_on = {name: environ[name] for name in _PASSED_ON[transport] if name in environ}
        self._transport = transport
        self._env = passed_on | _GIT_ENV | _TRANSPORT_ENV[transport]
        self._config = (*_GIT_CONFIG, *_TRANSPORT_CONFIG[transport])
        self._poll_s = poll_s
        self._lock = threading.Lock()  # guards the two below
        self._closed = False
        self._running: set[_Process] = set()

    def ssh_login(self, host: str, budget: Budget) -> None:
        """Log in to ``host`` and out again.

        A host may refuse a shell with any exit code, so only ssh's own failure counts.

        Raises ``ValueError`` if the transport is ``https``, which has no login.
        """
        if self._transport != "ssh":
            raise ValueError("only the transport ssh has a login")
        with self._process([*_SSH, "-T", f"git@{host}"], budget, cwd="/") as process:
            failure = process.end()
        if failure is None or (failure.kind == "exit" and 0 < failure.exit_code < _SSH_FAILED):
            return
        raise failure

    def git(
        self, args: Sequence[str], budget: Budget, *, repo: Path | None = None, max_output: int
    ) -> bytes:
        """Run git, in the bare repository ``repo`` if there is one, and return its stdout.

        More than ``max_output`` bytes end it with ``output``.
        """
        with self._git(args, budget, repo) as process:
            output = process.stdout.read(max_output + 1)
            if len(output) > max_output:
                process.kill("output")
            failure = process.end()
        if failure is not None:
            raise failure
        return output

    @contextlib.contextmanager
    def git_stream(
        self,
        args: Sequence[str],
        budget: Budget,
        *,
        repo: Path | None = None,
        stdin: BinaryIO | None = None,
    ) -> Iterator[BinaryIO]:
        """Run git and yield its stdout, of any size. ``stdin`` is an open file, or nothing.

        Only a caller that has read up to the end learns whether git failed. One that leaves
        before it ends the command, and that is no error.
        """
        with self._git(args, budget, repo, stdin) as process:
            output = _Output(process.stdout)
            with io.BufferedReader(output) as stream:
                try:
                    yield stream
                except Exception:
                    # Output that was cut short may be what the caller failed on.
                    if output.at_end and (failure := process.end()) is not None:
                        raise failure from None
                    raise
                if output.at_end and (failure := process.end()) is not None:
                    raise failure

    def close(self) -> None:
        """Kill every running command and refuse new ones. Any thread may call it, repeatedly."""
        with self._lock:
            self._closed = True
            for process in self._running:
                process.kill("closed")

    def _git(
        self, args: Sequence[str], budget: Budget, repo: Path | None, stdin: BinaryIO | None = None
    ) -> contextlib.AbstractContextManager["_Process"]:
        # Not an absolute path: a git that outlives the daemon can't write to a new folder of
        # the same name.
        git_dir = [] if repo is None else ["--git-dir=."]
        return self._process(
            ["git", *git_dir, *self._config, *args],
            budget,
            cwd="/" if repo is None else repo,
            stdin=stdin,
            stdout=subprocess.PIPE,
        )

    @contextlib.contextmanager
    def _process(
        self,
        argv: list[str],
        budget: Budget,
        *,
        cwd: str | Path,
        stdin: BinaryIO | None = None,
        stdout: int = subprocess.DEVNULL,
    ) -> Iterator["_Process"]:
        """Start a process that is watched, and that is gone with all its children afterwards."""
        exceeded = budget.exceeded()
        # Held while it starts, so that close() can't miss it.
        with self._lock:
            if self._closed:
                raise CommandError("closed")
            if exceeded is not None:
                raise CommandError(exceeded)
            popen = _start(argv, self._env, cwd, stdin, stdout)
            if popen is None:
                raise CommandError("missing")
            process = _Process(popen, budget, self._poll_s, self._env)
            self._running.add(process)
        try:
            process.watch()
            yield process
        finally:
            process.kill()
            process.reap()
            with self._lock:
                self._running.discard(process)


def _start(
    argv: list[str],
    env: dict[str, str],
    cwd: str | Path,
    stdin: BinaryIO | None,
    stdout: int,
) -> subprocess.Popen | None:
    """Start a process that leads a new group, or return ``None`` if there is no such program."""
    try:
        return subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL if stdin is None else stdin,
            stdout=stdout,
            # Never read, so it can't be logged either.
            stderr=subprocess.DEVNULL,
            process_group=0,
        )
    except (FileNotFoundError, NotADirectoryError, PermissionError) as error:
        if error.filename != argv[0]:  # then it's the folder that is missing
            raise
        return None


class _Process:
    """A process and the group it leads.

    The group is only signalled under the lock and before the leader is reaped: until then,
    nothing else can get its ID.
    """

    def __init__(
        self, popen: subprocess.Popen, budget: Budget, poll_s: float, env: dict[str, str]
    ) -> None:
        self.stdout = popen.stdout
        self._popen = popen
        self._budget = budget
        self._poll_s = poll_s
        self._env = env
        # At which looks at the limits the memory is read too.
        every = math.ceil(_PS_EVERY_S / poll_s) if sys.platform == "darwin" else 1
        self._reads_memory = itertools.cycle([True] + [False] * (every - 1))
        self._lock = threading.Lock()  # guards the two below
        self._killed_for: Kind | None = None
        self._reaped = False
        self._ended = threading.Event()
        self._watcher = threading.Thread(target=self._watch, daemon=True)

    def watch(self) -> None:
        """Start the thread that ends the group at a limit."""
        self._watcher.start()

    def kill(self, reason: Kind | None = None) -> None:
        """SIGKILL what is left of the group. The first ``reason`` is the one that counts."""
        with self._lock:
            if not self._reaped:
                self._killed_for = self._killed_for or reason
                self._signal()

    def reap(self) -> None:
        """Wait for the process and kill what it leaves behind."""
        if not self._reaped:
            os.waitid(os.P_PID, self._popen.pid, os.WEXITED | os.WNOWAIT)  # doesn't reap it
            with self._lock:
                self._signal()
                self._popen.wait()
                self._reaped = True
        self._ended.set()
        if self._watcher.ident is not None:  # it may have failed to start
            self._watcher.join()
        if self.stdout is not None:
            self.stdout.close()

    def end(self) -> CommandError | None:
        """Like ``reap``. Returns what went wrong, if anything."""
        self.reap()
        if self._killed_for is not None:
            return CommandError(self._killed_for)
        if self._budget.folder_is_full():  # it may have filled up between two looks
            return CommandError("folder")
        code = self._popen.returncode
        return CommandError("exit", code) if code != 0 else None

    def _watch(self) -> None:
        while not self._ended.wait(self._poll_s):
            if self._has_exited():
                # What it left behind may hold its stdout open, and a reader would wait for that.
                self.kill()
                return
            exceeded = self._budget.exceeded()
            if exceeded is None and next(self._reads_memory) and self._takes_too_much():
                exceeded = "memory"
            if exceeded is not None:
                self.kill(exceeded)
                return

    def _takes_too_much(self) -> bool:
        """Whether the group takes more than ``max_memory``, or nobody can tell."""
        try:
            return _group_memory(self._popen.pid, self._env) > self._budget.max_memory
        except Exception:
            # Whatever it is, a MemoryError too: raised here, it would end the watcher, and then
            # nothing would limit the command. A command that has ended by now is no failure.
            return not self._has_exited()

    def _has_exited(self) -> bool:
        with self._lock:
            if self._reaped:
                return True
            options = os.WEXITED | os.WNOHANG | os.WNOWAIT
            return os.waitid(os.P_PID, self._popen.pid, options) is not None

    def _signal(self) -> None:
        # macOS refuses to signal a group whose processes have all ended but aren't reaped.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self._popen.pid, signal.SIGKILL)


class _Output(io.RawIOBase):
    """The stdout of a command, which knows whether the caller has read up to its end."""

    def __init__(self, pipe: BinaryIO) -> None:
        self._pipe = pipe
        self.at_end = False

    def readable(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._pipe.fileno()

    def readinto(self, buffer: memoryview) -> int:
        count = self._pipe.readinto1(buffer)
        self.at_end = count == 0
        return count


def _is_larger(folder: Path, max_bytes: int) -> bool:
    """Whether everything under ``folder`` takes more than ``max_bytes``. Follows no link."""
    total = 0
    folders: list[str | Path] = [folder]
    while folders:
        # What vanishes during the walk takes no space. A file may be in a folder's place by now.
        gone = contextlib.suppress(FileNotFoundError, NotADirectoryError)
        with gone, os.scandir(folders.pop()) as entries:
            for entry in entries:
                with contextlib.suppress(FileNotFoundError):
                    status = entry.stat(follow_symlinks=False)
                    # A file system may count the blocks late, so the length counts too.
                    total += max(status.st_size, status.st_blocks * 512)
                    if total > max_bytes:
                        return True
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(entry.path)
    return False


def _group_memory(pgid: int, env: dict[str, str]) -> int:
    """The bytes of memory (RSS) that the processes of a group take together.

    Raises if they can't be read, or if there is no such group.
    """
    sizes = list(_sizes_from_ps(pgid, env) if sys.platform == "darwin" else _sizes_from_proc(pgid))
    if not sizes:  # the leader is listed until it's reaped, even when it has ended
        raise LookupError("the process group isn't listed")
    return sum(sizes)


def _sizes_from_proc(pgid: int) -> Iterator[int]:
    page = os.sysconf("SC_PAGE_SIZE")
    for pid in filter(str.isdecimal, os.listdir(_PROC)):
        # What ends during the look takes no memory.
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            try:
                stat = Path(_PROC, pid, "stat").read_bytes()
            except PermissionError:  # ``hidepid=1`` does this for the processes of other users
                if os.getpgid(int(pid)) == pgid:
                    raise
                continue
            # Field 5 is the group. Field 2, the name in parentheses, may itself hold ``)``.
            if int(stat.rpartition(b")")[2].split()[2]) == pgid:
                yield int(Path(_PROC, pid, "statm").read_bytes().split()[1]) * page


def _sizes_from_ps(pgid: int, env: dict[str, str]) -> Iterator[int]:
    done = subprocess.run(
        [_PS, "-axo", "pgid=,rss="],
        cwd="/",
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=_PS_TIMEOUT_S,
        check=True,
    )
    for line in done.stdout.splitlines():
        group, kibibytes = line.split()
        if int(group) == pgid:
            yield int(kibibytes) * 1024
