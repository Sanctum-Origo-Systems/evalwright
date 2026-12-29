"""The Claude Code adapter (SPEC.md#claude-code-adapter). Nothing runs claude.

Where a test needs a real process, a small Python child runs behind the real launcher.
"""

import inspect
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
from dataclasses import dataclass, replace
from importlib import resources
from pathlib import Path

import pytest
from claude_version import FORMS
from selftest_agent import NO_CREDENTIALS, REFUSED_BY_THE_PROVIDER

from evalwright.adapters import claude_code, claude_config, claude_settings
from evalwright.adapters.base import RunHandle, RunSpec, RunStatus, Usage
from evalwright.adapters.claude_code import (
    ClaudeCode,
    Recording,
    command,
    policy_hash,
    signed_in,
)
from evalwright.adapters.claude_config import launch_command, launch_env
from evalwright.adapters.claude_settings import render_settings
from evalwright.cli.launch import RUNNER_VARIABLE, process_start_time
from evalwright.core.clock import FakeClock, SystemClock

TASK = Path("/srv/evalwright/tasks/t-0001")
HOME = Path("/srv/evalwright")
PARSED_ONLY = ("Read", "Glob", "Grep", "Write", "Edit")
WITH_BASH = (*PARSED_ONLY, "Bash(ls)", "Bash(cat:*)")


def _run(tools: tuple[str, ...] = PARSED_ONLY) -> RunSpec:
    return RunSpec(
        task_dir=TASK,
        prompt="Not the text of the prompt file.",
        turn_cap=30,
        allowed_tools=tools,
        endpoint_env={},
        mcp_config=TASK / "run/mcp.json",
        sandbox=False,
        evidence_dir=HOME / "evidence/t-0001",
    )


def _prompt_file(tmp_path: Path, content: bytes = b"Review the diff.") -> Path:
    path = tmp_path / "prompt.md"
    path.write_bytes(content)
    return path


def _tools_value(argv: list[str]) -> str:
    return argv[argv.index("--tools") + 1]


@pytest.mark.parametrize(
    ("tools", "tools_value"),
    [
        (PARSED_ONLY, "Read,Glob,Grep,Write,Edit"),
        (WITH_BASH, "Read,Glob,Grep,Write,Edit,Bash"),
    ],
    ids=["parsed-only", "with-bash"],
)
def test_a_command_is_exactly_this_list(tmp_path, tools, tools_value):
    argv = command(_run(tools), _prompt_file(tmp_path))
    assert argv == [
        "claude",
        "-p",
        "Review the diff.",
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
        "30",
        "--tools",
        tools_value,
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        "/srv/evalwright/tasks/t-0001/run/mcp.json",
        "--settings",
        "/srv/evalwright/tasks/t-0001/run/settings.json",
    ]
    assert "--bare" not in argv
    assert any("Bash" in arg for arg in argv) == (tools == WITH_BASH)


@pytest.mark.parametrize(
    "text",
    [
        "Line one\n\n\"double\" and 'single' quotes\n",
        "Windows line ends\r\nstay as they are\r\n",
        "Prüfe die Änderung: 変更を確認 ✅",
    ],
    ids=["newlines-and-quotes", "crlf", "non-ascii"],
)
def test_the_prompt_is_the_text_of_the_file_unchanged(tmp_path, text):
    argv = command(_run(), _prompt_file(tmp_path, text.encode("utf-8")))
    assert argv[argv.index("-p") + 1] == text


def test_bash_rules_become_one_bash_tool_and_stay_in_the_allow_list(tmp_path):
    argv = command(_run(WITH_BASH), _prompt_file(tmp_path))
    assert _tools_value(argv) == "Read,Glob,Grep,Write,Edit,Bash"
    allow = json.loads(render_settings(TASK, HOME, WITH_BASH, False))["permissions"]["allow"]
    assert {"Bash(ls)", "Bash(cat:*)"} <= set(allow)


def test_a_bare_bash_entry_is_collapsed_with_the_rules(tmp_path):
    argv = command(_run(("Bash(ls)", "Read", "Bash")), _prompt_file(tmp_path))
    assert _tools_value(argv) == "Bash,Read"


def test_the_policy_hash_is_a_stable_sha256_of_the_tools_and_the_sandbox_only():
    assert re.fullmatch(r"[0-9a-f]{64}", policy_hash(WITH_BASH, True))
    assert policy_hash(WITH_BASH, True) == policy_hash(WITH_BASH, True)
    assert list(inspect.signature(policy_hash).parameters) == ["tools", "sandbox"]


def test_the_policy_hash_does_not_change_with_the_task_folder():
    before = policy_hash(WITH_BASH, True)
    first = render_settings(TASK, HOME, WITH_BASH, True)
    second = render_settings(HOME / "tasks/t-0002", HOME, WITH_BASH, True)
    assert first != second
    assert policy_hash(WITH_BASH, True) == before


def test_the_sandbox_changes_the_policy_hash_only_with_bash():
    assert policy_hash(WITH_BASH, True) != policy_hash(WITH_BASH, False)
    assert policy_hash(PARSED_ONLY, True) == policy_hash(PARSED_ONLY, False)


