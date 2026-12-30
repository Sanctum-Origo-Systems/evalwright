"""The real ``Spawner``: how it starts a worker, what it sends it, and what it sees of processes.

Tests that need no real worker start another program in its place, or none at all.
"""

import contextlib
import dataclasses
import errno
import io
import json
import os
import signal
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fake_daemon import fake_daemon, saying

from evalwright import API_VERSION
from evalwright.adapters.base import RunSpec, SelfTestReport, Trajectory, Usage
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.cli.launch import process_start_time
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode
from evalwright.core.types import Attempt, AttemptState, Task, TaskLabel, TaskState
from evalwright.daemon import spawner as spawner_module
from evalwright.daemon.spawner import ProcessSpawner
from evalwright.worker import __main__ as entry
from evalwright.worker.context import write_context
from evalwright.worker.runner import AttemptContext

WAIT_S = 30  # far longer than anything here takes
MIB = 1_048_576
RUNNER_TOKEN = "distinctive-" + "ab" * 16
BRIDGE_TOKEN = "fictitious-bridge-token"
SOCKET = Path("/example/evalwright.sock")
SLEEPER = "import signal; signal.pause()"

TASK = Task(
    id=7,
    owner="user",
    class_="mr_review",
    template="mr_review",
    source=None,
    source_key=None,
    spec_path="tasks/7/spec.md",
    spec_sha256="0" * 64,
    label=TaskLabel.PUBLIC,
    state=TaskState.RUNNING,
    eval_run_id=None,
    not_before=0,
    attempts=1,
    pinned=0,
    fail_code=None,
    fail_reason=None,
    created_at=0,
    finished_at=None,
    purged_at=None,
)
ATTEMPT = Attempt(
    **{
        **dict.fromkeys(field.name for field in dataclasses.fields(Attempt)),
        "id": 41,
        "uid": "01FICTITIOUSATTEMPTUID0001",
        "task_id": 7,
        "n": 1,
        "state": AttemptState.RUNNING,
    }
)


@pytest.fixture
def ctx(tmp_path: Path) -> AttemptContext:
    """An attempt whose task folder is ready."""
    home = tmp_path / "home"
    task_dir = home / "tasks/7"
    for folder in ["artifacts", "work/files", "run"]:
        (task_dir / folder).mkdir(parents=True)
    (task_dir / "work/files/app.py").write_text("x = 1\n")
    (home / "evidence").mkdir()
    return AttemptContext(
        attempt_id=41,
        attempt_uid="01FICTITIOUSATTEMPTUID0001",
        n=1,
        home=home,
        run_spec=RunSpec(
            task_dir=task_dir,
            prompt="Review the merge request.",
            turn_cap=5,
            allowed_tools=("Read", "Write"),
            endpoint_env={"EXAMPLE_BASE_URL": "http://endpoint.invalid"},
            mcp_config=task_dir / "run/mcp.json",
            sandbox=False,
            evidence_dir=home / "evidence/uid-1",
        ),
        fixture=True,
        class_outputs=("review.md",),
        endpoint="claude-max",
        auth_path="subscription_login",
        endpoint_sha256="c" * 64,
        policy_hash="b" * 64,
        prompt_sha256="d" * 64,
        harness_version="1.2.3",
        runner_token=RUNNER_TOKEN,
        bridge_token=BRIDGE_TOKEN,
        wall_clock_s=900,
        lease_ttl_s=12,
        heartbeat_s=3,
    )


def with_prompt(ctx: AttemptContext, size: int) -> AttemptContext:
    return dataclasses.replace(ctx, run_spec=dataclasses.replace(ctx.run_spec, prompt="p" * size))


class FakeStdin(io.BytesIO):
    """Keeps what was written to it when it's closed."""

    def __init__(self, error: OSError | None = None) -> None:
        super().__init__()
        self.error = error
        self.events: list[object] = []

    def write(self, data):
        self.events.append(bytes(data))
        if self.error:
            raise self.error
        return super().write(data)

    def close(self):
        if not self.closed:
            self.events.append("closed")
        super().close()


class FakePopen:
    """Takes the place of ``subprocess.Popen``, and records its one call."""

    pid = 4242

    def __init__(self, error: OSError | None = None) -> None:
        self.stdin = FakeStdin(error)
        self.launches: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **options):
        self.launches.append((argv, options))
        return self


