"""The worker process: its environment, its default parts, its time limit and its signals.

Most tests call ``main`` in this process, with the context on a replaced stdin.
"""

import contextlib
import copy
import dataclasses
import io
import json
import os
import select
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fake_daemon import fake_daemon, saying, silent, silent_until_left

from evalwright import API_VERSION
from evalwright.adapters import claude_config
from evalwright.adapters.base import RunSpec, SelfTestReport, Trajectory, Usage
from evalwright.adapters.claude_code import ClaudeCode, policy_hash
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.adapters.replay import ReplayHarness
from evalwright.classes.checks import NO_EARLIER_REVIEW, earlier_review_json
from evalwright.cli.client import ClientError
from evalwright.core.clock import FakeClock, SystemClock
from evalwright.core.errors import ErrorCode
from evalwright.daemon.finish_params import parse_finish
from evalwright.drivers.fixture import FixtureDriver
from evalwright.worker import __main__ as entry
from evalwright.worker import grading
from evalwright.worker.context import write_context
from evalwright.worker.env import build_env
from evalwright.worker.grading import load_graders
from evalwright.worker.runner import AttemptContext

START = 1_000_000
RUNNER_TOKEN = "distinctive-" + "ab" * 16
LEASE_TTL_S = 12
SHORT_S = 0.05  # a small CALL_SECONDS
ANSWERED_S = 15.0  # for the one call that is answered: a busy machine may need over SHORT_S
FOREVER = 1_000_000
UNLISTED = ("SSH_AUTH_SOCK", "GH_TOKEN", "EVALWRIGHT_TEST_ONLY")
BIN = Path(sys.executable).parent
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


def response(**result_or_error) -> bytes:
    """A line that the daemon answers with."""
    return (
        json.dumps({"rpc": "2.0", "api": API_VERSION, "id": 1, **result_or_error}).encode() + b"\n"
    )


OK_LINE = response(result={"ok": True})


@contextlib.contextmanager
def process_state_kept() -> Iterator[None]:
    """Put back what the entry point replaces for good: the environment and three handlers."""
    env = dict(os.environ)
    handlers = {signum: signal.getsignal(signum) for signum in STOP_SIGNALS}
    try:
        yield
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
        os.environ.clear()
        os.environ.update(env)


@pytest.fixture(autouse=True)
def _process_state_kept() -> Iterator[None]:
    with process_state_kept():
        # Not ignored, even if the tests run under nohup. A child process gets the default action.
        signal.signal(signal.SIGHUP, lambda *_: None)
        yield


class FakeClient:
    """A daemon that accepts everything."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def call(self, method, params):
        self.calls.append((method, params))
        return {"ok": True}


class SpyHarness(FakeHarness):
    """A fake harness that records the environment it's started in. Its policy is the real one."""

    def __init__(self, clock: FakeClock, duration_s: int = 0, **counts: object) -> None:
        summary = {"schema": 1, "source": "claude_stream", "complete": 1, **counts}
        super().__init__(
            FakeScript(
                clock=clock,
                duration_s=duration_s,
                exit_code=0,
                lines=('{"type":"result"}',),
                artifacts={},
                usage=Usage(None, None, None, None, None, None, harness_version="1.2.3"),
                trajectory=Trajectory((), summary=summary),
                self_test=SelfTestReport(passed=True, report="{}", cost_usd=None),
            )
        )
        self.envs: list[dict[str, str]] = []
        self.on_start: Callable[[RunSpec], object] = lambda run: None

    def start(self, run):
        self.envs.append(dict(os.environ))
        self.on_start(run)
        return super().start(run)

    def policy_hash(self, tools, sandbox):
        return policy_hash(tools, sandbox)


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
        policy_hash=policy_hash(("Read", "Write"), False),
        prompt_sha256="d" * 64,
        harness_version="1.2.3",
        runner_token=RUNNER_TOKEN,
        bridge_token="fictitious-bridge-token",
        wall_clock_s=900,
        lease_ttl_s=LEASE_TTL_S,
        heartbeat_s=3,
    )


@pytest.fixture
def run_main(monkeypatch) -> Callable[..., None]:
    """Run the entry point with a context on stdin."""

    def run(ctx: AttemptContext, socket_path: Path = Path("/example/none.sock"), **parts) -> None:
        data = write_context(ctx, socket_path)
        monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(data)))
        entry.main(**parts)

    return run


def with_fakes(clock: FakeClock, harness: FakeHarness) -> dict:
    """The parts that every test with a fake harness replaces."""
    return {"harness": harness, "clock": clock, "wait": clock.advance}


def tree(folder: Path) -> dict[str, bytes | None]:
    """Every entry below a folder, with a file's bytes."""
    return {
        str(path.relative_to(folder)): path.read_bytes() if path.is_file() else None
        for path in folder.rglob("*")
    }