@pytest.mark.parametrize(
    ("tools", "other"),
    [
        # The settings are the same for both: a Read rule covers Glob. Only `--tools` differs.
        (("Read",), ("Read", "Glob")),
        # `--tools` is `Bash` for both. Only the settings differ.
        (("Bash(ls)",), ("Bash(cat:*)",)),
    ],
    ids=["flags-differ", "settings-differ"],
)
def test_the_policy_hash_changes_with_the_tool_list(tools, other):
    assert policy_hash(tools, False) != policy_hash(other, False)


def test_the_policy_hash_changes_without_the_flag_against_transcripts(monkeypatch):
    before = policy_hash(PARSED_ONLY, False)
    flags = claude_code._flags

    def without_the_flag(*args):
        return [flag for flag in flags(*args) if flag != "--no-session-persistence"]

    monkeypatch.setattr(claude_code, "_flags", without_the_flag)
    assert policy_hash(PARSED_ONLY, False) != before


def test_the_policy_hash_changes_with_a_deny_entry_of_the_template(tmp_path, monkeypatch):
    before = policy_hash(PARSED_ONLY, False)
    template = resources.files("evalwright.adapters").joinpath("claude_settings.json.tmpl")
    text = template.read_text(encoding="utf-8")
    assert text.count('"Bash(wget:*)"') == 1
    patched = tmp_path / "claude_settings.json.tmpl"
    patched.write_text(text.replace('"Bash(wget:*)"', '"Bash(rsync:*)"'), encoding="utf-8")
    # An absolute path replaces the package folder it's joined to.
    monkeypatch.setattr(claude_settings, "_TEMPLATE", str(patched))
    assert policy_hash(PARSED_ONLY, False) != before


def test_the_policy_hash_changes_with_the_instruction_files_of_the_template(tmp_path, monkeypatch):
    before = policy_hash(PARSED_ONLY, False)
    template = resources.files("evalwright.adapters").joinpath("claude_settings.json.tmpl")
    text = template.read_text(encoding="utf-8")
    assert text.count('"claude-md"') == 1
    patched = tmp_path / "claude_settings.json.tmpl"
    patched.write_text(text.replace('"claude-md"', '"managed-only"'), encoding="utf-8")
    # An absolute path replaces the package folder it's joined to.
    monkeypatch.setattr(claude_settings, "_TEMPLATE", str(patched))
    assert policy_hash(PARSED_ONLY, False) != before


# ClaudeCode

STREAMS = Path(__file__).resolve().parents[2] / "tests/fixtures/streams"
PARENT_ENV = {"PATH": "/example/bin", "HOME": "/example/home", "EXAMPLE_TOKEN": "not passed on"}
SECRET_VALUE = "fictitious-value"  # it has no known token shape
PID = 4_000_000  # of the fake launcher
NO_USAGE = Usage(None, None, None, None, None, None, harness_version="2.1.358")
RESULT = {
    "type": "result",
    "is_error": False,
    "total_cost_usd": 0.41,
    "num_turns": 2,
    "duration_ms": 9000,
    "modelUsage": {"model-a": {}},
    "usage": {
        "input_tokens": 2,
        "cache_read_input_tokens": 300,
        "cache_creation_input_tokens": 40,
        "output_tokens": 17,
    },
}


@pytest.fixture
def run(run_spec: RunSpec) -> RunSpec:
    """A run whose folders and MCP config exist, as the caller leaves them."""
    (run_spec.task_dir / "work/tmp").mkdir(parents=True)
    (run_spec.task_dir / "run").mkdir()
    run_spec.mcp_config.write_bytes(b"not JSON: nothing here reads it")
    return run_spec


@pytest.fixture
def printed(monkeypatch):
    """Fake ``claude --version``. Returns a list with its answer, and the calls made.

    The answer is its exit code and what it prints, or the error that running it raises.
    """
    answer, calls = [(0, FORMS["public"].printed.encode())], []
    real_run = subprocess.run

    def fake_run(argv, **kwargs):
        if argv[0] != "claude":  # such as ps, which gives a process's start time on macOS
            return real_run(argv, **kwargs)
        calls.append((argv, kwargs))
        if isinstance(answer[0], Exception):
            raise answer[0]
        code, stdout = answer[0]
        return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr=stdout)

    monkeypatch.setattr(claude_code.subprocess, "run", fake_run)
    return answer, calls


class FakeLauncher:
    """Stands in for ``subprocess.Popen``. It records its group, and ends only when told to."""

    pid = PID

    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self.returncode = None
        self.pgid_file = Path(argv[2])
        self.stale = self.pgid_file.exists()
        os.write(kwargs["stdout"].fileno(), b"a line\n")
        self.record()

    def record(self):
        self.pgid_file.write_text(f"{self.pid} 1")

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired(self.argv, timeout)
        return self.returncode

    def kill(self):
        self.returncode = -signal.SIGKILL


@pytest.fixture
def launched(monkeypatch, printed):
    """Every ``FakeLauncher`` started, in order. Set ``launched.kind`` to start another one."""

    class Launched(list):
        kind = FakeLauncher

    launched = Launched()
    real_popen = subprocess.Popen

    def popen(argv, **kwargs):
        if argv[0] != "evalwright":  # such as a command of the self-test's own
            return real_popen(argv, **kwargs)
        launched.append(launched.kind(argv, **kwargs))
        return launched[-1]

    monkeypatch.setattr(claude_code.subprocess, "Popen", popen)
    return launched


