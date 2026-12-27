"""The Claude Code adapter (SPEC.md#claude-code-adapter). Nothing runs claude.

Where a test needs a real process, a small Python child runs behind the real launcher.
"""

import inspect
import json
import os
import re
import signal
import socket
import subprocess
import sys
from dataclasses import dataclass, replace
from importlib import resources
from pathlib import Path

import pytest

from evalwright.adapters import claude_code, claude_config, claude_settings
from evalwright.adapters.base import RunHandle, RunSpec, RunStatus, Usage
from evalwright.adapters.claude_code import ClaudeCode, Recording, command, policy_hash
from evalwright.adapters.claude_config import launch_command, launch_env
from evalwright.adapters.claude_settings import render_settings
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


def test_a_parsed_only_command_is_exactly_this_list(tmp_path):
    argv = command(_run(), _prompt_file(tmp_path))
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
        "Read,Glob,Grep,Write,Edit",
        "--permission-mode",
        "dontAsk",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        "/srv/evalwright/tasks/t-0001/run/mcp.json",
        "--settings",
        "/srv/evalwright/tasks/t-0001/run/settings.json",
    ]
    assert "--bare" not in argv
    assert not any("Bash" in arg for arg in argv)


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
    """Fake ``claude --version``. Returns what it prints, and the calls made."""
    output, calls = ["2.1.358 (Claude Code)\n"], []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs["env"]))
        return subprocess.CompletedProcess(argv, 0, stdout=output[0], stderr="")

    monkeypatch.setattr(claude_code.subprocess, "run", fake_run)
    return output, calls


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
def launched(monkeypatch):
    """Every ``FakeLauncher`` started, in order. Set ``launched.kind`` to start another one."""

    class Launched(list):
        kind = FakeLauncher

    launched = Launched()

    def popen(argv, **kwargs):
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
    assert process.kwargs["env"] == launch_env(run, HOME, PARENT_ENV)
    assert process.kwargs["cwd"] == run.task_dir / "work"
    assert process.kwargs["stdin"] == subprocess.DEVNULL
    assert (run.task_dir / "run/harness.jsonl").read_bytes() == b"a line\n"
    assert set(process.kwargs) == {"env", "cwd", "stdin", "stdout"}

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


def test_a_launcher_that_records_no_group_is_an_error_and_is_stopped(run, launched):
    clock = FakeClock(1000)

    class Failed(FakeLauncher):
        def record(self):
            self.returncode = 1

    class Stuck(FakeLauncher):
        def record(self):
            pass

        def wait(self, timeout=None):
            clock.advance(1)
            return super().wait(timeout)

    class Wrong(FakeLauncher):
        def record(self):
            self.pgid_file.write_text("1 1")

    adapter = ClaudeCode(HOME, PARENT_ENV, clock)
    for launched.kind, error in (
        (Failed, RuntimeError),
        (Stuck, TimeoutError),
        (Wrong, RuntimeError),
    ):
        with pytest.raises(error, match="the launcher"):
            adapter.start(run)
        assert launched[-1].returncode is not None


# status and cancel, with real processes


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
        try:
            os.killpg(self.pgid, 0)
        except ProcessLookupError:
            return False
        return True


@pytest.fixture
def child(run, short_tmp, monkeypatch):
    """Start a child that first runs ``setup``, then connects, then exits when told to."""
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(short_tmp / "s"))
    listener.listen()
    listener.settimeout(30)
    adapter = ClaudeCode(
        HOME, {"PATH": f"{Path(sys.executable).parent}:{os.defpath}"}, SystemClock()
    )
    started, connections = [], []

    def start(setup="", run=run):
        code = (
            "import signal, socket, subprocess, sys\n"
            f"{setup}\n"
            "test = socket.socket(socket.AF_UNIX)\n"
            f"test.connect({str(short_tmp / 's')!r})\n"
            "sys.exit(int(test.recv(9)))\n"
        )
        monkeypatch.setattr(claude_config, "command", lambda *_: [sys.executable, "-c", code])
        started.append(adapter.start(run))
        connections.append(listener.accept()[0])
        pgid = int((run.task_dir / "run/harness.pgid").read_text().split()[0])
        return Child(adapter, started[-1], connections[-1], pgid)

    yield start
    for handle in started:
        adapter.cancel(handle, grace_s=0)
    for open_socket in (listener, *connections):
        open_socket.close()


# A process of the child's group that outlives its parent, and that SIGTERM doesn't end.
GRANDCHILD = """
signal.signal(signal.SIGTERM, signal.SIG_IGN)
subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])
"""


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
    [(argv, env)] = calls
    assert argv == ["claude", "--version"]
    assert env == {
        "PATH": "/example/bin",
        "HOME": "/example/home",
        "XDG_CACHE_HOME": str(HOME / "cache"),
    }
    assert adapter.collect(adapter.start(run)).usage == NO_USAGE


@pytest.mark.parametrize("text", ["", "Claude Code\n", "not found: 2.1.358\n"])
def test_an_output_without_a_version_is_an_error(printed, text):
    printed[0][0] = text
    with pytest.raises(RuntimeError, match="printed no version"):
        ClaudeCode(HOME, PARENT_ENV, FakeClock(1000)).version()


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