def test_these_tests_put_back_the_environment_and_the_handlers():
    env, handlers = dict(os.environ), [signal.getsignal(signum) for signum in STOP_SIGNALS]
    with process_state_kept():
        os.environ.clear()
        os.environ["EVALWRIGHT_TEST_ONLY"] = "x"
        for signum in STOP_SIGNALS:
            signal.signal(signum, signal.SIG_IGN)
    assert dict(os.environ) == env
    assert [signal.getsignal(signum) for signum in STOP_SIGNALS] == handlers


# The environment and the context


def test_the_harness_starts_in_exactly_the_allowlisted_environment(ctx, run_main, monkeypatch):
    for name in UNLISTED:
        monkeypatch.setenv(name, "fake")
    monkeypatch.setenv("LANG", "C.UTF-8")
    parent = dict(os.environ)
    clock = FakeClock(START)
    harness, client = SpyHarness(clock), FakeClient()
    run_main(ctx, client=client, **with_fakes(clock, harness))

    run = ctx.run_spec
    expected = build_env(parent, run.task_dir / "work", ctx.home / "cache", run.endpoint_env)
    assert harness.envs == [expected]
    assert expected["EXAMPLE_BASE_URL"] == "http://endpoint.invalid"
    assert not set(UNLISTED) & set(harness.envs[0])
    assert harness.runs == [run]
    assert [method for method, _ in client.calls] == ["worker.heartbeat", "worker.finish"]


@pytest.mark.parametrize("fixture", [True, False])
def test_the_context_comes_back_with_its_types(ctx, run_main, monkeypatch, fixture):
    ctx = dataclasses.replace(ctx, fixture=fixture)
    received = []
    monkeypatch.setattr(entry, "run_attempt", lambda *args, graders: received.append(args[0]))
    run_main(ctx)
    [got] = received
    assert got == ctx
    assert got.fixture is fixture
    assert type(got.run_spec) is RunSpec
    paths = [got.home, got.run_spec.task_dir, got.run_spec.mcp_config, got.run_spec.evidence_dir]
    assert all(isinstance(path, Path) for path in paths)
    assert type(got.run_spec.allowed_tools) is tuple
    assert got.run_spec.endpoint_env == {"EXAMPLE_BASE_URL": "http://endpoint.invalid"}


def test_a_refused_endpoint_variable_ends_it_before_the_first_call(ctx, run_main):
    run_spec = dataclasses.replace(ctx.run_spec, endpoint_env={"GH_TOKEN": "fake"})
    client = FakeClient()
    with pytest.raises(ValueError, match="GH_TOKEN"):
        run_main(dataclasses.replace(ctx, run_spec=run_spec), client=client)
    assert client.calls == []


def test_the_runner_token_is_in_no_file_and_no_child_environment(ctx, run_main, monkeypatch):
    launched, printed = [], []
    real_init = subprocess.Popen.__init__

    def init(self, *args, **kwargs):
        env = kwargs.get("env")
        launched.append(dict(os.environ if env is None else env))
        real_init(self, *args, **kwargs)

    def start_a_child(run):
        code = "import json, os; print(json.dumps(dict(os.environ)))"
        done = subprocess.run([sys.executable, "-c", code], stdout=subprocess.PIPE, check=True)
        printed.append(json.loads(done.stdout))

    monkeypatch.setattr(subprocess.Popen, "__init__", init)
    clock = FakeClock(START)
    harness, client = SpyHarness(clock), FakeClient()
    harness.on_start = start_a_child
    run_main(ctx, client=client, **with_fakes(clock, harness))

    assert client.calls[-1][1]["auth"] == {"token": RUNNER_TOKEN}  # the one place it goes to
    files = [path for path in ctx.home.rglob("*") if path.is_file()]
    assert ctx.run_spec.mcp_config in files
    assert ctx.run_spec.evidence_dir / "run.json" in files
    for path in files:
        assert RUNNER_TOKEN.encode() not in path.read_bytes(), path
    assert printed and launched
    for env in [*harness.envs, *launched, *printed]:
        assert RUNNER_TOKEN not in repr(env)


# What it uses when nothing is replaced


def test_by_default_it_runs_claude_code_and_calls_the_socket_from_stdin(
    ctx, run_main, short_tmp, monkeypatch
):
    received = []

    def record(ctx, harness, client, clock, wait, graders):
        handlers = [signal.getsignal(signum) for signum in STOP_SIGNALS]
        received.append((harness, clock, wait, handlers, dict(os.environ)))
        assert client.call("worker.heartbeat", {"attempt_id": 41}) == {"ok": True}

    monkeypatch.setattr(entry, "run_attempt", record)
    monkeypatch.setenv("GH_TOKEN", "fake")
    socket_path = short_tmp / "other.sock"
    with fake_daemon(socket_path, saying(OK_LINE)) as daemon:
        run_main(ctx, socket_path)

    [(harness, clock, wait, handlers, env)] = received
    assert type(harness) is ClaudeCode
    assert harness._home == ctx.home
    assert harness._parent_env == env
    assert harness._parent_env is not os.environ
    assert "GH_TOKEN" not in env
    assert type(clock) is SystemClock
    assert harness._clock is clock
    assert wait is time.sleep
    assert handlers == [entry._stop] * 3
    [request] = [json.loads(line) for line in daemon.requests]
    assert request["method"] == "worker.heartbeat"
    assert request["params"] == {"attempt_id": 41}
    assert not (ctx.home / "config.yaml").exists()


