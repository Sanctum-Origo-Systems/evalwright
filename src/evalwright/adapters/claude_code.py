"""The Claude Code adapter: a run's command, the hash of its policy, and ``ClaudeCode``, which
runs it (SPEC.md#claude-code-adapter).
"""

import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Protocol

from evalwright.adapters import selftest
from evalwright.adapters.base import (
    RunHandle,
    RunResult,
    RunSpec,
    RunStatus,
    SelfTestReport,
    Trajectory,
)
from evalwright.adapters.claude_settings import is_parsed_only, render_settings
from evalwright.adapters.claude_stream import read_usage, to_trajectory
from evalwright.cli.client import call, load_config
from evalwright.cli.launch import RUNNER_VARIABLE, process_start_time
from evalwright.core.clock import Clock
from evalwright.daemon.bridge_probe import probe_bridge_token
from evalwright.worker.env import build_env

_POLL_S = 0.02
_LAUNCH_WAIT_S = 30  # for the launcher to record the process group
_KILL_WAIT_S = 10  # for a group to be gone after SIGKILL
_VERSION_WAIT_S = 30
_LOGIN_WAIT_S = 30
_DAEMON_WAIT_S = 5  # for each call that the self-test makes to the daemon

# Stand-ins for what differs from run to run, so the policy hash doesn't depend on it.
_ANY_TASK = Path("/TASK_DIR")
_ANY_HOME = Path("/EVALWRIGHT_HOME")
_ANY_TURN_CAP = "TURN_CAP"


def command(run: RunSpec, prompt_path: Path) -> list[str]:
    """The argument list for one run. The prompt is the text of ``prompt_path``, unchanged."""
    # Decoded from bytes: text mode would turn "\r\n" into "\n".
    prompt = prompt_path.read_bytes().decode("utf-8")
    flags = _flags(run.allowed_tools, str(run.turn_cap), run.mcp_config, run.task_dir)
    return ["claude", "-p", prompt, *flags]


def policy_hash(tools: tuple[str, ...], sandbox: bool) -> str:
    """The sha256 of the settings and flags that runs with these tools get.

    ``sandbox`` changes nothing for a parsed-only list: ``render_settings`` ignores it there.
    """
    settings = render_settings(_ANY_TASK, _ANY_HOME, tools, sandbox).decode()
    flags = _flags(tools, _ANY_TURN_CAP, _ANY_TASK / "run/mcp.json", _ANY_TASK)
    return hashlib.sha256(json.dumps([settings, flags]).encode()).hexdigest()


def _flags(tools: tuple[str, ...], turn_cap: str, mcp_config: Path, task_dir: Path) -> list[str]:
    """Every argument after the prompt. Never ``--bare``: it skips the hooks in the settings.

    Without ``--no-session-persistence`` the harness keeps a transcript, diff included, in its own
    folder, out of reach of retention.
    """
    return [
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
        turn_cap,
        "--tools",
        _tools_value(tools),
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        str(mcp_config),
        "--settings",
        str(task_dir / "run/settings.json"),
    ]


def _tools_value(tools: tuple[str, ...]) -> str:
    """The tool names, comma-joined. All Bash entries become one ``Bash``, where the first was."""
    names: list[str] = []
    for tool in tools:
        if is_parsed_only((tool,)):
            names.append(tool)
        elif "Bash" not in names:
            names.append("Bash")
    return ",".join(names)


def signed_in(
    config_dir: Path, home: Path, parent_env: Mapping[str, str], endpoint_env: Mapping[str, str]
) -> bool:
    """Whether Claude Code has a login in ``config_dir``, as a run with that folder would find it.

    ``home`` is the evalwright home. Raises ``RuntimeError`` if that can't be found out. Its
    message is one line. What the program prints may hold an email address, so it's never read.
    """
    own = {**endpoint_env, "CLAUDE_CONFIG_DIR": str(config_dir)}
    try:
        done = subprocess.run(
            ["claude", "auth", "status"],
            cwd="/",  # a run ignores the settings of a project in the current folder
            env=env_outside_a_run(home, parent_env, own),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_LOGIN_WAIT_S,
        )
    except OSError as error:
        raise RuntimeError(f"cannot run claude auth status: {error.strerror}") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"claude auth status took over {_LOGIN_WAIT_S} s") from None
    if done.returncode not in (0, 1):
        raise RuntimeError(f"claude auth status ended with {done.returncode}")
    return done.returncode == 0