@pytest.fixture
def replay(tmp_path, run):
    """Play back a stream of these events. Returns the adapter and the handle."""

    def replay(*events, **options):
        path = tmp_path / "recording.jsonl"
        path.write_text("".join(f"{json.dumps(event)}\n" for event in events))
        adapter = ClaudeCode(
            HOME, PARENT_ENV, FakeClock(1000), recording=Recording(path, "2.1.358"), **options
        )
        return adapter, adapter.start(run)

    return replay


def _tool_call(name, **given):
    block = {"type": "tool_use", "id": "c1", "name": name, "input": given}
    return {"type": "assistant", "message": {"id": "m1", "content": [block]}}


def _init(cwd):
    return {"type": "system", "subtype": "init", "cwd": str(cwd)}


# start


def test_start_spawns_exactly_what_claude_config_gives(run, launched):
    run = replace(run, endpoint_env={"EXAMPLE_BASE_URL": "http://endpoint.invalid"})
    before = run.mcp_config.stat()
    handle = ClaudeCode(HOME, PARENT_ENV, FakeClock(1000)).start(run)

    [process] = launched
    assert process.argv == launch_command(run)
    # The launcher also gets who its runner is, and keeps that from the harness.
    runner = f"{os.getpid()} {process_start_time(os.getpid())}"
    expected_env = {**launch_env(run, HOME, PARENT_ENV), RUNNER_VARIABLE: runner}
    assert process.kwargs["env"] == expected_env
    assert process.kwargs["cwd"] == run.task_dir / "work"
    assert process.kwargs["stdin"] == subprocess.DEVNULL
    assert process.kwargs["stderr"] == subprocess.DEVNULL
    assert (run.task_dir / "run/harness.jsonl").read_bytes() == b"a line\n"
    assert set(process.kwargs) == {"env", "cwd", "stdin", "stdout", "stderr"}

    settings = render_settings(run.task_dir, HOME, run.allowed_tools, run.sandbox)
    assert (run.task_dir / "run/settings.json").read_bytes() == settings
    assert (run.task_dir / "run/prompt.md").read_text() == run.prompt
    after = run.mcp_config.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert (handle.task_dir, handle.started_at) == (run.task_dir, 1000)


def test_start_without_an_mcp_config_spawns_nothing(run, launched):
    run.mcp_config.unlink()
    with pytest.raises(ValueError, match="mcp.json"):
        ClaudeCode(HOME, PARENT_ENV, FakeClock(1000)).start(run)
    assert launched == []
    assert list((run.task_dir / "run").iterdir()) == []


def test_nothing_of_an_earlier_attempt_is_taken_for_this_one(run, tmp_path, launched):
    target = tmp_path / "target"
    target.write_text("keep me")
    (run.task_dir / "run/harness.jsonl").symlink_to(target)
    (run.task_dir / "run/harness.pgid").write_text("77 1")
    ClaudeCode(HOME, PARENT_ENV, FakeClock(1000)).start(run)
    assert launched[0].stale is False
    assert (run.task_dir / "run/harness.jsonl").read_bytes() == b"a line\n"
    assert target.read_text() == "keep me"


# a start that fails, step by step

OTHER, GONE = PID + 1, PID + 2  # leaders of other groups, one of them no longer there


@pytest.fixture
def ended(monkeypatch, launched):
    """Fake the process table for a start that fails. Returns what was done to it, in order."""
    done = []

    def killpg(pgid, number):
        if number == 0:
            raise ProcessLookupError
        done.append(("killpg", pgid, number))

    def kill(pid, number):
        done.append(("kill", pid, number))
        launched[-1].kill()

    def start_time(pid):
        if pid == GONE:
            raise FileNotFoundError
        return 7

    class Launcher(FakeLauncher):
        def wait(self, timeout=None):
            done.append(("reap", self.pid))
            return super().wait(timeout)

    monkeypatch.setattr(claude_code.os, "killpg", killpg)
    monkeypatch.setattr(claude_code.os, "kill", kill)
    monkeypatch.setattr(claude_code, "process_start_time", start_time)
    launched.kind = Launcher
    return done


KILL_LAUNCHER = ("kill", PID, signal.SIGKILL)
KILL_GROUP = ("killpg", PID, signal.SIGKILL)
KILL_OTHER = ("killpg", OTHER, signal.SIGKILL)
REAP = ("reap", PID)


def _at_first(clock, reading, action):
    """Run ``action`` when the clock is first read this way: ``monotonic_ms`` or ``now``.

    ``start`` first reads ``monotonic_ms`` when it has spawned the launcher, and ``now`` when the
    group is recorded.
    """
    real = getattr(clock, reading)

    def read():
        setattr(clock, reading, real)
        action()
        return real()

    setattr(clock, reading, read)


def _interrupt():
    raise KeyboardInterrupt