def test_with_a_recording_it_replays_that_one(ctx, run_main, monkeypatch, tmp_path):
    received = []
    monkeypatch.setattr(entry, "run_attempt", lambda *args, graders: received.append(args[1]))
    clock = FakeClock(START)
    run_main(dataclasses.replace(ctx, recording=tmp_path / "recording"), clock=clock)
    [harness] = received
    assert type(harness) is ReplayHarness
    assert harness._recording == tmp_path / "recording"
    assert harness._clock is clock


def test_a_call_that_gets_no_answer_ends_at_the_time_limit(short_tmp, monkeypatch, no_hang):
    assert entry.CALL_SECONDS == 10.0
    monkeypatch.setattr(entry, "CALL_SECONDS", SHORT_S)
    client = entry.SocketClient(short_tmp, short_tmp / "s")
    with fake_daemon(short_tmp / "s", silent):
        started = time.monotonic()
        with pytest.raises(ClientError, match="in time"):
            client.call("worker.heartbeat", {})
        assert SHORT_S <= time.monotonic() - started < 10.0


# Grading

EVALS = Path(__file__).resolve().parents[2] / "evals"
KNOWN_PASS = Path(__file__).resolve().parents[1] / "evals/cases/mr-none-check/known-pass"
FIXTURE = "mr-none-check"
MARKER = "brown-fox"  # stands for the text of an exception
PRIVATE = "distinctive-evals"  # a folder in both grading paths


def graded_with(ctx: AttemptContext, evals: Path) -> AttemptContext:
    """The context with the grading paths that the daemon puts together for ``evals``."""
    return dataclasses.replace(
        ctx, fixture_dir=evals / "fixtures" / FIXTURE, graders_file=evals / "graders.py"
    )


@pytest.fixture
def evals(tmp_path: Path) -> Path:
    """A copy of the repo's ``evals/`` that a test may change."""
    return shutil.copytree(EVALS, tmp_path / PRIVATE)


@pytest.fixture
def review(ctx: AttemptContext) -> AttemptContext:
    """A review of the fixture, whose source is in the task folder."""
    work = ctx.run_spec.task_dir / "work"
    shutil.rmtree(work)
    FixtureDriver(EVALS / "fixtures").fetch(f"fixture://{FIXTURE}", work)
    (work / "earlier_review.json").write_bytes(earlier_review_json(NO_EARLIER_REVIEW))
    return dataclasses.replace(ctx, class_outputs=("review.md", "review.json"))


def finish_of(client: FakeClient) -> dict:
    """The params of the one ``worker.finish``, which the daemon would take."""
    [params] = [params for method, params in client.calls if method == "worker.finish"]
    parse_finish(params)
    return params


def test_a_fixture_task_is_graded_with_the_repos_graders(review, run_main):
    clock, client = FakeClock(START), FakeClient()
    harness = SpyHarness(clock, refusals=0, caps_hit=None, loops=0)
    harness.on_start = lambda run: shutil.copy(
        KNOWN_PASS / "review.json", run.task_dir / "artifacts"
    )
    run_main(graded_with(review, EVALS), client=client, **with_fakes(clock, harness))

    finish = finish_of(client)
    assert (finish["outcome"], finish["error_code"]) == ("ok", None)
    names = [grade["grader"] for grade in finish["grades"]]
    rules = ["no_refusals", "no_caps_hit", "no_loops"]
    assert names == [*sorted(load_graders(EVALS / "graders.py")), *rules]
    # They got the right evidence, summary and answer key.
    assert [grade for grade in finish["grades"] if not grade["passed"]] == []
    written = (review.run_spec.evidence_dir / "grades.json").read_bytes()
    assert json.loads(written) == finish["grades"]


def test_the_graders_are_loaded_once_and_before_the_harness_starts(
    ctx, run_main, evals, monkeypatch
):
    events = []

    def load(path):
        graders = load_graders(path)
        events.append(("loaded", path))
        return graders

    monkeypatch.setattr(grading, "load_graders", load)
    clock, client = FakeClock(START), FakeClient()
    harness = SpyHarness(clock)

    def on_start(run):
        events.append("started")
        (evals / "graders.py").write_text("GRADERS = {}\n")

    harness.on_start = on_start
    run_main(graded_with(ctx, evals), client=client, **with_fakes(clock, harness))
    assert events == [("loaded", evals / "graders.py"), "started"]
    assert len(finish_of(client)["grades"]) > 3  # by the graders as they were