def env_outside_a_run(
    home: Path, parent_env: Mapping[str, str], endpoint_env: Mapping[str, str]
) -> dict[str, str]:
    """A run's environment, but for the variables that name the run's own folder."""
    env = build_env(parent_env, home, home / "cache", endpoint_env)
    for name in ("TMPDIR", "CLAUDE_CODE_TMPDIR"):
        del env[name]
    return env


@dataclass(frozen=True)
class Recording:
    """A recorded run, which ``ClaudeCode`` can play back instead of starting ``claude``."""

    stream: Path  # the recorded run/harness.jsonl
    version: str  # of the harness that was recorded
    exit_code: int = 0
    duration_s: int = 0  # how long the run stays in progress; 0 means it exits at once


class ClaudeCode:
    """Runs tasks in Claude Code. Only the object that started a run can follow or cancel it.

    ``home`` is the evalwright home. A run gets only the allowlisted part of ``parent_env``.
    ``secret_values`` holds the values of the configured secrets, to redact from trajectories.
    ``endpoint_env`` holds the variables of the endpoint that ``self_test`` is for: any other run
    has them in its ``RunSpec``. With a ``recording``, no process is ever started.
    """

    name = "claude_code"

    def __init__(
        self,
        home: Path,
        parent_env: Mapping[str, str],
        clock: Clock,
        *,
        secret_values: Iterable[str] = (),
        endpoint_env: Mapping[str, str] | None = None,
        recording: Recording | None = None,
        sleep: Callable[[float], object] = time.sleep,
    ) -> None:
        self._home = home
        self._parent_env = parent_env
        self._clock = clock
        self._secret_values = tuple(secret_values)
        self._endpoint_env = endpoint_env
        self._recording = recording
        self._sleep = sleep
        self._runs: dict[RunHandle, tuple[_Run, str]] = {}  # each with its harness version

    def start(self, run: RunSpec) -> RunHandle:
        """Start the run and return once its process group is on disk.

        The caller has made ``work/tmp/`` and ``run/``, and ``run.mcp_config`` in it. Raises
        ``ValueError``, with nothing started, if that file is missing or the run can't be prepared,
        and ``RuntimeError``, with nothing spawned, if ``version`` does. If it fails or is
        interrupted after that, it first ends what it has spawned. What the launcher and the
        harness write to stderr goes nowhere.
        """
        # Imported late: claude_config itself imports this module, for `command`.
        from evalwright.adapters import claude_config

        if not run.mcp_config.is_file():
            raise ValueError(f"there is no MCP config at {run.mcp_config}")
        claude_config.write_run_files(run, self._home)
        version = self.version()  # now: Claude Code may update itself during the run
        if self._recording is not None:
            claude_config._replace(_stream(run.task_dir), self._recording.stream.read_bytes())
            return self._add(run, _Replay(self._recording, self._clock), version)
        argv = claude_config.launch_command(run)
        env = claude_config.launch_env(run, self._home, self._parent_env)
        # For the launcher, which starts no harness if this process, the runner, is dead by then.
        env[RUNNER_VARIABLE] = f"{os.getpid()} {process_start_time(os.getpid())}"
        claude_config._replace(_stream(run.task_dir), b"")
        pgid_file = run.task_dir / "run/harness.pgid"
        # An earlier attempt's file would name a group that isn't this run's.
        pgid_file.unlink(missing_ok=True)
        process = None
        try:
            with open(_stream(run.task_dir), "ab") as stdout:
                process = subprocess.Popen(
                    argv,
                    cwd=run.task_dir / "work",
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    # Not this process's own: the text can hold an account name or a path.
                    stderr=subprocess.DEVNULL,
                )
            self._wait_for_pgid(process, pgid_file)
            group = _ProcessGroup(process, self._clock, self._sleep)
            return self._add(run, group, version)
        except BaseException:  # an interrupt too: without the handle, nobody could end the run
            if process is not None:
                self._abandon(process, pgid_file)
            raise

    def _add(self, run: RunSpec, started: "_Run", version: str) -> RunHandle:
        handle = RunHandle(task_dir=run.task_dir, started_at=self._clock.now())
        self._runs[handle] = (started, version)
        return handle

    def status(self, h: RunHandle) -> RunStatus:
        run, _ = self._runs[h]
        return run.status()

    def collect(self, h: RunHandle) -> RunResult:
        run, version = self._runs[h]
        transcript = _stream(h.task_dir)
        return RunResult(
            exit_code=run.status().exit_code,
            usage=read_usage(transcript, version),
            transcript=transcript,
        )

    def trajectory(self, h: RunHandle) -> Trajectory:
        return to_trajectory(
            _stream(h.task_dir),
            h.task_dir / "run/hooks.jsonl",
            secret_values=self._secret_values,
            task_dir=h.task_dir,
        )

    def cancel(self, h: RunHandle, grace_s: int = 10) -> None:
        """Stop the run's whole process group, also what the harness left behind when it exited.

        Raises ``TimeoutError`` if a process survives even SIGKILL.
        """
        run, _ = self._runs[h]
        run.cancel(grace_s)

    def self_test(self, home: Path, tools: tuple[str, ...], sandbox: bool) -> SelfTestReport:
        """Check that the confinement policy for these tools holds, with real runs.

        Raises ``ConfigError``, with nothing started, if the config of ``home`` is wrong, and
        ``SelfTestError`` if another self-test is running.
        """
        return selftest.run(
            self,
            home,
            selftest.plan(tools, sandbox),
            self._clock,
            tools=tools,
            sandbox=sandbox,
            call=partial(call, config=load_config(home), timeout=_DAEMON_WAIT_S),
            wait=self._sleep,
            bridge=partial(probe_bridge_token, self._clock),
            endpoint_env=self._endpoint_env,
        )

    def policy_hash(self, tools: tuple[str, ...], sandbox: bool) -> str:
        """What the module's ``policy_hash`` returns."""
        return policy_hash(tools, sandbox)

    def version(self) -> str:
        """The version of the ``claude`` that a run would start, such as ``2.1.358``.

        Raises ``RuntimeError`` if that can't be found out. Its message is one line and holds
        nothing of what the program printed.
        """
        if self._recording is not None:
            return self._recording.version
        env = env_outside_a_run(self._home, self._parent_env, {})
        try:
            done = subprocess.run(
                ["claude", "--version"],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_VERSION_WAIT_S,
            )
        except OSError as error:
            raise RuntimeError(f"cannot run claude --version: {error.strerror}") from None
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"claude --version took over {_VERSION_WAIT_S} s") from None
        if done.returncode != 0:
            raise RuntimeError(f"claude --version ended with {done.returncode}")
        try:
            output = done.stdout.decode("utf-8")
        except UnicodeDecodeError:
            raise RuntimeError("claude --version printed something that isn't UTF-8") from None
        version = re.match(r"\d+\.\d+\.\d+[-+.\w]*", output)
        if version is None:
            raise RuntimeError("claude --version printed no version")
        return version[0]

    def _wait_for_pgid(self, process: subprocess.Popen, pgid_file: Path) -> None:
        """Return once the launcher, which leads the new group, has recorded it."""
        deadline = self._clock.monotonic_ms() + _LAUNCH_WAIT_S * 1000
        while True:
            # Looked at before the file, which the launcher writes before it can end.
            exit_code = _exit_code(process)
            recorded = _recorded_group(pgid_file)
            if recorded is not None:
                pgid, _ = recorded
                if pgid == process.pid:
                    return
                raise RuntimeError(f"the launcher is {process.pid} but recorded group {pgid}")
            if exit_code is not None:
                raise RuntimeError(f"the launcher exited with {exit_code} and recorded no group")
            if self._clock.monotonic_ms() >= deadline:
                raise TimeoutError(f"the launcher recorded no group within {_LAUNCH_WAIT_S} s")
            self._sleep(_POLL_S)

    def _abandon(self, process: subprocess.Popen, pgid_file: Path) -> None:
        """SIGKILL what a failed ``start`` has spawned, and wait until it's gone.

        The launcher isn't reaped before its group is killed, so nothing else can have its PID.
        """
        killed = {_kill_recorded_group(pgid_file, process.pid)}
        with contextlib.suppress(ProcessLookupError):
            os.kill(process.pid, signal.SIGKILL)
        with contextlib.suppress(ChildProcessError):
            os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
        # Until it was dead, the launcher could still record a group and become the harness.
        killed.add(_kill_recorded_group(pgid_file, process.pid))
        process.wait()
        deadline = self._clock.monotonic_ms() + _KILL_WAIT_S * 1000
        while any(_exists(os.killpg, pgid) for pgid in killed if pgid is not None):
            if self._clock.monotonic_ms() >= deadline:
                return  # the error that ended the start is the one to report
            self._sleep(_POLL_S)