@pytest.fixture
def children() -> Iterator[list[subprocess.Popen]]:
    """Every process put in this list is killed and reaped at the end of the test."""
    started: list[subprocess.Popen] = []
    yield started
    for child in started:
        child.kill()
        child.wait()
        for pipe in (child.stdin, child.stdout):
            if pipe:
                with contextlib.suppress(OSError):
                    pipe.close()


@pytest.fixture
def start(children) -> Callable[..., subprocess.Popen]:
    """Start a process of the test's own."""

    def start(argv: list[str], **options) -> subprocess.Popen:
        children.append(subprocess.Popen(argv, **options))
        return children[-1]

    return start


@pytest.fixture
def running(start) -> Callable[[str], Callable[..., subprocess.Popen]]:
    """A ``popen`` that starts this Python code in place of the worker."""
    return lambda code: lambda argv, **options: start([sys.executable, "-c", code], **options)


@pytest.fixture
def writers(monkeypatch) -> list[threading.Thread]:
    """Every thread that is started."""
    started: list[threading.Thread] = []
    real_start = threading.Thread.start

    def recording_start(self):
        started.append(self)
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", recording_start)
    return started


@pytest.fixture
def thread_errors(monkeypatch) -> list[object]:
    """What threads didn't catch. Pytest's own hook would hide it from stderr."""
    errors: list[object] = []
    monkeypatch.setattr(threading, "excepthook", errors.append)
    return errors


def spawner(ctx: AttemptContext, popen, socket_path: Path = SOCKET) -> ProcessSpawner:
    return ProcessSpawner(lambda *_: ctx, socket_path, popen=popen)


def spawn(target: ProcessSpawner) -> int:
    return target.spawn(TASK, ATTEMPT, RUNNER_TOKEN, BRIDGE_TOKEN)


def joined(threads: list[threading.Thread]) -> threading.Thread:
    """The one thread that was started, once it has ended."""
    [thread] = threads
    thread.join(WAIT_S)
    assert not thread.is_alive()
    return thread


def wait_until_ended(pid: int) -> None:
    """Wait for a child to end, without reaping it."""
    os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)