@pytest.mark.parametrize("with_paths", [False, True])
def test_a_real_task_loads_no_graders(ctx, run_main, monkeypatch, with_paths):
    loaded, received = [], []
    monkeypatch.setattr(grading, "load_graders", loaded.append)
    monkeypatch.setattr(entry, "run_attempt", lambda *args, graders: received.append(graders))
    ctx = dataclasses.replace(graded_with(ctx, EVALS) if with_paths else ctx, fixture=False)
    run_main(ctx)
    assert loaded == []
    assert received == [None]


def no_fixture_path(ctx: AttemptContext) -> AttemptContext:
    return dataclasses.replace(ctx, fixture_dir=None)


def no_graders_path(ctx: AttemptContext) -> AttemptContext:
    return dataclasses.replace(ctx, graders_file=None)


def no_folder(ctx: AttemptContext) -> AttemptContext:
    shutil.rmtree(ctx.fixture_dir)
    return ctx


def a_file_for_a_folder(ctx: AttemptContext) -> AttemptContext:
    shutil.rmtree(ctx.fixture_dir)
    ctx.fixture_dir.write_text("")
    return ctx


def no_graders_file(ctx: AttemptContext) -> AttemptContext:
    ctx.graders_file.unlink()
    return ctx


def graders_that_raise(ctx: AttemptContext) -> AttemptContext:
    ctx.graders_file.write_text(f"raise RuntimeError('{MARKER}')\n")
    return ctx


def no_graders(ctx: AttemptContext) -> AttemptContext:
    ctx.graders_file.write_text("GRADERS = {}\n")
    return ctx


@pytest.mark.parametrize(
    ("breaks", "detail"),
    [
        (no_fixture_path, "the context has no fixture_dir"),
        (no_graders_path, "the context has no graders_file"),
        (no_folder, "there is no fixture folder mr-none-check"),
        (a_file_for_a_folder, "there is no fixture folder mr-none-check"),
        (no_graders_file, "graders.py is missing or can't be loaded"),
        (graders_that_raise, "graders.py is missing or can't be loaded"),
        (no_graders, "graders.py has no graders"),
    ],
)
def test_graders_that_cannot_be_loaded_are_one_failed_grade(ctx, run_main, evals, breaks, detail):
    clock, client = FakeClock(START), FakeClient()
    ctx = breaks(graded_with(ctx, evals))
    harness = SpyHarness(clock)
    run_main(ctx, client=client, **with_fakes(clock, harness))

    finish = finish_of(client)
    assert finish["outcome"] == "ok"
    expected = {"grader": "graders_loaded", "version": 1, "passed": False, "value": 0.0}
    assert finish["grades"] == [{**expected, "detail": detail}]
    assert json.loads((ctx.run_spec.evidence_dir / "grades.json").read_bytes()) == finish["grades"]
    for private in (MARKER, PRIVATE):
        assert private not in repr(finish)


@pytest.mark.parametrize("breaks", [None, no_folder, no_graders_file, graders_that_raise])
def test_the_harness_learns_neither_grading_path(ctx, run_main, evals, breaks):
    ctx = graded_with(ctx, evals)
    if breaks is not None:
        ctx = breaks(ctx)
    assert PRIVATE in str(ctx.fixture_dir) and PRIVATE in str(ctx.graders_file)
    task_dir = ctx.run_spec.task_dir
    clock = FakeClock(START)
    harness = SpyHarness(clock)
    at_start = []
    harness.on_start = lambda run: at_start.append(tree(task_dir))
    run_main(ctx, client=FakeClient(), **with_fakes(clock, harness))

    [run], [env], [files] = harness.runs, harness.envs, at_start
    values = [getattr(run, field.name) for field in dataclasses.fields(run)]
    assert "run/mcp.json" in files
    after = tree(task_dir)
    assert "artifacts/grades.json" in after
    for shown in (values, env, files, after):
        assert PRIVATE not in repr(shown)


# A daemon that accepts connections and doesn't answer


def answers_once(daemon, conn) -> None:
    """Answer the first request, then no other."""
    if len(daemon.requests) == 1:
        conn.sendall(OK_LINE)
    else:
        silent_until_left(daemon, conn)