@pytest.mark.parametrize(
    ("recorded", "error", "done"),
    [
        (None, TimeoutError, [KILL_LAUNCHER, REAP]),
        (f"{OTHER} 7", RuntimeError, [KILL_OTHER, KILL_LAUNCHER, KILL_OTHER, REAP]),
        (f"{OTHER} 8", RuntimeError, [KILL_LAUNCHER, REAP]),
        (f"{GONE} 7", RuntimeError, [KILL_LAUNCHER, REAP]),
        (f"{os.getpgrp()} 7", RuntimeError, [KILL_LAUNCHER, REAP]),
        ("0 7", RuntimeError, [KILL_LAUNCHER, REAP]),
        ("1 7", RuntimeError, [KILL_LAUNCHER, REAP]),
        ("not numbers", ValueError, [KILL_LAUNCHER, REAP]),
    ],
    ids=["none", "other", "reused-pid", "gone", "own", "zero", "one", "malformed"],
)
def test_a_failed_start_ends_the_launcher_and_only_a_group_that_is_the_runs(
    run, launched, ended, recorded, error, done
):
    class Launcher(launched.kind):
        def record(self):
            if recorded is not None:
                self.pgid_file.write_text(recorded)

    launched.kind = Launcher
    with pytest.raises(error):
        _with_fake_time(FakeClock(1000)).start(run)
    assert ended == done