def eventually(condition: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + WAIT_S
    while not condition():
        if time.monotonic() > deadline:
            return False
        threading.Event().wait(0.01)
    return True


def exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# The launch


def test_it_starts_the_worker_as_a_plain_child(ctx, writers):
    popen = FakePopen()
    assert spawn(spawner(ctx, popen)) == popen.pid
    joined(writers)
    [(argv, options)] = popen.launches
    assert argv == [sys.executable, "-m", "evalwright.worker"]
    assert not {"start_new_session", "process_group", "preexec_fn"} & set(options)
    assert set(options) == {"stdin", "env"}


def test_debug_is_only_an_argument_of_the_worker(ctx, writers):
    plain, debug = FakePopen(), FakePopen()
    spawn(ProcessSpawner(lambda *_: ctx, SOCKET, popen=plain))
    spawn(ProcessSpawner(lambda *_: ctx, SOCKET, debug=True, popen=debug))
    for writer in writers:
        writer.join(WAIT_S)
    [(argv, options)] = plain.launches
    [(debug_argv, debug_options)] = debug.launches
    assert debug_argv == [*argv, "--debug"]
    # What the harness gets is made from these two.
    assert debug_options["env"] == options["env"]
    assert debug.stdin.events == plain.stdin.events


def test_a_real_child_is_in_the_daemons_process_group(ctx, running, no_hang):
    pid = spawn(spawner(ctx, running(SLEEPER)))
    assert os.getpgid(pid) == os.getpgrp()
    assert os.getsid(pid) == os.getsid(0)


def test_it_writes_the_context_and_then_closes_stdin(ctx, writers):
    popen = FakePopen()
    built = []

    def build(*args):
        built.append(args)
        return ctx

    spawn(ProcessSpawner(build, SOCKET, popen=popen))
    assert joined(writers).daemon
    assert built == [(TASK, ATTEMPT, RUNNER_TOKEN, BRIDGE_TOKEN)]
    assert popen.stdin.events == [write_context(ctx, SOCKET), "closed"]


@pytest.mark.parametrize("own_value", [None, "", "0"])
def test_the_child_gets_the_environment_without_the_agent(ctx, writers, monkeypatch, own_value):
    monkeypatch.setenv("SSH_AUTH_SOCK", "/example/agent.sock")
    monkeypatch.setenv("SSH_AGENT_PID", "4343")
    monkeypatch.setenv("EVALWRIGHT_TEST_ONLY", "kept")
    if own_value is None:
        monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    else:
        monkeypatch.setenv("PYTHONSAFEPATH", own_value)
    before = dict(os.environ)
    popen = FakePopen()
    spawn(spawner(ctx, popen))
    joined(writers)

    [(_, options)] = popen.launches
    expected = {**before, "PYTHONSAFEPATH": "1"}
    del expected["SSH_AUTH_SOCK"], expected["SSH_AGENT_PID"]
    assert options["env"] == expected
    assert expected["EVALWRIGHT_TEST_ONLY"] == "kept"
    assert dict(os.environ) == before


def test_the_runner_token_is_only_in_the_bytes_on_stdin(ctx, writers):
    popen = FakePopen()
    spawn(spawner(ctx, popen))
    joined(writers)
    [(argv, options)] = popen.launches
    assert RUNNER_TOKEN.encode() in popen.stdin.events[0]
    for text in [*argv, *options["env"], *options["env"].values()]:
        assert RUNNER_TOKEN not in text


def test_no_file_holds_the_runner_token(ctx, running, children, writers, tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    spawn(spawner(ctx, running("import sys; sys.stdin.buffer.read()")))
    joined(writers)
    assert children[0].wait(WAIT_S) == 0
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert files
    for path in files:
        assert RUNNER_TOKEN.encode() not in path.read_bytes(), path


def test_a_json_module_in_the_current_folder_is_not_imported(
    ctx, start, children, tmp_path, short_tmp, monkeypatch
):
    folder, marker = tmp_path / "current", tmp_path / "marker"
    folder.mkdir()
    (folder / "json.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
    monkeypatch.chdir(folder)
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    refusal = {"code": int(ErrorCode.LEASE_LOST), "message": "the lease is lost"}
    line = json.dumps({"rpc": "2.0", "api": API_VERSION, "id": 1, "error": refusal})

    def popen(argv, **options):
        return start(argv, stderr=subprocess.DEVNULL, **options)

    with fake_daemon(short_tmp / "s", saying(line.encode() + b"\n")) as daemon:
        spawn(spawner(ctx, popen, short_tmp / "s"))
        assert children[0].wait(WAIT_S) == 1  # it ends when its lease is lost
    assert not marker.exists()
    [request] = [json.loads(sent) for sent in daemon.requests]
    assert request["method"] == "worker.heartbeat"
    assert request["params"] == {"attempt_id": 41, "auth": {"token": RUNNER_TOKEN}}


# It never waits


def test_it_returns_while_the_child_reads_nothing(ctx, running, children, writers, no_hang):
    pid = spawn(spawner(with_prompt(ctx, MIB), running(SLEEPER)))
    [child] = children
    assert pid == child.pid
    assert child.poll() is None
    assert writers[0].is_alive()  # no pipe holds that much
    child.kill()
    joined(writers)


def test_a_child_that_reads_late_gets_everything(ctx, running, children, writers, tmp_path):
    fifo, out = tmp_path / "go", tmp_path / "out"
    os.mkfifo(fifo)
    code = (
        f"import sys; open({str(fifo)!r}).read(); "
        f"open({str(out)!r}, 'wb').write(sys.stdin.buffer.read())"
    )
    ctx = with_prompt(ctx, 200_000)
    spawn(spawner(ctx, running(code)))
    assert writers[0].is_alive()
    fifo.write_text("go")
    assert children[0].wait(WAIT_S) == 0  # so it has seen the end of its input
    joined(writers)
    assert out.read_bytes() == write_context(ctx, SOCKET)


def test_a_child_that_ends_without_reading_is_no_error(
    ctx, running, children, writers, thread_errors, capfd
):
    pid = spawn(spawner(with_prompt(ctx, MIB), running("pass")))
    joined(writers)
    assert pid == children[0].pid
    assert children[0].stdin.closed
    assert thread_errors == []
    assert capfd.readouterr() == ("", "")


def test_any_other_write_error_also_ends_the_thread_quietly(ctx, writers, thread_errors, capfd):
    popen = FakePopen(OSError(errno.EIO, "Input/output error"))
    assert spawn(spawner(ctx, popen)) == popen.pid
    joined(writers)
    assert popen.stdin.events[-1] == "closed"
    assert thread_errors == []
    assert capfd.readouterr() == ("", "")


def test_a_child_whose_writer_cannot_start_is_killed_and_reaped(
    ctx, running, children, monkeypatch, no_hang
):
    def fail(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", fail)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        spawn(spawner(ctx, running(SLEEPER)))
    [child] = children
    assert child.returncode == -signal.SIGKILL
    assert not exists(child.pid)
    assert child.stdin.closed


def test_no_child_is_started_if_the_context_cannot_be_serialized(ctx):
    popen = FakePopen()
    run_spec = dataclasses.replace(ctx.run_spec, endpoint_env={"EXAMPLE": object()})
    with pytest.raises(TypeError):
        spawn(spawner(dataclasses.replace(ctx, run_spec=run_spec), popen))
    assert popen.launches == []


def test_no_child_is_started_if_the_context_cannot_be_built():
    def fail(*args):
        raise LookupError("no such class")

    popen = FakePopen()
    with pytest.raises(LookupError):
        spawn(ProcessSpawner(fail, SOCKET, popen=popen))
    assert popen.launches == []


def test_it_opens_no_database_connection(ctx, writers, monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("a database connection was opened")

    monkeypatch.setattr(sqlite3, "connect", fail)
    popen = FakePopen()
    assert spawn(spawner(ctx, popen)) == popen.pid
    joined(writers)


# From the spawner to the worker


class FakeClient:
    """A daemon that accepts everything."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def call(self, method, params):
        self.calls.append((method, params))
        return {"ok": True}


@pytest.mark.parametrize("fixture", [True, False])
def test_the_worker_rebuilds_the_context_from_the_captured_bytes(
    ctx, writers, monkeypatch, fixture
):
    ctx = dataclasses.replace(ctx, fixture=fixture)
    popen = FakePopen()
    spawn(spawner(ctx, popen))
    joined(writers)
    data = popen.stdin.events[0]

    received, contexts = [], []
    real_read, real_run = entry.read_context, entry.run_attempt

    def read_context(data):
        received.append(real_read(data))
        return received[-1]

    def run_attempt(ctx, *parts, **graders):
        contexts.append(ctx)
        real_run(ctx, *parts, **graders)

    clock = FakeClock(1_000_000)
    summary = {"schema": 1, "source": "claude_stream", "complete": 1}
    harness = FakeHarness(
        FakeScript(
            clock=clock,
            duration_s=0,
            exit_code=0,
            lines=('{"type":"result"}',),
            artifacts={},
            usage=Usage(None, None, None, None, None, None, harness_version="1.2.3"),
            trajectory=Trajectory((), summary=summary),
            self_test=SelfTestReport(passed=True, report="{}", cost_usd=None),
        )
    )
    monkeypatch.setattr(harness, "policy_hash", lambda tools, sandbox: ctx.policy_hash)
    client = FakeClient()
    with monkeypatch.context() as mp:
        # The entry point replaces the environment and two signal handlers for good.
        mp.setattr(os, "environ", dict(os.environ))
        mp.setattr(signal, "signal", lambda *_: None)
        mp.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(data)))
        mp.setattr(entry, "read_context", read_context)
        mp.setattr(entry, "run_attempt", run_attempt)
        entry.main(harness=harness, client=client, clock=clock, wait=clock.advance)

    [(_, socket_path)] = received
    [got] = contexts
    assert got == ctx
    assert (got.home, socket_path) == (ctx.home, SOCKET)
    run = got.run_spec
    paths = [got.home, socket_path, run.task_dir, run.mcp_config, run.evidence_dir]
    assert all(isinstance(path, Path) for path in paths)
    assert type(run.allowed_tools) is tuple
    assert run.endpoint_env == {"EXAMPLE_BASE_URL": "http://endpoint.invalid"}
    assert got.fixture is fixture
    assert harness.runs == [ctx.run_spec]
    assert [method for method, _ in client.calls] == ["worker.heartbeat", "worker.finish"]
    assert client.calls[0][1]["auth"] == {"token": RUNNER_TOKEN}


# Looking at processes


@pytest.fixture
def looker(ctx) -> ProcessSpawner:
    """A spawner that has started nothing, like the one of a restarted daemon."""
    return spawner(ctx, FakePopen())


def test_a_live_child_has_its_start_time_and_is_alive(looker, start):
    child = start([sys.executable, "-c", SLEEPER])
    started_at = looker.process_started_at(child.pid)
    assert started_at == process_start_time(child.pid)
    assert looker.process_alive(child.pid, started_at) is True
    assert looker.process_alive(child.pid, started_at + 1) is False


def test_a_reaped_child_is_gone(looker, start):
    child = start([sys.executable, "-c", SLEEPER])
    started_at = looker.process_started_at(child.pid)
    child.kill()
    child.wait()
    assert looker.process_started_at(child.pid) is None
    assert looker.process_alive(child.pid, started_at) is False


def test_a_child_that_nobody_reaped_has_a_start_time_but_is_not_alive(looker, start):
    child = start([sys.executable, "-c", SLEEPER])
    started_at = process_start_time(child.pid)
    child.kill()
    wait_until_ended(child.pid)
    assert looker.process_started_at(child.pid) == started_at
    assert looker.process_alive(child.pid, started_at) is False
    assert exists(child.pid)  # it's not the spawner's to reap


def test_a_runner_that_ends_at_once_keeps_its_start_time_until_it_is_reaped(ctx, running):
    target = spawner(ctx, running("pass"))
    pid = spawn(target)
    wait_until_ended(pid)
    started_at = target.process_started_at(pid)
    assert type(started_at) is int
    assert target.process_alive(pid, started_at) is False
    assert target.process_started_at(pid) is None
    assert target.process_alive(pid, started_at) is False


def test_a_runner_that_still_runs_is_alive(ctx, running):
    target = spawner(ctx, running(SLEEPER))
    pid = spawn(target)
    started_at = target.process_started_at(pid)
    assert target.process_alive(pid, started_at) is True
    assert target.process_alive(pid, started_at + 1) is False


def test_the_next_spawn_reaps_the_runners_that_have_ended(ctx, running, children):
    target = spawner(ctx, running(SLEEPER))
    ended, still_running = spawn(target), spawn(target)
    children[0].kill()
    wait_until_ended(ended)
    assert exists(ended)
    spawn(target)
    assert not exists(ended)
    # Those that still run are kept, and reaped later.
    started_at = target.process_started_at(still_running)
    assert target.process_alive(still_running, started_at) is True
    children[1].kill()
    wait_until_ended(still_running)
    assert target.process_alive(still_running, started_at) is False
    assert not exists(still_running)


@pytest.fixture
def fake_ps(monkeypatch) -> Callable[..., None]:
    """Pretend to be on macOS, where ``ps`` gives these answers, by the column asked for."""

    def install(answers: dict[str, str], returncode: int = 0) -> None:
        def run(argv, **options):
            [ps, _, column, _, pid] = argv
            assert (ps, pid, options["check"]) == ("ps", "4242", True)
            if returncode:
                raise subprocess.CalledProcessError(returncode, argv)
            return subprocess.CompletedProcess(argv, 0, stdout=answers[column], stderr="")

        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(subprocess, "run", run)

    return install


@pytest.mark.parametrize(
    ("state", "alive"), [("S", True), ("R+", True), ("Z", False), ("Z+", False)]
)
def test_on_macos_the_state_comes_from_ps(looker, fake_ps, state, alive):
    fake_ps({"lstart=": "Thu Jan  1 00:00:00 2026\n", "stat=": f"{state}\n"})
    started_at = looker.process_started_at(4242)
    assert type(started_at) is int
    assert looker.process_alive(4242, started_at) is alive
    assert looker.process_alive(4242, started_at + 1) is False


def test_on_macos_ps_exits_with_1_if_there_is_no_such_process(looker, fake_ps):
    fake_ps({}, returncode=1)
    assert looker.process_started_at(4242) is None
    assert looker.process_alive(4242, 1) is False


def test_on_macos_a_broken_ps_does_not_mean_that_the_process_is_gone(looker, fake_ps, monkeypatch):
    fake_ps({}, returncode=-signal.SIGKILL)
    with pytest.raises(subprocess.CalledProcessError):
        looker.process_started_at(4242)

    def missing(*args, **options):
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", "ps")

    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(FileNotFoundError):
        looker.process_alive(4242, 1)


def refuse(*args):
    raise PermissionError(errno.EPERM, "Operation not permitted")


# Whose group it is


TMPDIR = Path("/example/home of ü/tasks/7/work/tmp")
READY_SLEEPER = f"print('ready', flush=True); {SLEEPER}"


def leaving(code: str) -> list[str]:
    """A command that starts this Python code and ends."""
    start_it = f"subprocess.Popen([sys.executable, '-c', {code!r}])"
    return [sys.executable, "-c", f"import subprocess, sys; {start_it}"]


def test_a_group_has_the_tmpdir_of_its_processes(looker, leaderless_group):
    pgid = leaderless_group(leaving(READY_SLEEPER), TMPDIR=str(TMPDIR))
    other = leaderless_group(leaving(READY_SLEEPER), TMPDIR=str(TMPDIR / "x"))
    assert looker.group_has_tmpdir(pgid, TMPDIR) is True
    for tmpdir in (TMPDIR / "x", TMPDIR.parent, Path("/")):
        assert looker.group_has_tmpdir(pgid, tmpdir) is False
    assert looker.group_has_tmpdir(other, TMPDIR) is False


def test_a_tmpdir_is_known_by_another_path_to_the_same_home(looker, leaderless_group, tmp_path):
    """``--home`` may be a link for the daemon and not for a reset, or the other way round."""
    home, link = tmp_path / "own", tmp_path / "link"
    for task_id in (7, 8):
        (home / f"tasks/{task_id}/work/tmp").mkdir(parents=True)
    link.symlink_to(home)
    for started_in, asked_for in ((home, link), (link, home), (link / "../own", home)):
        own = str(started_in / "tasks/7/work/tmp")
        pgid = leaderless_group(leaving(READY_SLEEPER), TMPDIR=own)
        assert looker.group_has_tmpdir(pgid, asked_for / "tasks/7/work/tmp") is True
        assert looker.group_has_tmpdir(pgid, asked_for / "tasks/8/work/tmp") is False


@pytest.mark.parametrize("name", ["tmp", "work"])
def test_a_link_that_the_harness_made_is_not_followed(looker, leaderless_group, tmp_path, name):
    """The harness can replace its folders, and another group may use what the link points at."""
    shared = tmp_path / "shared"
    (shared / "tmp").mkdir(parents=True)
    task = tmp_path / "own/tasks/7"
    link, target = {
        "tmp": (task / "work/tmp", shared / "tmp"),
        "work": (task / "work", shared),
    }[name]
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    pgid = leaderless_group(leaving(READY_SLEEPER), TMPDIR=str(shared / "tmp"))
    assert looker.group_has_tmpdir(pgid, task / "work/tmp") is False


def test_a_relative_tmpdir_does_not_count(looker, leaderless_group, tmp_path, monkeypatch):
    own = tmp_path / "own/tasks/7/work/tmp"
    own.mkdir(parents=True)
    for folder, value in ((own.parent, "tmp"), (tmp_path / "own", "tasks/7/work/tmp")):
        pgid = leaderless_group(leaving(READY_SLEEPER), TMPDIR=value)
        with monkeypatch.context() as patch:
            patch.chdir(folder)
            assert looker.group_has_tmpdir(pgid, own) is False


def test_one_process_with_the_tmpdir_is_enough(looker, leaderless_group):
    env = "env=dict(os.environ, TMPDIR='/example/other')"
    child = f"subprocess.Popen([sys.executable, '-c', {SLEEPER!r}], {env})"
    code = f"import os, subprocess, sys; {child}; {READY_SLEEPER}"
    pgid = leaderless_group(leaving(code), TMPDIR=str(TMPDIR))
    assert looker.group_has_tmpdir(pgid, TMPDIR) is True


def test_a_tmpdir_in_an_argument_or_another_variable_does_not_count(looker, leaderless_group):
    code = f"'TMPDIR={TMPDIR}'; {READY_SLEEPER}"
    pgid = leaderless_group(leaving(code), TMPDIR="/other", OLD_TMPDIR=f"x TMPDIR={TMPDIR}")
    assert looker.group_has_tmpdir(pgid, TMPDIR) is False


def test_a_group_that_is_gone_has_no_tmpdir(looker, start):
    env = dict(os.environ, TMPDIR=str(TMPDIR))
    child = start([sys.executable, "-c", "pass"], start_new_session=True, env=env)
    child.wait(WAIT_S)
    assert looker.group_has_tmpdir(child.pid, TMPDIR) is False


@pytest.mark.parametrize("error", [PermissionError, ProcessLookupError, FileNotFoundError])
def test_an_environment_that_cannot_be_read_does_not_count(looker, monkeypatch, error):
    def environment(pid):
        if pid == 1:
            raise error
        return [b"TMPDIR=" + os.fsencode(TMPDIR)]

    groups = {1: 4242, 2: 4242}
    monkeypatch.setattr(spawner_module, "_pids", lambda: list(groups))
    monkeypatch.setattr(spawner_module, "_environment", environment)
    monkeypatch.setattr(os, "getpgid", groups.__getitem__)
    assert looker.group_has_tmpdir(4242, TMPDIR) is True
    groups[2] = 4243
    assert looker.group_has_tmpdir(4242, TMPDIR) is False


def test_a_process_that_ends_while_they_are_listed_is_in_no_group(looker, monkeypatch):
    def getpgid(pid):
        raise ProcessLookupError(errno.ESRCH, "No such process")

    monkeypatch.setattr(os, "getpgid", getpgid)
    assert looker.group_has_tmpdir(4242, TMPDIR) is False


def test_processes_that_cannot_be_listed_are_an_error(looker, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "linux")
        patch.setattr(os, "listdir", refuse)
        with pytest.raises(PermissionError):
            looker.group_has_tmpdir(4242, TMPDIR)

    def run(argv, **options):
        assert options["check"] is True
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        looker.group_has_tmpdir(4242, TMPDIR)


def test_the_real_boot_time_tells_a_restart(looker):
    # Either clock counts from the boot and goes on while the computer sleeps.
    since_boot = time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))
    booted_at = int(time.time() - since_boot)
    assert looker.restarted_since(booted_at - 60) is True
    assert looker.restarted_since(booted_at + 60) is False


def test_on_linux_the_boot_time_is_btime(looker, monkeypatch):
    files = {"/proc/stat": "cpu  1 2 3\nbtime 1000\nprocesses 5\n"}
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "read_text", lambda path: files[str(path)])
    assert [looker.restarted_since(at) for at in (999, 1000, 1001)] == [True, False, False]
    files["/proc/stat"] = "cpu  1 2 3\n"
    with pytest.raises(ValueError, match="no btime"):
        looker.restarted_since(999)


@pytest.fixture
def fake_sysctl(monkeypatch) -> dict[tuple[int, ...], bytes]:
    """Pretend to be on macOS, where ``sysctl`` gives these answers and each process is alone."""
    answers: dict[tuple[int, ...], bytes] = {}

    def sysctl(*name, size):
        if name not in answers:
            raise OSError(errno.EINVAL, "Invalid argument")
        assert len(answers[name]) <= size
        return answers[name]

    def run(argv, **options):
        assert argv == ["ps", "-A", "-o", "pid="]
        return subprocess.CompletedProcess(argv, 0, stdout="    1\n 4242\n", stderr="")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(spawner_module, "_sysctl", sysctl)
    return answers


def procargs(arguments: list[str], env: list[str]) -> bytes:
    """What macOS has under ``KERN_PROCARGS2``."""
    strings = [*arguments, *env, "", "executable_path=/example/python"]
    packed = b"".join(os.fsencode(string) + b"\0" for string in strings)
    return struct.pack("=i", len(arguments)) + b"/example/python" + b"\0" * 5 + packed


@pytest.mark.parametrize(
    ("arguments", "env", "expected"),
    [
        (["python", "", "x"], ["A=1", f"TMPDIR={TMPDIR}", "B=2"], True),
        (["python", f"TMPDIR={TMPDIR}"], ["A=1"], False),
        (["python"], [f"A=x TMPDIR={TMPDIR}"], False),
        (["python"], [f"TMPDIR={TMPDIR}x"], False),
        (["python"], [], False),
    ],
    ids=["variable", "argument", "other-variable", "longer", "hidden"],
)
def test_on_macos_the_environment_follows_the_arguments(
    looker, fake_sysctl, arguments, env, expected
):
    assert looker.group_has_tmpdir(4242, TMPDIR) is False  # sysctl fails
    fake_sysctl[1, 49, 4242] = procargs(arguments, env)
    assert looker.group_has_tmpdir(4242, TMPDIR) is expected


def test_on_macos_the_boot_time_is_kern_boottime(looker, fake_sysctl):
    with pytest.raises(OSError, match="Invalid argument"):
        looker.restarted_since(0)
    fake_sysctl[1, 21] = struct.pack("=qi4x", 1000, 999_999)
    assert [looker.restarted_since(at) for at in (999, 1000)] == [True, False]


# Groups and signals


def test_a_group_is_gone_only_after_its_last_process(looker, start):
    code = (
        "import subprocess, sys; "
        f"subprocess.Popen([sys.executable, '-c', {SLEEPER!r}])"  # it outlives its parent
    )
    leader = start([sys.executable, "-c", code], start_new_session=True)
    pgid = leader.pid
    try:
        assert leader.wait(WAIT_S) == 0
        assert not exists(pgid)
        assert looker.group_gone(pgid) is False
        looker.signal(pgid, signal.SIGKILL, group=True)
        assert eventually(lambda: looker.group_gone(pgid))
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pgid, signal.SIGKILL)


def test_a_group_that_may_not_be_signalled_is_not_gone(looker, monkeypatch):
    monkeypatch.setattr(os, "killpg", refuse)
    assert looker.group_gone(4242) is False


def test_a_signal_to_a_process_spares_its_group(looker, start):
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE}
    first = start(["cat"], **pipes, process_group=0)
    second = start(["cat"], **pipes, process_group=first.pid)
    looker.signal(first.pid, signal.SIGKILL, group=False)
    assert first.wait(WAIT_S) == -signal.SIGKILL
    second.stdin.write(b"still here\n")
    second.stdin.flush()
    assert second.stdout.readline() == b"still here\n"


@pytest.mark.parametrize("group", [True, False])
def test_a_target_that_is_gone_is_no_error(looker, start, group):
    child = start([sys.executable, "-c", "pass"], start_new_session=True)
    child.wait(WAIT_S)
    looker.signal(child.pid, signal.SIGTERM, group)


@pytest.mark.parametrize("group", [True, False])
def test_a_target_that_may_not_be_signalled_is_no_error(looker, monkeypatch, group):
    monkeypatch.setattr(os, "killpg" if group else "kill", refuse)
    looker.signal(4242, signal.SIGTERM, group)


@pytest.fixture
def sent(monkeypatch) -> list[tuple]:
    """The signals that would have been sent."""
    calls: list[tuple] = []
    monkeypatch.setattr(os, "kill", lambda *args: calls.append(("kill", *args)))
    monkeypatch.setattr(os, "killpg", lambda *args: calls.append(("killpg", *args)))
    return calls


@pytest.mark.parametrize("group", [True, False])
@pytest.mark.parametrize("target", [-1, 0, 1])
def test_an_id_below_2_is_never_signalled(looker, sent, target, group):
    with pytest.raises(ValueError):
        looker.signal(target, signal.SIGKILL, group)
    assert sent == []


@pytest.mark.parametrize("group", [True, False])
@pytest.mark.parametrize("target", [2**31, 2**40])
def test_an_id_that_is_too_large_is_never_signalled(looker, sent, target, group):
    with pytest.raises(ValueError):
        looker.signal(target, signal.SIGTERM, group)
    assert sent == []


@pytest.mark.parametrize("pgid", [2**31, 2**40])
def test_a_group_whose_id_is_too_large_is_not_gone(looker, sent, pgid):
    assert looker.group_gone(pgid) is False
    assert sent == []


def test_the_largest_id_is_accepted(looker, sent):
    largest = 2**31 - 1
    looker.signal(largest, signal.SIGTERM, True)
    looker.signal(largest, signal.SIGTERM, False)
    looker.group_gone(largest)
    assert sent == [
        ("killpg", largest, signal.SIGTERM),
        ("kill", largest, signal.SIGTERM),
        ("killpg", largest, 0),
    ]


def test_the_daemons_own_group_is_never_signalled(looker, sent):
    with pytest.raises(ValueError):
        looker.signal(os.getpgrp(), signal.SIGKILL, True)
    assert sent == []


def test_other_ids_are_signalled(looker, sent, monkeypatch):
    monkeypatch.setattr(os, "getpgrp", lambda: 4242)
    looker.signal(2, signal.SIGTERM, True)
    looker.signal(2, signal.SIGTERM, False)
    looker.signal(4242, signal.SIGTERM, False)  # the group's leader, not the group
    assert sent == [
        ("killpg", 2, signal.SIGTERM),
        ("kill", 2, signal.SIGTERM),
        ("kill", 4242, signal.SIGTERM),
    ]