@pytest.fixture
def run_with_daemon(ctx, run_main, short_tmp, monkeypatch):
    """Run the entry point with the real client and a fake daemon.

    Returns a list that gets each call: its method, its params and its time on the fake clock.
    ``CALL_SECONDS`` is ``first_call_s`` for the first call and ``SHORT_S`` for the others.
    """
    sent: list[tuple[str, dict, int]] = []

    def run(answer, harness: FakeHarness, clock: FakeClock, first_call_s: float) -> None:
        real_call = entry.call
        monkeypatch.setattr(entry, "CALL_SECONDS", first_call_s)

        def call(method, params, **kwargs):
            sent.append((method, copy.deepcopy(params), clock.now() - START))
            try:
                return real_call(method, params, **kwargs)
            finally:
                monkeypatch.setattr(entry, "CALL_SECONDS", SHORT_S)

        monkeypatch.setattr(entry, "call", call)
        with fake_daemon(short_tmp / "s", answer):
            run_main(ctx, short_tmp / "s", **with_fakes(clock, harness))

    run.sent = sent
    return run


def test_a_finish_without_an_answer_is_sent_again_until_the_lease_is_over(run_with_daemon, no_hang):
    clock = FakeClock(START)
    harness = SpyHarness(clock)
    with pytest.raises(ClientError):
        run_with_daemon(answers_once, harness, clock, ANSWERED_S)
    assert [(method, at) for method, _, at in run_with_daemon.sent] == [
        ("worker.heartbeat", 0),
        ("worker.finish", 0),
        ("worker.finish", 5),
        ("worker.finish", 10),
    ]
    first, *others = [params for _, params, _ in run_with_daemon.sent[1:]]
    assert others == [first, first]
    assert harness.cancels == []


def test_a_harness_that_never_exits_is_cancelled_once_the_lease_is_over(run_with_daemon, no_hang):
    clock = FakeClock(START)
    harness = SpyHarness(clock, duration_s=FOREVER)
    # The runner only sends this group on. It would look at it once the harness has exited.
    harness.on_start = lambda run: (run.task_dir / "run/harness.pgid").write_text("4242 777")
    run_with_daemon(answers_once, harness, clock, ANSWERED_S)
    assert len(harness.cancels) == 1
    assert [(method, at) for method, _, at in run_with_daemon.sent] == [
        ("worker.heartbeat", at) for at in [0, 0, 3, 6, 9, 12]
    ]


def test_nothing_is_touched_when_the_first_heartbeat_never_gets_an_answer(
    ctx, run_with_daemon, no_hang
):
    before = tree(ctx.run_spec.task_dir)
    clock = FakeClock(START)
    harness = SpyHarness(clock)
    with pytest.raises(ClientError):
        run_with_daemon(silent_until_left, harness, clock, SHORT_S)
    assert [(method, at) for method, _, at in run_with_daemon.sent] == [
        ("worker.heartbeat", at) for at in [0, 5, 10]
    ]
    assert harness.envs == []
    assert tree(ctx.run_spec.task_dir) == before
    assert not ctx.run_spec.evidence_dir.exists()


# Signals

# A harness with a child of its own. It writes to the fifo in its arguments once both are there. If
# the fifo is gone, the test is over, and it fails at once.
HARNESS = """
import os, signal, subprocess, sys
if sys.argv[2] == "ignore":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
ready = os.open(sys.argv[1], os.O_WRONLY)
subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])
os.write(ready, b"x")
os.close(ready)
while True:
    signal.pause()
"""


class SkippingClock(SystemClock):
    """The real time, plus what a test has skipped."""

    skipped_ms = 0

    def monotonic_ms(self):
        return super().monotonic_ms() + self.skipped_ms


class RealHarness(ClaudeCode):
    """The real adapter, but it never asks ``claude`` for its version."""

    cancelled = 0

    def version(self):
        return "1.2.3"

    def cancel(self, h, grace_s=10):
        self.cancelled += 1
        super().cancel(h, grace_s)


def group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def recorded_pgid(ctx: AttemptContext) -> int:
    return int((ctx.run_spec.task_dir / "run/harness.pgid").read_text().split()[0])