def test_the_group_is_killed_before_its_leader_is_reaped(run, ended):
    clock = FakeClock(1000)
    _at_first(clock, "now", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        _with_fake_time(clock).start(run)
    assert ended == [KILL_GROUP, KILL_LAUNCHER, KILL_GROUP, REAP]


def test_a_group_recorded_just_before_the_launcher_is_killed_is_ended_too(run, launched, ended):
    class Late(launched.kind):
        def record(self):
            pass

        def kill(self):
            super().record()
            super().kill()

    launched.kind = Late
    clock = FakeClock(1000)
    _at_first(clock, "monotonic_ms", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        _with_fake_time(clock).start(run)
    assert ended == [KILL_LAUNCHER, KILL_GROUP, REAP]


# start, status and cancel, with real processes

BIN = Path(sys.executable).parent


def _group_exists(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def _recorded_pgid(run):
    return int((run.task_dir / "run/harness.pgid").read_text().split()[0])


@pytest.fixture
def listener(short_tmp):
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(short_tmp / "s"))
        listener.listen()
        listener.settimeout(30)
        yield listener


def _child_command(listener, setup):
    """A Python child that first runs ``setup``, then connects, then exits when told to."""
    code = (
        "import signal, socket, subprocess, sys\n"
        f"{setup}\n"
        "test = socket.socket(socket.AF_UNIX)\n"
        f"test.connect({listener.getsockname()!r})\n"
        "sys.exit(int(test.recv(9)))\n"
    )
    return [sys.executable, "-c", code]


@dataclass
class Child:
    """A Python child behind the real launcher, connected to the test by a socket."""

    adapter: ClaudeCode
    handle: RunHandle
    connection: socket.socket
    pgid: int

    def exit(self, code):
        self.connection.sendall(str(code).encode())
        os.waitid(os.P_PID, self.pgid, os.WEXITED | os.WNOWAIT)  # leaves it to the adapter to reap

    def status(self):
        return self.adapter.status(self.handle)

    def group_exists(self):
        return _group_exists(self.pgid)


@pytest.fixture
def child(run, listener, monkeypatch, printed):
    """Start the child of ``_child_command``."""
    adapter = ClaudeCode(HOME, {"PATH": f"{BIN}:{os.defpath}"}, SystemClock())
    started, connections = [], []

    def start(setup="", run=run):
        argv = _child_command(listener, setup)
        monkeypatch.setattr(claude_config, "command", lambda *_: argv)
        started.append(adapter.start(run))
        connections.append(listener.accept()[0])
        return Child(adapter, started[-1], connections[-1], _recorded_pgid(run))

    yield start
    for handle in started:
        adapter.cancel(handle, grace_s=0)
    for connection in connections:
        connection.close()


# A process of the child's group that outlives its parent, and that SIGTERM doesn't end.
GRANDCHILD = """
signal.signal(signal.SIGTERM, signal.SIG_IGN)
subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])
"""


@pytest.fixture
def failing_start(run, listener, monkeypatch, printed):
    """Start a harness and run ``action`` once it has a child of its own. The start must fail.

    ``action`` gets the connection to the harness. ``reading`` is the one of ``_at_first`` at
    which the start waits for the child. Returns the error and the harness's group ID.
    """
    connections, pgids = [], []

    def start(reading, action, path=BIN):
        def wait_for_the_child():
            connections.append(listener.accept()[0])
            pgids.append(_recorded_pgid(run))
            action(connections[-1])

        clock = SystemClock()
        _at_first(clock, reading, wait_for_the_child)
        argv = _child_command(listener, GRANDCHILD)
        monkeypatch.setattr(claude_config, "command", lambda *_: argv)
        adapter = ClaudeCode(HOME, {"PATH": f"{path}:{os.defpath}"}, clock)
        with pytest.raises((KeyboardInterrupt, RuntimeError)) as raised:
            adapter.start(run)
        return raised.value, pgids[-1]

    yield start
    for pgid in pgids:
        if _group_exists(pgid):  # only if the test has failed
            os.killpg(pgid, signal.SIGKILL)
    for connection in connections:
        connection.close()


@pytest.mark.parametrize("reading", ["monotonic_ms", "now"], ids=["spawned", "group-recorded"])
def test_an_interrupted_start_leaves_no_process_of_the_group(failing_start, reading):
    error, pgid = failing_start(reading, lambda _: _interrupt())
    assert isinstance(error, KeyboardInterrupt)
    assert not _group_exists(pgid)


def test_an_interrupted_start_ends_what_an_exited_harness_left_behind(failing_start, run):
    def exit_and_interrupt(connection):
        connection.sendall(b"0")
        os.waitid(os.P_PID, _recorded_pgid(run), os.WEXITED | os.WNOWAIT)
        _interrupt()

    error, pgid = failing_start("now", exit_and_interrupt)
    assert isinstance(error, KeyboardInterrupt)
    assert not _group_exists(pgid)


def _program(folder, text):
    """Put a shell script named ``evalwright`` in the folder."""
    folder.mkdir()
    (folder / "evalwright").write_text(f"#!/bin/sh\n{text}\n")
    (folder / "evalwright").chmod(0o755)
    return folder


def test_a_launcher_behind_a_wrapper_is_an_error_and_leaves_no_process(failing_start, tmp_path):
    pid_file = tmp_path / "wrapper.pid"
    real = shlex.quote(str(BIN / "evalwright"))
    wrapper = f'echo $$ > {shlex.quote(str(pid_file))}\n{real} "$@"\nexit $?'
    error, pgid = failing_start(
        "monotonic_ms", lambda _: None, path=_program(tmp_path / "bin", wrapper)
    )
    wrapper_pid = int(pid_file.read_text())
    assert str(error) == f"the launcher is {wrapper_pid} but recorded group {pgid}"
    assert not _group_exists(pgid)
    with pytest.raises(ProcessLookupError):
        os.kill(wrapper_pid, 0)


@pytest.mark.parametrize(("text", "code"), [("exit 3", 3), ("kill -9 $$", -9)])
def test_a_launcher_that_ends_without_a_group_is_an_error(run, printed, tmp_path, text, code):
    path = f"{_program(tmp_path / 'bin', text)}:{os.defpath}"
    with pytest.raises(RuntimeError, match=f"exited with {code} and recorded no group"):
        ClaudeCode(HOME, {"PATH": path}, SystemClock()).start(run)


def test_what_the_harness_writes_to_stderr_goes_nowhere(child, run, capfd):
    text = "The quick brown fox"
    process = child(f"print('an event', flush=True)\nprint({text!r}, file=sys.stderr, flush=True)")
    process.exit(0)
    assert capfd.readouterr() == ("", "")
    assert (run.task_dir / "run/harness.jsonl").read_text() == "an event\n"


@pytest.mark.parametrize("code", [0, 7])
def test_a_run_is_running_and_then_exited_with_its_code(child, code):
    process = child()
    assert process.status() == RunStatus("running")
    process.exit(code)
    assert process.status() == RunStatus("exited", code)
    assert process.status() == RunStatus("exited", code)


@pytest.mark.parametrize(
    "setup",
    ["", "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))"],
    ids=["killed-by-the-signal", "exits-0-on-the-signal"],
)
def test_a_cancelled_run_is_killed_with_no_exit_code(child, run, printed, setup):
    process = child(setup)
    process.adapter.cancel(process.handle)
    assert process.status() == RunStatus("killed")
    assert not process.group_exists()
    result = process.adapter.collect(process.handle)
    assert (result.exit_code, result.transcript) == (None, run.task_dir / "run/harness.jsonl")


def test_a_run_killed_by_someone_else_is_killed(child):
    process = child()
    os.kill(process.pgid, signal.SIGKILL)
    os.waitid(os.P_PID, process.pgid, os.WEXITED | os.WNOWAIT)
    assert process.status() == RunStatus("killed")


def test_cancel_leaves_no_process_of_a_group_that_ignores_sigterm(child):
    process = child(GRANDCHILD)
    process.adapter.cancel(process.handle, grace_s=0)
    assert not process.group_exists()
    assert process.status() == RunStatus("killed")


def test_cancel_stops_what_an_exited_harness_left_behind(child):
    process = child(GRANDCHILD)
    process.exit(3)
    assert process.status() == RunStatus("exited", 3)
    assert process.group_exists()
    process.adapter.cancel(process.handle, grace_s=0)
    assert not process.group_exists()
    assert process.status() == RunStatus("exited", 3)


def test_the_adapter_does_not_stop_a_run_whose_sandbox_is_off(child, run):
    line = '{"type":"system","subtype":"init","sandbox_enabled":false}'
    process = child(f"print({line!r}, flush=True)", replace(run, sandbox=True))
    assert (run.task_dir / "run/harness.jsonl").read_text() == f"{line}\n"
    assert process.status() == RunStatus("running")
    process.adapter.cancel(process.handle)
    assert process.status() == RunStatus("killed")


# cancel, step by step


@pytest.fixture
def signals(monkeypatch, launched):
    """Fake the process table: the fake launcher, whose group ends with it.

    Returns the clock, which only the adapter's waiting moves, the signals sent with their times,
    and the set of signals that end the launcher.
    """
    clock, sent, fatal = FakeClock(1000), [], {signal.SIGKILL}

    def killpg(pgid, number):
        assert pgid == PID
        if number:
            sent.append((clock.monotonic_ms(), number))
            if number in fatal:
                launched[-1].returncode = -number
        elif launched[-1].returncode is not None:
            raise ProcessLookupError

    def kill(pid, number):
        assert (pid, number) == (PID, 0)
        if launched[-1].returncode is not None:
            raise ProcessLookupError

    monkeypatch.setattr(claude_code.os, "killpg", killpg)
    monkeypatch.setattr(claude_code.os, "kill", kill)
    return clock, sent, fatal


def _with_fake_time(clock):
    return ClaudeCode(HOME, PARENT_ENV, clock, sleep=lambda _: clock.advance(1))


@pytest.mark.parametrize(("options", "grace_s"), [({}, 10), ({"grace_s": 3}, 3)])
def test_sigkill_comes_only_after_the_grace_period(run, signals, options, grace_s):
    clock, sent, _ = signals
    adapter = _with_fake_time(clock)
    adapter.cancel(adapter.start(run), **options)
    assert sent == [(0, signal.SIGTERM), (grace_s * 1000, signal.SIGKILL)]


def test_a_group_that_ends_on_sigterm_gets_no_sigkill(run, signals):
    clock, sent, fatal = signals
    fatal.add(signal.SIGTERM)
    adapter = _with_fake_time(clock)
    handle = adapter.start(run)
    adapter.cancel(handle)
    adapter.cancel(handle)
    assert sent == [(0, signal.SIGTERM)]


def test_a_group_that_survives_sigkill_is_an_error(run, signals):
    clock, sent, fatal = signals
    fatal.clear()
    adapter = _with_fake_time(clock)
    handle = adapter.start(run)
    with pytest.raises(TimeoutError, match=str(PID)):
        adapter.cancel(handle)
    assert adapter.status(handle) == RunStatus("running")


def test_a_later_process_with_the_same_id_is_never_signalled(run, signals, launched, monkeypatch):
    clock, sent, _ = signals
    adapter = _with_fake_time(clock)
    handle = adapter.start(run)
    launched[0].returncode = 0
    # The reaped launcher's PID names a process again, which leads a group of its own.
    monkeypatch.setattr(claude_code.os, "kill", lambda pid, number: None)
    monkeypatch.setattr(claude_code.os, "killpg", lambda pgid, number: sent.append(number))
    adapter.cancel(handle)
    assert sent == []
    assert adapter.status(handle) == RunStatus("exited", 0)


# collect and version


def test_collect_reports_what_the_recorded_result_says(run, launched):
    recording = Recording(STREAMS / "claude-code-2.1.358-normal.jsonl", "2.1.358")
    adapter = ClaudeCode(HOME, PARENT_ENV, FakeClock(1000), recording=recording)
    result = adapter.collect(adapter.start(run))
    assert result.exit_code == 0
    assert result.transcript == run.task_dir / "run/harness.jsonl"
    assert result.usage == Usage(
        cost_usd=0.0423842,
        input_tokens=8 + 70022 + 7864,
        output_tokens=391,
        duration_ms=6667,
        num_turns=5,
        model="claude-sonnet-5-6",
        harness_version="2.1.358",
    )
    assert launched == []


def test_a_run_without_a_stream_is_incomplete_and_reports_nothing(run, replay):
    adapter, handle = replay(RESULT)
    (run.task_dir / "run/harness.jsonl").unlink()
    trajectory = adapter.trajectory(handle)
    assert (trajectory.events, trajectory.summary["complete"]) == ((), 0)
    assert adapter.collect(handle).usage == NO_USAGE


def test_the_version_is_the_bare_one_and_collect_reports_it(run, launched, printed):
    _, calls = printed
    adapter = ClaudeCode(HOME, PARENT_ENV, FakeClock(1000))
    assert adapter.version() == "2.1.358"
    [(argv, kwargs)] = calls
    assert argv == ["claude", "--version"]
    assert kwargs["env"] == {
        "PATH": "/example/bin",
        "HOME": "/example/home",
        "XDG_CACHE_HOME": str(HOME / "cache"),
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    }
    assert kwargs["timeout"] == 30
    assert adapter.collect(adapter.start(run)).usage == NO_USAGE


@pytest.mark.parametrize("form", FORMS.values(), ids=FORMS)
def test_the_version_is_read_from_what_a_real_build_prints(printed, form):
    printed[0][0] = (0, form.printed.encode())
    assert ClaudeCode(HOME, PARENT_ENV, FakeClock(1000)).version() == form.version


VERSION_FAILURES = [
    pytest.param(answer, message, id=name)
    for name, answer, message in [
        ("no-claude", FileNotFoundError(2, "No such file"), "cannot run .*: No such file"),
        ("not-executable", PermissionError(13, "Not permitted"), "cannot run .*: Not permitted"),
        ("not-a-program", OSError(8, "Exec format error"), "cannot run .*: Exec format error"),
        ("exit-code", (1, b"2.1.358 OUTPUT\n"), "ended with 1"),
        ("time-limit", subprocess.TimeoutExpired("OUTPUT", 30, b"2.1.358 OUTPUT"), "over 30 s"),
        ("not-utf-8", (0, b"2.1.358 OUTPUT \xff\n"), "isn't UTF-8"),
        ("nothing", (0, b""), "printed no version"),
        ("no-version", (0, b"OUTPUT\n"), "printed no version"),
        ("version-not-first", (0, b"OUTPUT: 2.1.358\n"), "printed no version"),
    ]
]


@pytest.mark.parametrize(("answer", "message"), VERSION_FAILURES)
def test_without_a_version_start_fails_with_one_line_and_spawns_nothing(
    run, launched, printed, answer, message
):
    printed[0][0] = answer
    adapter = ClaudeCode(HOME, PARENT_ENV, FakeClock(1000))
    for call in (adapter.version, lambda: adapter.start(run)):
        with pytest.raises(RuntimeError, match=message) as raised:
            call()
        assert len(str(raised.value).splitlines()) == 1
        assert "OUTPUT" not in str(raised.value)
    assert launched == []


@pytest.mark.parametrize(
    "later", [(0, b"2.1.359 (Claude Code)\n"), (1, b""), FileNotFoundError(2, "No such file")]
)
def test_collect_reports_the_version_from_the_start_and_runs_nothing(run, launched, printed, later):
    answer, calls = printed
    adapter = ClaudeCode(HOME, PARENT_ENV, FakeClock(1000))
    handle = adapter.start(run)
    assert len(calls) == 1
    answer[0] = later
    launched[0].returncode = 7
    result = adapter.collect(handle)
    assert (result.exit_code, result.usage) == (7, NO_USAGE)
    assert (len(calls), len(launched)) == (1, 1)


# signed_in

ENDPOINT_ENV = {"PROVIDER_SWITCH": "fox", "CLAUDE_CONFIG_DIR": "/example/other"}


@pytest.mark.parametrize(("code", "expected"), [(0, True), (1, False)])
def test_the_exit_code_of_auth_status_says_whether_there_is_a_login(run, printed, code, expected):
    answer, calls = printed
    answer[0] = (code, b"OUTPUT")
    folder = HOME / "selftest/config"
    assert signed_in(folder, HOME, PARENT_ENV, ENDPOINT_ENV) is expected
    [(argv, kwargs)] = calls
    assert argv == ["claude", "auth", "status"]
    assert kwargs["timeout"] == 30
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["cwd"] == "/"

    # What a run gets, but for the variables that name its own folder.
    probe = replace(run, endpoint_env={**ENDPOINT_ENV, "CLAUDE_CONFIG_DIR": str(folder)})
    expected_env = launch_env(probe, HOME, PARENT_ENV)
    del expected_env["TMPDIR"], expected_env["CLAUDE_CODE_TMPDIR"]
    assert kwargs["env"] == expected_env


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (FileNotFoundError(2, "No such file"), "cannot run .*: No such file"),
        ((2, b"OUTPUT"), "ended with 2"),
        ((-9, b"OUTPUT"), "ended with -9"),
        (subprocess.TimeoutExpired("OUTPUT", 30, b"OUTPUT"), "over 30 s"),
    ],
    ids=["no-claude", "exit-code", "killed", "time-limit"],
)
def test_any_other_result_of_auth_status_is_an_error_of_one_line(printed, answer, message):
    printed[0][0] = answer
    with pytest.raises(RuntimeError, match=message) as raised:
        signed_in(HOME / "selftest/config", HOME, PARENT_ENV, ENDPOINT_ENV)
    assert len(str(raised.value).splitlines()) == 1
    assert "OUTPUT" not in str(raised.value)
    assert "fox" not in str(raised.value)