class _Run(Protocol):
    def status(self) -> RunStatus: ...

    def cancel(self, grace_s: int) -> None: ...


class _Replay:
    """A recorded run. Only the clock moves it forward."""

    def __init__(self, recording: Recording, clock: Clock) -> None:
        self._exit_code = recording.exit_code
        self._clock = clock
        self._ends_at = clock.monotonic_ms() + recording.duration_s * 1000
        self._killed = False

    def status(self) -> RunStatus:
        if self._killed:
            return RunStatus("killed")
        if self._clock.monotonic_ms() < self._ends_at:
            return RunStatus("running")
        return RunStatus("exited", self._exit_code)

    def cancel(self, grace_s: int) -> None:
        if self.status().state == "running":
            self._killed = True


class _ProcessGroup:
    """The process group that ``leader``, a child of this process, leads."""

    def __init__(
        self, leader: subprocess.Popen, clock: Clock, sleep: Callable[[float], object]
    ) -> None:
        self._leader = leader
        self._clock = clock
        self._sleep = sleep
        self._cancelled = False
        self._gone = False

    def status(self) -> RunStatus:
        code = self._leader.poll()
        if code is None:
            return RunStatus("running")
        # A harness may handle SIGTERM and exit with a code of its own: it was killed all the same.
        if self._cancelled or code < 0:
            return RunStatus("killed")
        return RunStatus("exited", code)

    def cancel(self, grace_s: int) -> None:
        if self.status().state == "running":
            self._cancelled = True
        self._signal(signal.SIGTERM)
        if self._gone_within(grace_s):
            return
        self._signal(signal.SIGKILL)
        if not self._gone_within(_KILL_WAIT_S):
            raise TimeoutError(f"process group {self._leader.pid} is still there after SIGKILL")

    def _signal(self, number: signal.Signals) -> None:
        if not self._is_gone():
            # macOS refuses to signal a group whose processes have all ended but aren't reaped.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self._leader.pid, number)

    def _gone_within(self, seconds: int) -> bool:
        deadline = self._clock.monotonic_ms() + seconds * 1000
        while not self._is_gone():
            if self._clock.monotonic_ms() >= deadline:
                return False
            self._sleep(_POLL_S)
        return True

    def _is_gone(self) -> bool:
        """Whether no process is left. Once it's true, the group is never looked at again."""
        if not self._gone and self._leader.poll() is not None:
            # The leader is reaped, so a process with its PID is a new one. No PID is reused while
            # a group has it as its ID, so the group must be gone then too.
            pgid = self._leader.pid
            self._gone = _exists(os.kill, pgid) or not _exists(os.killpg, pgid)
        return self._gone