def end_harness(ctx: AttemptContext, fifo: Path) -> None:
    """Kill what a failed test has left of its harness. The runner must have ended."""
    fifo.unlink()  # first: a harness whose group isn't on disk yet then ends by itself
    with contextlib.suppress(FileNotFoundError):
        pgid = recorded_pgid(ctx)
        if group_exists(pgid):
            os.killpg(pgid, signal.SIGKILL)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (signal.SIGTERM, None),
        (signal.SIGINT, None),
        (signal.SIGHUP, None),
        (signal.SIGTERM, signal.SIGTERM),
        (signal.SIGTERM, signal.SIGINT),
        (signal.SIGTERM, signal.SIGHUP),
        (signal.SIGINT, signal.SIGTERM),
        (signal.SIGINT, signal.SIGHUP),
        (signal.SIGHUP, signal.SIGHUP),
        (signal.SIGHUP, signal.SIGTERM),
        (signal.SIGHUP, signal.SIGINT),
    ],
)
def test_a_signal_stops_the_whole_harness_before_the_process_ends(
    ctx, run_main, tmp_path, monkeypatch, no_hang, first, second
):
    """With a ``second`` signal, the harness ignores SIGTERM and has to be killed."""
    fifo = tmp_path / "ready"
    os.mkfifo(fifo)
    argv = [sys.executable, "-c", HARNESS, str(fifo), "ignore" if second else "obey"]
    monkeypatch.setattr(claude_config, "command", lambda *_: argv)
    clock = SkippingClock()
    pgids, sent_later, to_the_group = [], [], []
    real_killpg = os.killpg

    def killpg(pgid, signum):
        if signum != 0:
            to_the_group.append(signum)
        real_killpg(pgid, signum)

    monkeypatch.setattr(os, "killpg", killpg)

    def wait(seconds):
        """The runner's first wait, while the harness runs."""
        assert fifo.read_text() == "x"
        pgids.append(recorded_pgid(ctx))
        assert group_exists(pgids[0])
        signal.raise_signal(first)

    def sleep(seconds):
        """The adapter's waits. The first one after the signal is in the grace period."""
        if pgids and second and not sent_later:
            sent_later.append(second)
            assert group_exists(pgids[0])
            signal.raise_signal(second)
            clock.skipped_ms += 10_000
        threading.Event().wait(seconds)

    harness = RealHarness(ctx.home, {"PATH": f"{BIN}:{os.defpath}"}, clock, sleep=sleep)
    client = FakeClient()
    try:
        with pytest.raises((SystemExit, KeyboardInterrupt)) as ended:
            run_main(ctx, harness=harness, client=client, clock=clock, wait=wait)
        assert not group_exists(pgids[0])
    finally:
        end_harness(ctx, fifo)
    if first == signal.SIGINT:
        assert ended.type is KeyboardInterrupt
    else:
        assert issubclass(ended.type, SystemExit)
        assert ended.value.code == {signal.SIGTERM: 143, signal.SIGHUP: 129}[first]
    assert len(sent_later) == (second is not None)
    # One that obeys SIGTERM is not left to run until the end of its grace period.
    assert to_the_group == [signal.SIGTERM, *([signal.SIGKILL] if second else [])]
    assert harness.cancelled == 1  # the second signal didn't interrupt it
    assert [signal.getsignal(signum) for signum in STOP_SIGNALS] == [signal.SIG_IGN] * 3
    assert "worker.finish" not in [method for method, _ in client.calls]


# What it says when it ends early


@pytest.fixture
def run_entry(ctx, monkeypatch) -> Callable[..., int]:
    """Call what the module calls, with the context on stdin, and return the exit code."""

    def run_entry(*argv: str, socket_path: Path = Path("/example/none.sock"), **parts) -> int:
        data = write_context(ctx, socket_path)
        monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(data)))
        return entry.run(argv, **parts)

    return run_entry


def ended_line(error: str) -> str:
    return f"evalwright: worker of attempt 41 ended: {error}\n"


def test_an_attempt_that_is_reported_ends_with_0_and_says_nothing(run_entry, capsys):
    clock, client = FakeClock(START), FakeClient()
    assert run_entry("--debug", client=client, **with_fakes(clock, SpyHarness(clock))) == 0
    assert finish_of(client)["outcome"] == "ok"
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("error", [RuntimeError, SystemExit])
def test_an_errors_message_is_shown_only_with_debug(run_entry, capsys, error):
    clock = FakeClock(START)
    harness = SpyHarness(clock)

    def fail(run):
        raise error(f"{MARKER}\n\x1b[31mred")

    harness.on_start = fail
    parts = {"client": FakeClient(), **with_fakes(clock, harness)}
    assert run_entry(**parts) == 1
    assert capsys.readouterr() == ("", ended_line(error.__name__))

    assert run_entry("--debug", **parts) == 1
    out, err = capsys.readouterr()
    first, second, *others = err.splitlines(keepends=True)
    assert (out, first) == ("", ended_line(error.__name__))
    assert "Traceback" in second
    assert MARKER in "".join(others)
    assert "\x1b" not in err


@pytest.mark.parametrize(
    ("answer", "error"),
    [(None, "DaemonNotRunningError"), (silent_until_left, "NoUsableAnswerError")],
)
def test_a_daemon_that_never_answers_is_one_line(
    run_entry, short_tmp, monkeypatch, capsys, no_hang, answer, error
):
    monkeypatch.setattr(entry, "CALL_SECONDS", SHORT_S)
    clock = FakeClock(START)
    socket_path = short_tmp / "s"
    with fake_daemon(socket_path, answer) if answer else contextlib.nullcontext():
        code = run_entry(socket_path=socket_path, **with_fakes(clock, SpyHarness(clock)))
    assert code == 1
    assert capsys.readouterr() == ("", ended_line(error))