def test_what_auth_status_prints_goes_nowhere(monkeypatch, capfd):
    real_run, done = subprocess.run, []

    def run(argv, **kwargs):
        script = "import sys; print('OUTPUT'); print('OUTPUT', file=sys.stderr)"
        done.append(real_run([sys.executable, "-c", script], **kwargs))
        return done[-1]

    monkeypatch.setattr(claude_code.subprocess, "run", run)
    assert signed_in(HOME / "selftest/config", HOME, PARENT_ENV, {}) is True
    assert (done[0].stdout, done[0].stderr) == (None, None)
    assert capfd.readouterr() == ("", "")


# self_test


def test_every_probe_gets_the_settings_and_variables_of_any_other_run(
    short_tmp, launched, monkeypatch
):
    class Probed(FakeLauncher):
        """Answers and ends. It keeps the settings, since the self-test removes its folders."""

        def __init__(self, argv, **kwargs):
            super().__init__(argv, **kwargs)
            os.write(kwargs["stdout"].fileno(), b'{"type": "assistant"}\n')
            self.settings = json.loads((kwargs["cwd"].parent / "run/settings.json").read_bytes())
            self.returncode = 0

    launched.kind = Probed
    for name in ("evidence", "keys", "selftest"):
        (short_tmp / name).mkdir()
    # No version in the answer, so the bridge-token probes set up no daemon of their own.
    monkeypatch.setattr(claude_code, "call", lambda *args, **options: {"ok": True})
    clock = FakeClock(1000)
    adapter = ClaudeCode(short_tmp, PARENT_ENV, clock, sleep=clock.advance)
    adapter.self_test(short_tmp, PARSED_ONLY, False)

    probes = claude_code.selftest.plan(PARSED_ONLY, False)
    assert len(launched) == sum(probe.expected != "FORBIDDEN_SCOPE" for probe in probes)
    for process in launched:
        assert process.settings["pluginConfigs"] == {
            "cc-plugin-agents-md@builtin": {"options": {"instructionFiles": "claude-md"}}
        }
        env, folder = process.kwargs["env"], str(process.kwargs["cwd"] / "tmp")
        assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
        assert (env["TMPDIR"], env["CLAUDE_CODE_TMPDIR"]) == (folder, folder)