def _exists(send: Callable[[int, int], None], number: int) -> bool:
    """Whether ``send``, which is ``os.kill`` or ``os.killpg``, finds anything to signal."""
    try:
        send(number, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stream(task_dir: Path) -> Path:
    return task_dir / "run/harness.jsonl"


def _recorded_group(path: Path) -> tuple[int, int] | None:
    """The group ID and its leader's start time. The file appears complete or not at all."""
    try:
        pgid, started_at = path.read_text(encoding="ascii").split()
    except FileNotFoundError:
        return None
    return int(pgid), int(started_at)


def _exit_code(process: subprocess.Popen) -> int | None:
    """``process.poll()``, but without reaping the process, so that its PID stays taken."""
    try:
        ended = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:  # already reaped by someone else, which poll() allows for
        return process.poll()
    if ended is None:
        return None
    return ended.si_status if ended.si_code == os.CLD_EXITED else -ended.si_status


def _kill_recorded_group(pgid_file: Path, launcher: int) -> int | None:
    """SIGKILL the group in the file and return its ID, or ``None`` if there is none to signal.

    ``launcher`` is a child that isn't reaped, so a group with its PID is its own. Another group
    counts only while its leader has the start time in the file.
    """
    try:
        recorded = _recorded_group(pgid_file)
        if recorded is None:
            return None
        pgid, started_at = recorded
        # To killpg(), 0 is the caller's own group and 1 can be every process the user has.
        if pgid <= 1 or pgid == os.getpgrp():
            return None
        if pgid != launcher and process_start_time(pgid) != started_at:
            return None
    except (OSError, ValueError, subprocess.SubprocessError):  # a bad file, or no such leader
        return None
    # macOS refuses to signal a group whose processes have all ended but aren't reaped.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)
    return pgid