def test_a_signal_during_the_last_line_changes_nothing(run_entry, monkeypatch):
    lines = []

    def log(message):
        for signum in STOP_SIGNALS:
            signal.raise_signal(signum)
        lines.append(message)

    monkeypatch.setattr(entry, "log", log)
    clock = FakeClock(START)
    harness = SpyHarness(clock)
    harness.on_start = lambda run: 1 / 0
    assert run_entry(client=FakeClient(), **with_fakes(clock, harness)) == 1
    assert lines == ["worker of attempt 41 ended: ZeroDivisionError"]


# The real process

WORKER = (sys.executable, "-m", "evalwright.worker")


@contextlib.contextmanager
def worker(
    ctx: AttemptContext,
    socket_path: Path,
    path: str = os.defpath,
    *,
    command: tuple[str, ...] = WORKER,
    cut_off: int = 0,
    **output,
) -> Iterator[subprocess.Popen]:
    """``python -m evalwright.worker`` with the context on stdin. ``path`` is its ``PATH``.

    ``cut_off`` is how many bytes of the context's end are missing.
    """
    data = write_context(ctx, socket_path)
    with subprocess.Popen(
        command,
        env={"PATH": path},
        stdin=subprocess.PIPE,
        **(output or {"stderr": subprocess.PIPE}),
    ) as process:
        try:
            process.stdin.write(data[: len(data) - cut_off])
            process.stdin.close()
            yield process
        finally:
            process.kill()


def test_the_module_runs_the_attempt_from_stdin(ctx, short_tmp):
    error = {"code": int(ErrorCode.LEASE_LOST), "message": "the lease is lost"}
    before = tree(ctx.home)
    with (
        fake_daemon(short_tmp / "s", saying(response(error=error))) as daemon,
        worker(ctx, short_tmp / "s") as process,
    ):
        stderr = process.stderr.read()
        assert process.wait(30) == 1
    assert stderr.decode() == ended_line("EvalwrightError")
    [request] = [json.loads(line) for line in daemon.requests]
    assert request["method"] == "worker.heartbeat"
    assert request["params"] == {"attempt_id": 41, "auth": {"token": RUNNER_TOKEN}}
    assert tree(ctx.home) == before