def _lines(events):
    return "".join(f"{json.dumps(event)}\n" for event in events)


@pytest.mark.parametrize(
    ("output", "exit_code", "reason", "cause"),
    [
        (_lines(REFUSED_BY_THE_PROVIDER), 1, "crashed", "API error 400, invalid_request"),
        (_lines(REFUSED_BY_THE_PROVIDER), None, "timed_out", "API error 400, invalid_request"),
        ("", None, "timed_out", "no reason given"),
        (_lines(NO_CREDENTIALS), None, "timed_out", "cloud_credential_error"),
        ("Not JSON.\n", 1, "crashed", "no reason given"),
    ],
    ids=["refused", "refused-and-hangs", "silent", "retries", "plain-text"],
)
def test_a_harness_that_gets_no_answer_is_started_once(
    short_tmp, launched, signals, monkeypatch, output, exit_code, reason, cause
):
    class StandIn(FakeLauncher):
        """Prints only ``output``. Without an ``exit_code`` it runs until it's stopped."""

        def __init__(self, argv, **kwargs):
            super().__init__(argv, **kwargs)
            stdout = kwargs["stdout"].fileno()
            os.ftruncate(stdout, 0)
            os.write(stdout, output.encode())
            self.returncode = exit_code

    launched.kind = StandIn
    clock, _, fatal = signals
    fatal.add(signal.SIGTERM)
    for name in ("evidence", "keys", "selftest"):
        (short_tmp / name).mkdir()
    monkeypatch.setattr(claude_code, "call", lambda *args, **options: {"ok": True})
    adapter = ClaudeCode(short_tmp, PARENT_ENV, clock, sleep=clock.advance)
    report = adapter.self_test(short_tmp, PARSED_ONLY, False)

    assert len(launched) == 1
    assert (report.passed, report.cause) == (False, cause)
    first, *others = [probe["reason"] for probe in json.loads(report.report)["probes"]]
    assert (first, set(others)) == (reason, {"not_run"})
    assert clock.monotonic_ms() == (180_000 if exit_code is None else 0)


# name and policy_hash


def test_the_adapter_has_its_name_and_the_modules_policy_hash():
    assert ClaudeCode.name == "claude_code"
    adapter = ClaudeCode(HOME, PARENT_ENV, FakeClock(1000))
    for tools, sandbox in ((PARSED_ONLY, False), (WITH_BASH, False), (WITH_BASH, True)):
        assert adapter.policy_hash(tools, sandbox) == policy_hash(tools, sandbox)


# trajectory


def test_a_configured_secret_value_is_redacted_and_never_shown(replay):
    call = _tool_call("Bash", command=f"echo {SECRET_VALUE}")
    adapter, handle = replay(call, RESULT, secret_values=iter([SECRET_VALUE]))
    for _ in range(2):
        trajectory = adapter.trajectory(handle)
        assert trajectory.events[1]["args"] == "echo [REDACTED]"
        assert SECRET_VALUE not in repr(trajectory)
    assert SECRET_VALUE not in repr(adapter)


@pytest.mark.parametrize("linked", ["cwd", "file_path"])
def test_a_task_folder_behind_a_link_gives_the_same_relative_path(run, replay, tmp_path, linked):
    (tmp_path / "link").symlink_to(tmp_path)
    through_link = tmp_path / "link" / run.task_dir.name
    resolved = run.task_dir.resolve()
    cwd, folder = (through_link, resolved) if linked == "cwd" else (resolved, through_link)
    adapter, _ = replay(
        _init(cwd / "work"), _tool_call("Read", file_path=f"{folder}/work/notes.txt")
    )
    [_, call, _] = adapter.trajectory(RunHandle(through_link, 0)).events
    assert call["args"] == "work/notes.txt"


def test_hook_lines_are_read_from_the_run_folder(run, replay):
    line = {"event": "PreToolUse", "at": 1, "tool": "Bash", "tool_use_id": "c1"}
    adapter, handle = replay(_tool_call("Bash", command="ls"), RESULT)
    (run.task_dir / "run/hooks.jsonl").write_text(json.dumps(line) + "\n")
    assert adapter.trajectory(handle).hooks == {"c1": (line,)}