@pytest.mark.parametrize(
    ("signum", "code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)]
)
def test_a_signal_ends_the_process_with_its_code(ctx, short_tmp, signum, code):
    with (
        fake_daemon(short_tmp / "s", silent) as daemon,
        worker(ctx, short_tmp / "s") as process,
    ):
        assert daemon.asked.wait(30)
        process.send_signal(signum)
        assert process.wait(30) == code
        assert process.stderr.read() == b""


# Runs the module as ``python -m`` does, and gets the signal in its argument during the imports.
SIGNALLED_EARLY = """
import runpy, signal, sys
class Finder:
    def find_spec(self, name, path, target=None):
        if name == "evalwright.adapters.claude_code":
            signal.raise_signal(int(sys.argv[1]))
sys.meta_path.insert(0, Finder())
runpy.run_module("evalwright.worker", run_name="__main__")
"""


@pytest.mark.parametrize(("signum", "code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
def test_a_signal_during_the_imports_ends_it_as_quietly(signum, code):
    done = subprocess.run(
        [sys.executable, "-c", SIGNALLED_EARLY, str(int(signum))],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
    )
    assert (done.returncode, done.stdout, done.stderr) == (code, b"", b"")


@pytest.mark.parametrize("flags", [(), ("--debug",)])
def test_a_cut_off_context_is_one_line_with_nothing_of_it(ctx, short_tmp, flags):
    with worker(ctx, short_tmp / "s", command=(*WORKER, *flags), cut_off=1) as process:
        stderr = process.stderr.read().decode()
        assert process.wait(30) == 1
    first, *trace = stderr.splitlines()
    assert first == "evalwright: worker ended: ValueError"
    assert bool(trace) == bool(flags)
    for private in (RUNNER_TOKEN, ctx.bridge_token, ctx.attempt_uid, str(ctx.home), short_tmp.name):
        assert private not in stderr


class FakeProgram:
    """A ``claude`` for a worker process: it's ``HARNESS``, in the first folder of ``path``."""

    def __init__(self, ctx: AttemptContext, folder: Path) -> None:
        self._ctx = ctx
        self.fifo = folder / "ready"
        os.mkfifo(self.fifo)
        folder = folder / "bin"
        folder.mkdir()
        run = shlex.join([sys.executable, "-c", HARNESS, str(self.fifo), "obey"])
        script = f'#!/bin/sh\nif [ "$1" = --version ]; then echo 1.2.3; exit; fi\nexec {run}\n'
        (folder / "claude").write_text(script)
        (folder / "claude").chmod(0o755)
        self.path = f"{folder}:{BIN}:{os.defpath}"

    def wait_until_ready(self) -> int:
        """Return its process group once it and its child run."""
        # Open for writing too, or it might be readable, and at its end, before the harness is up.
        with open(os.open(self.fifo, os.O_RDWR), "rb", buffering=0) as ready:
            readable, _, _ = select.select([ready], [], [], 30)
            assert readable, "the harness did not start"
        pgid = recorded_pgid(self._ctx)
        assert group_exists(pgid)
        return pgid


@pytest.fixture
def program(ctx, tmp_path) -> Iterator[FakeProgram]:
    program = FakeProgram(ctx, tmp_path)
    yield program
    end_harness(ctx, program.fifo)


@pytest.mark.parametrize(("signum", "code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
def test_a_signal_while_the_harness_runs_stops_it_and_prints_nothing(
    ctx, short_tmp, program, signum, code
):
    with (
        fake_daemon(short_tmp / "s", saying(OK_LINE)),
        worker(ctx, short_tmp / "s", program.path) as process,
    ):
        pgid = program.wait_until_ready()
        process.send_signal(signum)
        assert process.wait(30) == code
        assert not group_exists(pgid)
        assert process.stderr.read() == b""


def test_a_harness_that_cannot_be_started_is_one_line_without_a_path(ctx, short_tmp, program):
    path = program.path.replace(f":{BIN}:", ":")  # without the ``evalwright`` that launches it
    assert shutil.which("claude", path=path) and not shutil.which("evalwright", path=path)
    with (
        fake_daemon(short_tmp / "s", saying(OK_LINE)),
        worker(ctx, short_tmp / "s", path) as process,
    ):
        stderr = process.stderr.read().decode()
        assert process.wait(30) == 1
    assert stderr == ended_line("FileNotFoundError")
    assert "/" not in stderr


@contextlib.contextmanager
def closed_stderr(kind: str) -> Iterator[dict]:
    """Arguments for ``worker``: its stderr is closed, or is a pipe that nobody reads."""
    if kind == "closed":
        command = ("/bin/sh", "-c", 'exec "$@" 2>&-', "sh", *WORKER, "--debug")
        yield {"command": command, "stdout": subprocess.DEVNULL}
        return
    reading, writing = os.pipe()
    os.close(reading)
    with open(writing, "wb") as unread:
        yield {"command": (*WORKER, "--debug"), "stderr": unread}


@pytest.mark.parametrize("kind", ["closed", "unread"])
def test_a_closed_stderr_changes_nothing_after_a_signal(ctx, short_tmp, program, kind):
    with (
        closed_stderr(kind) as options,
        fake_daemon(short_tmp / "s", saying(OK_LINE)),
        worker(ctx, short_tmp / "s", program.path, **options) as process,
    ):
        pgid = program.wait_until_ready()
        process.send_signal(signal.SIGTERM)
        assert process.wait(30) == 143
        assert not group_exists(pgid)


@pytest.mark.parametrize("kind", ["closed", "unread"])
def test_a_closed_stderr_changes_nothing_after_an_error(ctx, short_tmp, program, kind):
    refusal = response(error={"code": int(ErrorCode.INVALID_STATE), "message": "refused"})

    def answer(daemon, conn):
        """Accept the first heartbeat and refuse the one that names the harness."""
        conn.sendall(OK_LINE if len(daemon.requests) == 1 else refusal)

    with (
        closed_stderr(kind) as options,
        fake_daemon(short_tmp / "s", answer),
        worker(ctx, short_tmp / "s", program.path, **options) as process,
    ):
        assert process.wait(30) == 1
        assert not group_exists(recorded_pgid(ctx))


def test_a_sighup_stops_the_harness_when_nobody_reads_the_output(ctx, short_tmp, program):
    reading, writing = os.pipe()
    os.close(reading)
    with (
        open(writing, "wb") as unread,
        fake_daemon(short_tmp / "s", saying(OK_LINE)),
        worker(ctx, short_tmp / "s", program.path, stdout=unread, stderr=unread) as process,
    ):
        pgid = program.wait_until_ready()
        process.send_signal(signal.SIGHUP)
        assert process.wait(30) == 129
        assert not group_exists(pgid)


def test_a_worker_started_with_sighup_ignored_ends_only_on_sigterm(ctx, short_tmp, program):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)  # the worker inherits it, as from nohup
    signalled = threading.Event()

    def answer(daemon, conn):
        signalled.wait(30)
        conn.sendall(OK_LINE)

    with (
        fake_daemon(short_tmp / "s", answer) as daemon,
        worker(ctx, short_tmp / "s", program.path) as process,
    ):
        assert daemon.asked.wait(30)
        process.send_signal(signal.SIGHUP)
        signalled.set()
        pgid = program.wait_until_ready()  # so it has run on
        process.send_signal(signal.SIGHUP)
        process.send_signal(signal.SIGTERM)
        assert process.wait(30) == 143
        assert not group_exists(pgid)
