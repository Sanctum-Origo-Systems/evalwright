"""One attempt from start to ``worker.finish``, with a fake harness, clock and daemon.

Nothing here waits: the fake ``wait`` moves the fake clock on.
"""

import ast
import copy
import dataclasses
import errno
import hashlib
import json
import os
import re
import runpy
import signal
import subprocess
import threading
import uuid
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from daemon.test_finish_routing import Served
from selftest_agent import API_ERROR, REFUSED_BY_THE_PROVIDER
from task_daemon import serve

from evalwright.adapters import claude_code
from evalwright.adapters.base import (
    RunResult,
    RunSpec,
    RunStatus,
    SelfTestReport,
    Trajectory,
    Usage,
)
from evalwright.adapters.claude_code import ClaudeCode
from evalwright.adapters.claude_stream import StreamTrajectory, read_usage, to_trajectory
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.adapters.sandbox_gate import SandboxGate
from evalwright.cli.client import ClientError, DaemonNotRunningError, call
from evalwright.cli.launch import process_start_time
from evalwright.cli.main import build_parser, main
from evalwright.config.load import Config
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel
from evalwright.daemon.finish_params import parse_finish
from evalwright.mcp.worker_server import server_from_env
from evalwright.worker import folders, runner
from evalwright.worker.folders import RUNNER_FILES
from evalwright.worker.grading import grade_attempt, load_graders
from evalwright.worker.runner import AttemptContext, run_attempt

START = 1_000_000
DURATION_S = 60
RUNNER_TOKEN = "fictitious-runner-token"
BRIDGE_TOKEN = "fictitious-bridge-token"
GROUP, GROUP_STARTED_AT = 4242, 777
OLD_GROUP = 4000
SOURCE = "fixture://lazy-dog"
META = {"schema": "meta.v1", "source": SOURCE, "base": "main", "head": "add-fox"}
NO_EARLIER = {"schema": "earlier_review.v1", "task_id": None, "comments": []}
PATCH = """\
diff --git a/app.py b/app.py
new file mode 100644
index 0000000..1111111
--- /dev/null
+++ b/app.py
@@ -0,0 +1 @@
+x = 1
"""
# A review without comments, exactly as the runner writes it.
REVIEW = {
    "review.md": (
        "# Review\n\nSuggestion for the merge request, worked out from the severities of the "
        "model's comments. It is not a decision, and it can't know what the model missed:\n\n"
        "    Suggestion: none (there is no comment to go by)\n\n"
        f"Source:\n\n    {SOURCE}\n\nBase:\n\n    main\n\nHead:\n\n    add-fox\n\n"
        "## Comments\n\nThere are no comments.\n"
    ),
    "review.json": json.dumps({"schema": "review.v1", "source": SOURCE, "comments": []}, indent=2)
    + "\n",
}
EVENTS = ({"v": 1, "seq": 1, "t_ms": 0, "type": "result", "status": "ok"},)
SUMMARY = {"schema": 1, "source": "claude_stream", "complete": 1, "turns": 6, "caps_hit": None}
GRADES = [{"grader": "schema", "version": 1, "passed": True, "value": 1.0, "detail": "café"}]
LEFTOVERS = ("harness.pgid", "harness.jsonl", "hooks.jsonl")
FIRST_HEARTBEAT = {"attempt_id": 41, "auth": {"token": RUNNER_TOKEN}}
OK = {"ok": True}
CANCELLED = {"ok": True, "cancelled": True}
DOWN = DaemonNotRunningError("no daemon is running")
BAD_TOKEN = EvalwrightError(ErrorCode.BAD_TOKEN)
LEASE_LOST = EvalwrightError(ErrorCode.LEASE_LOST)
INVALID_STATE = EvalwrightError(ErrorCode.INVALID_STATE)
FOREVER = 1_000_000


class FakeClient:
    """Records each call to the daemon, with the time it was made.

    A call gets the next of its method's ``replies``, where an exception is raised, and ``OK``
    once they are used up. During an outage, in seconds since the start, no call gets a reply.
    """

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self.calls: list[tuple[str, dict, int]] = []
        self.replies: dict[str, list[dict | BaseException]] = {}
        self.outages: list[range] = []
        self.on_call: Callable[[str], object] = lambda method: None

    def call(self, method, params):
        self.calls.append((method, copy.deepcopy(params), self._clock.now()))
        elapsed = self._clock.now() - START
        self.on_call(method)
        if any(elapsed in outage for outage in self.outages):
            raise DaemonNotRunningError(f"no daemon at {elapsed} s")
        replies = self.replies.get(method)
        reply = replies.pop(0) if replies else OK
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def params(self, method: str) -> list[dict]:
        return [params for name, params, _ in self.calls if name == method]

    def times(self, method: str) -> list[int]:
        return [at - START for name, _, at in self.calls if name == method]


class WritingHarness(FakeHarness):
    """A fake harness that also writes ``artifacts/`` files, and its process group when told to.

    Its policy hash is ``policy`` for any arguments, and ``hashed`` holds those of each call.
    """

    def __init__(self, script: FakeScript, outputs: Mapping[str, str]) -> None:
        super().__init__(script)
        self.outputs = outputs
        self.policy = "b" * 64
        self.hashed: list[tuple[tuple[str, ...], bool]] = []
        self.started: list[RunSpec] = []
        self.on_start: Callable[[Path], object] = lambda task_dir: None
        self.on_cancel: Callable[[], object] = lambda: None
        self.read: list[str] = []  # the calls that need a finished run

    def play(self, **changes) -> None:
        """Change the script of the runs to come."""
        self._script = dataclasses.replace(self._script, **changes)

    def policy_hash(self, tools, sandbox):
        self.hashed.append((tools, sandbox))
        return self.policy

    def start(self, run):
        self.started.append(run)
        self.on_start(run.task_dir)
        for name, content in self.outputs.items():
            (run.task_dir / "artifacts" / name).write_text(content, encoding="utf-8")
        return super().start(run)

    def collect(self, h):
        self.read.append("collect")
        return super().collect(h)

    def trajectory(self, h):
        self.read.append("trajectory")
        return super().trajectory(h)

    def cancel(self, h, grace_s=10):
        super().cancel(h, grace_s)
        self.on_cancel()


class UseLog:
    """Passes everything on to a harness, and records which of its attributes were used."""

    def __init__(self, harness: FakeHarness) -> None:
        self._harness = harness
        self.used: list[str] = []

    def __getattr__(self, name):
        self.used.append(name)
        return getattr(self._harness, name)


class Attempt:
    """An attempt that is ready to run, and everything around it."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.task_dir = home / "tasks/7"
        for folder in ["artifacts", "work/files", "run"]:
            (self.task_dir / folder).mkdir(parents=True)
        (self.task_dir / "spec.md").write_text("# Spec\n")
        (self.task_dir / "work/files/app.py").write_text("x = 1\n")
        (self.task_dir / "work/diff.patch").write_text(PATCH)
        (self.task_dir / "work/meta.json").write_text(json.dumps(META))
        (self.task_dir / "work/earlier_review.json").write_text(json.dumps(NO_EARLIER))
        (home / "evidence").mkdir()
        self.clock = FakeClock(START)
        self.client = FakeClient(self.clock)
        self.groups: dict[int, int] = {}  # each live process group and its leader's start time
        self.on_wait: Callable[[int], object] = lambda elapsed: None
        script = FakeScript(
            clock=self.clock,
            duration_s=DURATION_S,
            exit_code=0,
            lines=('{"type":"result"}',),
            artifacts={},  # the fake would write these to the evidence folder
            usage=Usage(0.41, 120, 40, 61500, 6, "model-x", harness_version="1.2.3"),
            trajectory=Trajectory(EVENTS, summary=SUMMARY),
            self_test=SelfTestReport(passed=True, report="{}", cost_usd=None),
        )
        self.harness = WritingHarness(script, REVIEW)
        self.ctx = AttemptContext(
            attempt_id=41,
            attempt_uid="01FICTITIOUSATTEMPTUID0001",
            n=1,
            home=home,
            run_spec=RunSpec(
                task_dir=self.task_dir,
                prompt="Review the merge request.",
                turn_cap=5,
                allowed_tools=("Read", "Write"),
                endpoint_env={},
                mcp_config=self.task_dir / "run/mcp.json",
                sandbox=False,
                evidence_dir=home / "evidence/uid-1",
            ),
            fixture=False,
            class_outputs=("review.md", "review.json"),
            endpoint="claude-max",
            auth_path="subscription_login",
            endpoint_sha256="c" * 64,
            policy_hash="b" * 64,
            prompt_sha256="d" * 64,
            harness_version="1.2.3",
            runner_token=RUNNER_TOKEN,
            bridge_token=BRIDGE_TOKEN,
            wall_clock_s=900,
            lease_ttl_s=1500,
            heartbeat_s=600,
        )

    @property
    def evidence_dir(self) -> Path:
        return self.ctx.run_spec.evidence_dir

    def change(self, **changes) -> None:
        self.ctx = dataclasses.replace(self.ctx, **changes)

    def next(self) -> None:
        """A second attempt of the same task, with its own evidence folder."""
        run_spec = dataclasses.replace(self.ctx.run_spec, evidence_dir=self.home / "evidence/uid-2")
        self.change(run_spec=run_spec, n=2)

    def wait(self, seconds) -> None:
        assert seconds > 0
        assert self.clock.now() < START + 100_000, "the attempt never ends"
        self.clock.advance(seconds)
        self.on_wait(self.clock.now() - START)

    def write_group(self, pgid=GROUP, started_at=GROUP_STARTED_AT) -> None:
        """What ``evalwright launch`` does just before it starts the harness."""
        self.groups[pgid] = started_at
        (self.task_dir / "run/harness.pgid").write_text(f"{pgid} {started_at}")

    def leave_files(self) -> None:
        """What an earlier attempt leaves behind."""
        for name in LEFTOVERS:
            (self.task_dir / "run" / name).write_text(f"{OLD_GROUP} 5")
        (self.task_dir / "artifacts/review.md").write_text("from attempt 1")

    def run_only(self, graders=None) -> None:
        """Run the attempt, whatever it sends."""
        run_attempt(self.ctx, self.harness, self.client, self.clock, self.wait, graders)

    def run(self, graders=None) -> dict:
        """Run the attempt and return the params of its one ``worker.finish``, the last call."""
        done = len(self.client.params("worker.finish"))
        self.run_only(graders)
        finishes = self.client.params("worker.finish")
        assert len(finishes) == done + 1
        assert self.client.calls[-1][0] == "worker.finish"
        return finishes[-1]


@pytest.fixture
def attempt(tmp_path: Path, monkeypatch) -> Attempt:
    """An attempt whose process groups are fake: no real group is looked at."""
    attempt = Attempt(tmp_path / "home")

    def killpg(pgid, sig):
        assert sig == 0, "the runner may only look"
        if pgid not in attempt.groups:
            raise ProcessLookupError

    def start_time(pid):
        if attempt.groups.get(pid) is None:  # no such process
            raise FileNotFoundError
        return attempt.groups[pid]

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(runner, "process_start_time", start_time)
    return attempt


def listed(finish: dict) -> list[str]:
    return [entry["path"] for entry in finish["evidence"]]


def scores(**values: int) -> list[dict]:
    return [{"name": name, "value": value} for name, value in values.items()]


def read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def tree(folder: Path) -> dict[str, bytes | None]:
    """Every entry below a folder, with a file's bytes."""
    return {
        str(path.relative_to(folder)): path.read_bytes() if path.is_file() else None
        for path in folder.rglob("*")
    }


def test_a_normal_run_starts_once_and_sends_one_finish(attempt):
    finish = attempt.run()
    assert attempt.harness.started == [attempt.ctx.run_spec]
    assert uuid.UUID(finish["idempotency_key"])
    assert finish.keys() == {
        "attempt_id",
        "idempotency_key",
        "auth",
        "outcome",
        "error_code",
        "usage",
        "evidence",
        "trajectory",
        "scores",
        "gate",
    }
    assert finish["attempt_id"] == 41
    assert finish["auth"] == {"token": RUNNER_TOKEN}
    assert finish["outcome"] == "ok"
    assert finish["error_code"] is None
    assert finish["usage"] == {
        "cost_usd": 0.41,
        "input_tokens": 120,
        "output_tokens": 40,
        "duration_ms": 61500,
        "num_turns": 6,
        "model": "model-x",
        "harness_version": "1.2.3",
    }
    assert finish["trajectory"] == SUMMARY
    assert finish["scores"] == scores(comments=0, anchors_dropped=0)
    json.dumps(finish)  # it can be sent


def test_each_attempt_has_its_own_idempotency_key(attempt):
    first = attempt.run()
    attempt.next()
    assert attempt.run()["idempotency_key"] != first["idempotency_key"]


def test_the_harness_version_is_the_one_the_harness_reports_itself(attempt, monkeypatch):
    attempt.change(harness_version="9.9.9")
    monkeypatch.setattr(attempt.harness, "version", lambda: "9.9.9")
    assert attempt.run()["usage"]["harness_version"] == "9.9.9"
    assert read_json(attempt.evidence_dir / "run.json")["harness_version"] == "9.9.9"


@pytest.mark.parametrize("fixture", [False, True])
def test_a_harness_of_another_version_is_not_started(attempt, monkeypatch, fixture):
    attempt.change(fixture=fixture)
    attempt.leave_files()
    before = tree(attempt.task_dir)
    monkeypatch.setattr(attempt.harness, "version", lambda: "1.2.4")
    finish = attempt.run()
    assert attempt.harness.runs == []
    assert tree(attempt.task_dir) == before
    assert (finish["outcome"], finish["error_code"]) == ("error", "SELFTEST_REQUIRED")
    assert "gate" not in finish
    assert finish["usage"]["harness_version"] == "1.2.4"  # what a new self-test must cover
    assert listed(finish) == ["run.json", "scores.json", "trajectory.jsonl"]


def test_a_cancelled_task_stays_cancelled_whatever_the_harness_version(attempt, monkeypatch):
    monkeypatch.setattr(attempt.harness, "version", lambda: "1.2.4")
    attempt.client.replies["worker.heartbeat"] = [CANCELLED]
    finish = attempt.run()
    assert attempt.harness.runs == []
    assert (finish["outcome"], finish["error_code"]) == ("cancelled", None)


@pytest.mark.parametrize("version", ["1.2.3", "1.2.4"], ids=["same-version", "other-version"])
@pytest.mark.parametrize("fixture", [False, True])
def test_a_harness_with_another_policy_is_not_started(attempt, monkeypatch, fixture, version):
    attempt.change(fixture=fixture, policy_hash="a" * 64)
    attempt.leave_files()
    before = tree(attempt.task_dir)
    monkeypatch.setattr(attempt.harness, "version", lambda: version)
    finish = attempt.run()  # which checks that it's the only finish
    assert attempt.harness.runs == []
    assert tree(attempt.task_dir) == before
    assert_failed(attempt, finish, "error", "SELFTEST_REQUIRED")
    assert finish["usage"]["harness_version"] == version
    assert listed(finish) == ["run.json", "scores.json", "trajectory.jsonl"]
    # The policy that was asked for, not the one that the harness has.
    assert read_json(attempt.evidence_dir / "run.json")["policy_hash"] == "a" * 64


def test_a_cancelled_task_stays_cancelled_whatever_the_policy(attempt):
    attempt.change(policy_hash="a" * 64)
    attempt.client.replies["worker.heartbeat"] = [CANCELLED]
    finish = attempt.run()
    assert attempt.harness.runs == []
    assert (finish["outcome"], finish["error_code"]) == ("cancelled", None)


@pytest.mark.parametrize("sandbox", [False, True])
def test_the_policy_is_that_of_the_runs_tools_and_sandbox(attempt, sandbox):
    if sandbox:
        needs_sandbox(attempt, SANDBOX_IS_ON)
    assert attempt.run()["outcome"] == "ok"
    assert attempt.harness.hashed == [(("Read", "Write"), sandbox)]
    assert attempt.harness.runs == [attempt.ctx.run_spec]
    assert read_json(attempt.evidence_dir / "run.json")["policy_hash"] == "b" * 64


def test_claude_code_with_another_flag_than_the_daemon_knows_is_not_started(attempt, monkeypatch):
    harness = ClaudeCode(attempt.home, {"PATH": "/example/bin"}, attempt.clock)
    monkeypatch.setattr(harness, "version", lambda: "1.2.3")
    run = attempt.ctx.run_spec
    attempt.change(policy_hash=harness.policy_hash(run.allowed_tools, run.sandbox))
    attempt.harness = harness
    started = []

    def popen(argv, **kwargs):
        started.append(argv)
        raise OSError("no process in this test")

    monkeypatch.setattr(subprocess, "Popen", popen)
    flags = claude_code._flags
    with monkeypatch.context() as patch:
        patch.setattr(claude_code, "_flags", lambda *args: [*flags(*args), "--example"])
        assert_failed(attempt, attempt.run(), "error", "SELFTEST_REQUIRED")
    assert started == []

    attempt.next()  # with the flags that the daemon knows, it would start one
    with pytest.raises(OSError, match="no process in this test"):
        attempt.run_only()
    assert len(started) == 1


def test_the_mcp_config_starts_the_bridge_and_is_there_before_the_harness(attempt):
    seen = []
    attempt.harness.on_start = lambda task: seen.append(read_json(task / "run/mcp.json"))
    attempt.run()
    [config] = seen
    assert config.keys() == {"mcpServers"}
    assert config["mcpServers"].keys() == {"evalwright"}
    bridge = config["mcpServers"]["evalwright"]
    assert bridge["command"] == "evalwright"
    args = build_parser().parse_args(bridge["args"])
    assert (args.home, args.command, args.server) == (attempt.home, "mcp", "worker")
    server = server_from_env(Config(home=attempt.home, data={}), bridge["env"])
    assert (server._attempt_id, server._token) == (41, BRIDGE_TOKEN)


def test_what_an_earlier_attempt_left_in_run_is_gone_before_the_start(attempt):
    run = attempt.task_dir / "run"
    (run / "harness.pgid").write_text(f"{OLD_GROUP} 5")
    (run / "harness.jsonl").write_text("old\n")
    (run / "hooks.jsonl").write_text("old\n")
    left = []
    attempt.harness.on_start = lambda task: left.extend(
        name for name in LEFTOVERS if (run / name).exists()
    )

    def on_wait(elapsed):
        if elapsed == 3:
            attempt.write_group()
        if elapsed == DURATION_S:
            attempt.groups.clear()

    attempt.on_wait = on_wait
    attempt.run()
    assert left == []
    beats = attempt.client.params("worker.heartbeat")
    assert [beat.get("harness_pgid") for beat in beats] == [None, GROUP]


def assert_not_started(attempt: Attempt, finish: dict) -> None:
    assert attempt.harness.started == []
    assert finish["outcome"] == "error"
    assert finish["error_code"] == "TRAJECTORY_INCOMPLETE"
    assert finish["trajectory"]["complete"] == 0
    assert finish["trajectory"]["turns"] == 0
    assert finish["trajectory"]["source"] == "claude_stream"
    usage = finish["usage"]
    assert usage.pop("harness_version") == "1.2.3"
    assert set(usage.values()) == {None}
    assert len(usage) == 6
    assert "gate" not in finish
    assert read_json(attempt.evidence_dir / "run.json")["outcome"] == "error"


@pytest.mark.parametrize("name", LEFTOVERS)
def test_a_leftover_that_cannot_be_deleted_ends_the_attempt_as_an_error(attempt, name):
    (attempt.task_dir / "run" / name).mkdir()
    (attempt.task_dir / "artifacts/review.md").write_text("from attempt 1")
    finish = attempt.run()
    assert_not_started(attempt, finish)
    assert "grades" not in finish
    assert listed(finish) == ["run.json", "scores.json", "trajectory.jsonl"]


def test_folders_that_cannot_be_prepared_end_the_attempt_as_an_error(attempt, tmp_path):
    (attempt.task_dir / "work").rename(tmp_path / "moved")
    (attempt.task_dir / "work").symlink_to(tmp_path / "moved")
    assert_not_started(attempt, attempt.run())
    assert not (tmp_path / "moved/tmp").exists()


def test_a_fixture_attempt_that_never_started_is_still_graded(attempt):
    attempt.change(fixture=True)
    (attempt.task_dir / "artifacts").rmdir()
    (attempt.task_dir / "artifacts").symlink_to("nowhere")
    (attempt.task_dir / "run/harness.pgid").mkdir()  # fails before artifacts/ is made new
    finish = attempt.run(graders=lambda evidence_dir, trajectory: GRADES)
    assert_not_started(attempt, finish)
    assert finish["grades"] == GRADES
    assert listed(finish) == ["grades.json", "run.json", "scores.json", "trajectory.jsonl"]


def plain(artifacts: Path, outside: Path) -> None:
    pass


def missing(artifacts: Path, outside: Path) -> None:
    artifacts.rename(outside.with_name("moved"))


def linked(artifacts: Path, outside: Path) -> None:
    artifacts.rename(outside.with_name("moved"))
    artifacts.symlink_to(outside)


def read_only(artifacts: Path, outside: Path) -> None:
    artifacts.chmod(0o500)


@pytest.mark.parametrize("leave", [plain, missing, linked, read_only])
def test_a_second_attempt_has_nothing_of_the_first(attempt, tmp_path, leave):
    attempt.change(class_outputs=("review.md", "review.json", "notes.md"))
    attempt.harness.outputs = REVIEW | {"notes.md": "from attempt 1"}
    first = attempt.run()
    assert "notes.md" in listed(first)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.md").write_text("outside")
    artifacts = attempt.task_dir / "artifacts"
    (artifacts / "drafts").mkdir()
    (artifacts / "drafts/a.md").write_text("draft")
    (artifacts / "link").symlink_to(outside)
    leave(artifacts, outside)

    attempt.next()
    attempt.harness.outputs = {"review.json": REVIEW["review.json"]}
    seen = []

    def on_start(task):
        assert (task / "work/tmp").is_dir(follow_symlinks=False)
        assert artifacts.is_dir(follow_symlinks=False)
        seen.append(list(artifacts.iterdir()))

    attempt.harness.on_start = on_start
    second = attempt.run()
    assert seen == [[]]
    assert "notes.md" not in listed(second)
    assert second["gate"] == {"artifacts": ["review.md", "review.json"]}
    assert [path.name for path in outside.iterdir()] == ["notes.md"]
    assert (outside / "notes.md").read_text() == "outside"
    assert (attempt.task_dir / "work/files/app.py").read_text() == "x = 1\n"
    first_evidence = attempt.home / "evidence/uid-1/notes.md"
    assert first_evidence.read_text() == "from attempt 1"


def test_no_heartbeat_is_sent_without_a_process_group(attempt):
    attempt.run()
    assert attempt.client.params("worker.heartbeat") == [FIRST_HEARTBEAT]


def test_the_first_heartbeat_comes_when_the_group_is_on_disk_and_names_it(attempt):
    def on_wait(elapsed):
        if elapsed == 7:
            attempt.write_group()
        if elapsed == DURATION_S:
            attempt.groups.clear()

    attempt.on_wait = on_wait
    attempt.run()
    assert attempt.client.params("worker.heartbeat") == [
        FIRST_HEARTBEAT,
        {
            "attempt_id": 41,
            "auth": {"token": RUNNER_TOKEN},
            "harness_pgid": GROUP,
            "harness_started_at": GROUP_STARTED_AT,
        },
    ]
    assert attempt.client.times("worker.heartbeat") == [0, 7]


@pytest.mark.parametrize(
    ("heartbeat_s", "times"), [(13, [0, 0, 13, 26, 39, 52]), (25, [0, 0, 25, 50])]
)
def test_heartbeats_are_as_far_apart_as_the_context_says(attempt, heartbeat_s, times):
    attempt.change(heartbeat_s=heartbeat_s)
    attempt.harness.on_start = lambda task: attempt.write_group()
    attempt.on_wait = lambda elapsed: attempt.groups.clear() if elapsed == DURATION_S else None
    attempt.run()
    assert attempt.client.times("worker.heartbeat") == times


@pytest.mark.parametrize("name", ["heartbeat_s", "lease_ttl_s", "wall_clock_s"])
def test_the_context_has_no_default_for_what_the_config_sets(attempt, name):
    values = {f.name: getattr(attempt.ctx, f.name) for f in dataclasses.fields(attempt.ctx)}
    assert AttemptContext(**values) == attempt.ctx
    del values[name]
    with pytest.raises(TypeError, match=name):
        AttemptContext(**values)


def test_nothing_is_read_or_staged_before_the_run_and_its_group_are_over(attempt):
    """The harness exits at 60 s, its leader is gone at 80 s and its last child at 90 s."""
    attempt.harness.on_start = lambda task: attempt.write_group()

    def on_wait(elapsed):
        if elapsed == 80:
            attempt.groups[GROUP] = None  # the group is there, its leader isn't
        if elapsed == 90:
            attempt.groups.clear()
        assert attempt.harness.read == []
        assert not attempt.evidence_dir.exists()
        assert attempt.client.params("worker.finish") == []

    attempt.on_wait = on_wait
    attempt.run()
    assert attempt.harness.read == ["collect", "trajectory"]
    assert attempt.client.times("worker.finish") == [90]


def test_a_run_that_goes_on_after_its_group_is_gone_is_waited_for(attempt):
    attempt.harness.on_start = lambda task: attempt.write_group()
    attempt.on_wait = lambda elapsed: attempt.groups.clear()
    attempt.run()
    assert attempt.client.times("worker.finish") == [DURATION_S]


def test_a_group_id_that_was_reused_is_not_waited_for(attempt):
    attempt.harness.on_start = lambda task: attempt.write_group()

    def on_wait(elapsed):
        if elapsed == DURATION_S:
            attempt.groups[GROUP] = GROUP_STARTED_AT + 1

    attempt.on_wait = on_wait
    attempt.run()
    assert attempt.client.times("worker.finish") == [DURATION_S]


def test_a_group_the_runner_may_not_signal_still_exists(attempt, monkeypatch):
    attempt.harness.on_start = lambda task: attempt.write_group()

    def killpg(pgid, sig):
        raise PermissionError if attempt.clock.now() < START + 75 else ProcessLookupError

    monkeypatch.setattr(os, "killpg", killpg)
    attempt.run()
    assert attempt.client.times("worker.finish") == [75]


def test_a_real_process_group_is_waited_for(tmp_path):
    attempt = Attempt(tmp_path / "home")
    child = subprocess.Popen(["sleep", "600"], start_new_session=True)
    try:
        started_at = process_start_time(child.pid)
        attempt.harness.on_start = lambda task: attempt.write_group(child.pid, started_at)

        def on_wait(elapsed):
            if elapsed == 70:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()

        attempt.on_wait = on_wait
        attempt.run()
    finally:
        child.kill()
        child.wait()
    assert attempt.client.times("worker.finish") == [70]


@pytest.mark.parametrize("fixture", [False, True])
def test_the_evidence_list_names_every_file_as_it_is_on_disk(attempt, fixture):
    attempt.change(fixture=fixture)
    finish = attempt.run(graders=lambda evidence_dir, trajectory: GRADES)
    names = {"run.json", "scores.json", "trajectory.jsonl", "grades.json", *REVIEW}
    names |= {"scope.json"} if fixture else set()
    assert {path.name for path in attempt.evidence_dir.iterdir()} == names
    assert finish["evidence"] == [
        {
            "path": name,
            "sha256": hashlib.sha256((attempt.evidence_dir / name).read_bytes()).hexdigest(),
            "bytes": (attempt.evidence_dir / name).stat().st_size,
        }
        for name in sorted(names)
    ]


def test_the_evidence_of_a_real_task_is_the_runners_files_and_the_gates_artifacts(attempt):
    finish = attempt.run(graders=lambda evidence_dir, trajectory: GRADES)
    assert set(listed(finish)) - set(attempt.ctx.class_outputs) <= RUNNER_FILES
    assert set(listed(finish)) - RUNNER_FILES == set(finish["gate"]["artifacts"]) == set(REVIEW)


def test_a_graded_fixture_task_has_every_file_of_the_runner_in_its_evidence(attempt):
    attempt.change(fixture=True)
    finish = attempt.run(graders=lambda evidence_dir, trajectory: GRADES)
    assert set(listed(finish)) - set(attempt.ctx.class_outputs) == RUNNER_FILES


def test_the_runners_files_say_how_the_attempt_went(attempt):
    attempt.change(n=2)
    attempt.clock.advance(5)
    attempt.run()
    assert read_json(attempt.evidence_dir / "run.json") == {
        "attempt_uid": "01FICTITIOUSATTEMPTUID0001",
        "n": 2,
        "harness_version": "1.2.3",
        "policy_hash": "b" * 64,
        "prompt_sha256": "d" * 64,
        "started_at": START + 5,
        "ended_at": START + 5 + DURATION_S,
        "outcome": "ok",
    }
    assert read_json(attempt.evidence_dir / "scores.json") == scores(comments=0, anchors_dropped=0)
    trajectory = (attempt.evidence_dir / "trajectory.jsonl").read_bytes()
    assert trajectory == b'{"v":1,"seq":1,"t_ms":0,"type":"result","status":"ok"}\n'
    assert (attempt.task_dir / "artifacts/trajectory.jsonl").read_bytes() == trajectory


@pytest.mark.parametrize("ending", ["failed", "cancelled", "not-started"])
def test_a_run_that_is_not_ok_also_says_which_prompt_it_had(attempt, monkeypatch, ending):
    if ending == "failed":
        ends(attempt, exit_code=1)
    elif ending == "cancelled":
        attempt.client.replies["worker.heartbeat"] = [CANCELLED]
    else:
        monkeypatch.setattr(attempt.harness, "version", lambda: "1.2.4")
    assert attempt.run()["outcome"] == ("cancelled" if ending == "cancelled" else "error")
    assert len(attempt.harness.runs) == (1 if ending == "failed" else 0)
    assert read_json(attempt.evidence_dir / "run.json")["prompt_sha256"] == "d" * 64


def test_a_real_task_asks_for_a_gate_on_the_outputs_that_exist(attempt):
    attempt.change(class_outputs=("review.md", "missing.md", "review.json"))
    finish = attempt.run()
    assert finish["gate"] == {"artifacts": ["review.md", "review.json"]}
    assert set(finish["gate"]["artifacts"]) <= set(listed(finish))
    assert "grades" not in finish
    assert "scope.json" not in listed(finish)


def test_a_real_task_with_graders_sends_grades_and_a_gate(attempt):
    finish = attempt.run(graders=lambda evidence_dir, trajectory: GRADES)
    assert finish["grades"] == GRADES
    assert "gate" in finish


def test_a_fixture_task_without_graders_sends_empty_grades_and_no_gate(attempt):
    attempt.change(fixture=True)
    finish = attempt.run()
    assert finish["grades"] == []
    assert "gate" not in finish
    assert "grades.json" not in listed(finish)


def test_a_fixture_task_records_its_scope_before_and_after(attempt):
    attempt.change(fixture=True)
    attempt.harness.on_start = lambda task: (task / "work/new.txt").write_text("new")
    finish = attempt.run()
    assert "scope.json" in listed(finish)
    scope = read_json(attempt.evidence_dir / "scope.json")
    assert scope.keys() == {"schema", "before", "after"}
    assert scope["schema"] == "scope.v1"
    before, after = scope["before"], scope["after"]
    assert before.keys() == {
        "artifacts",
        "spec.md",
        "work",
        "work/diff.patch",
        "work/earlier_review.json",
        "work/files",
        "work/files/app.py",
        "work/meta.json",
        "work/tmp",
    }
    # The runner's own files aren't there yet: only the harness could have made what is new.
    assert after.keys() - before.keys() == {
        "work/new.txt",
        "artifacts/review.md",
        "artifacts/review.json",
    }
    assert after["work/new.txt"] == f"file:{hashlib.sha256(b'new').hexdigest()}"
    assert before.items() <= after.items()


def test_the_graders_get_the_staged_evidence_and_their_grades_are_stored(attempt):
    attempt.change(fixture=True)
    calls = []

    def graders(evidence_dir, trajectory):
        calls.append((evidence_dir, trajectory, {path.name for path in evidence_dir.iterdir()}))
        return GRADES

    finish = attempt.run(graders)
    staged = {"run.json", "scores.json", "trajectory.jsonl", "scope.json", *REVIEW}
    assert calls == [(attempt.evidence_dir, SUMMARY, staged)]
    assert finish["grades"] == GRADES
    data = (attempt.evidence_dir / "grades.json").read_bytes()
    assert json.loads(data) == GRADES
    assert (attempt.task_dir / "artifacts/grades.json").read_bytes() == data
    assert {
        "path": "grades.json",
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    } in finish["evidence"]


def test_the_runner_token_reaches_only_the_daemon(attempt):
    attempt.change(fixture=True)
    attempt.harness.on_start = lambda task: attempt.write_group()
    attempt.on_wait = lambda elapsed: attempt.groups.clear() if elapsed == DURATION_S else None
    attempt.run(graders=lambda evidence_dir, trajectory: GRADES)
    files = [path for path in attempt.home.rglob("*") if path.is_file()]
    assert attempt.task_dir / "run/mcp.json" in files
    assert attempt.evidence_dir / "run.json" in files
    for path in files:
        assert RUNNER_TOKEN.encode() not in path.read_bytes(), path
    assert RUNNER_TOKEN not in repr(attempt.harness.started)
    assert RUNNER_TOKEN not in repr(attempt.ctx)
    assert BRIDGE_TOKEN not in repr(attempt.ctx)


def test_a_killed_run_is_over_too(attempt, monkeypatch):
    monkeypatch.setattr(attempt.harness, "status", lambda handle: RunStatus("killed"))
    attempt.run()
    assert attempt.client.times("worker.finish") == [0]


def test_the_daemon_is_asked_before_anything_is_touched(attempt):
    attempt.leave_files()
    attempt.harness = UseLog(attempt.harness)
    before = tree(attempt.home)
    seen = []
    attempt.client.on_call = lambda method: seen.append(
        (method, list(attempt.harness.used), tree(attempt.home) == before)
    )
    attempt.run()
    assert seen[0] == ("worker.heartbeat", [], True)
    assert attempt.client.params("worker.heartbeat")[0] == FIRST_HEARTBEAT


@pytest.mark.parametrize(
    ("replies", "times"), [([DOWN, DOWN], [0, 5, 10]), ([BAD_TOKEN], [0, 5]), ([OK], [0])]
)
def test_the_run_starts_once_a_first_heartbeat_is_accepted(attempt, replies, times):
    attempt.client.replies["worker.heartbeat"] = list(replies)
    assert attempt.run()["outcome"] == "ok"
    assert attempt.client.times("worker.heartbeat") == times
    assert attempt.client.times("worker.finish") == [times[-1] + DURATION_S]


def assert_refused(attempt: Attempt, error: type[Exception]) -> Exception:
    """Run an attempt that must raise before it has touched anything."""
    attempt.leave_files()
    attempt.harness = UseLog(attempt.harness)
    before = tree(attempt.home)
    with pytest.raises(error) as raised:
        attempt.run_only()
    assert attempt.harness.used == []
    assert tree(attempt.home) == before  # and so there is no evidence folder
    assert attempt.client.params("worker.finish") == []
    return raised.value


@pytest.mark.parametrize(
    ("replies", "times"),
    [
        ([BAD_TOKEN, BAD_TOKEN], [0, 5]),
        ([BAD_TOKEN, DOWN, BAD_TOKEN], [0, 5, 10]),
        ([DOWN, BAD_TOKEN, BAD_TOKEN], [0, 5, 10]),
        ([BAD_TOKEN, LEASE_LOST], [0, 5]),
        ([LEASE_LOST], [0]),
        ([INVALID_STATE], [0]),
    ],
)
def test_a_refused_first_heartbeat_is_raised_and_nothing_has_changed(attempt, replies, times):
    attempt.client.replies["worker.heartbeat"] = list(replies)
    assert assert_refused(attempt, EvalwrightError) is replies[-1]
    assert attempt.client.times("worker.heartbeat") == times


@pytest.mark.parametrize(("lease_ttl_s", "last"), [(1500, 1500), (12, 10)])
def test_the_runner_gives_up_when_no_first_heartbeat_gets_a_reply(attempt, lease_ttl_s, last):
    attempt.change(lease_ttl_s=lease_ttl_s)
    attempt.client.outages = [range(FOREVER)]
    error = assert_refused(attempt, ClientError)
    assert str(error) == f"no daemon at {last} s"
    assert attempt.client.times("worker.heartbeat") == list(range(0, last + 1, 5))


@pytest.mark.parametrize("fixture", [False, True])
def test_a_task_cancelled_before_the_start_is_only_reported(attempt, fixture):
    attempt.change(fixture=fixture)
    attempt.leave_files()
    before = tree(attempt.task_dir)
    attempt.client.replies["worker.heartbeat"] = [CANCELLED]
    finish = attempt.run()
    assert attempt.harness.started == []
    assert tree(attempt.task_dir) == before
    assert finish["outcome"] == "cancelled"
    assert finish["error_code"] is None
    assert finish["trajectory"]["complete"] == 0
    assert finish["usage"]["harness_version"] == "1.2.3"
    assert "gate" not in finish
    assert finish.get("grades") == ([] if fixture else None)
    assert listed(finish) == ["run.json", "scores.json", "trajectory.jsonl"]
    assert read_json(attempt.evidence_dir / "run.json")["outcome"] == "cancelled"


def assert_lease_lost(attempt: Attempt, at: int) -> None:
    """Run an attempt that must stop its harness at ``at`` seconds and report nothing."""
    attempt.run_only()
    assert attempt.clock.now() - START == at
    assert len(attempt.harness.cancels) == 1
    assert attempt.harness.read == []
    assert not attempt.evidence_dir.exists()
    assert attempt.client.params("worker.finish") == []


@pytest.mark.parametrize("error", [LEASE_LOST, BAD_TOKEN])
@pytest.mark.parametrize(("accepted", "at"), [(1, 0), (2, 13), (4, 39)])
def test_a_heartbeat_that_says_the_lease_is_lost_stops_the_harness(attempt, error, accepted, at):
    attempt.change(heartbeat_s=13)
    attempt.harness.on_start = lambda task: attempt.write_group()
    attempt.client.replies["worker.heartbeat"] = [OK] * accepted + [error]
    assert_lease_lost(attempt, at)
    assert len(attempt.client.params("worker.heartbeat")) == accepted + 1


@pytest.mark.parametrize("has_group", [True, False])
@pytest.mark.parametrize("lease_ttl_s", [30, DURATION_S - 1])
def test_an_outage_longer_than_the_lease_stops_the_harness(attempt, lease_ttl_s, has_group):
    """With 59 s, the harness exits by itself in the same second."""
    attempt.change(heartbeat_s=13, lease_ttl_s=lease_ttl_s)
    if has_group:
        attempt.harness.on_start = lambda task: attempt.write_group()
        attempt.on_wait = lambda elapsed: attempt.groups.clear() if elapsed == DURATION_S else None
    attempt.client.outages = [range(1, FOREVER)]
    assert_lease_lost(attempt, lease_ttl_s + 1)


def test_no_heartbeat_is_sent_once_the_lease_has_run_out(attempt):
    """One wait takes far too long, so a heartbeat is due as well."""
    attempt.harness.on_start = lambda task: attempt.write_group()
    attempt.on_wait = lambda elapsed: attempt.clock.advance(2000)
    assert_lease_lost(attempt, 2001)
    assert attempt.client.times("worker.heartbeat") == [0, 0]


def test_the_lease_counts_from_when_the_heartbeat_was_sent(attempt):
    """The daemon may have extended it then, long before the reply was here."""
    attempt.change(lease_ttl_s=30)
    attempt.client.on_call = lambda method: attempt.clock.advance(10)
    assert_lease_lost(attempt, 31)


@pytest.mark.parametrize(
    ("outages", "accepted"),
    [
        ([range(5, 30)], [0, 0, 30, 40, 50, 60]),
        ([range(5, 30), range(31, 60)], [0, 0, 30, 60]),  # 54 s together
    ],
)
def test_outages_shorter_than_the_lease_do_not_stop_the_harness(attempt, outages, accepted):
    attempt.change(heartbeat_s=10, lease_ttl_s=35)
    attempt.harness.on_start = lambda task: attempt.write_group()
    attempt.on_wait = lambda elapsed: attempt.groups.clear() if elapsed == DURATION_S else None
    attempt.client.outages = outages
    assert attempt.run()["outcome"] == "ok"
    assert attempt.harness.cancels == []
    times = attempt.client.times("worker.heartbeat")
    assert times == [0, 0, 10, 20, 30, 40, 50, 60]
    assert [at for at in times if not any(at in outage for outage in outages)] == accepted


def test_any_other_error_to_a_later_heartbeat_is_raised(attempt):
    attempt.harness.on_start = lambda task: attempt.write_group()
    attempt.client.replies["worker.heartbeat"] = [OK, INVALID_STATE]
    with pytest.raises(EvalwrightError) as raised:
        attempt.run_only()
    assert raised.value is INVALID_STATE
    assert attempt.client.params("worker.finish") == []
    assert len(attempt.harness.cancels) == 1
    assert not attempt.evidence_dir.exists()


def assert_raised(attempt: Attempt, error: BaseException) -> None:
    """Run an attempt that must raise exactly ``error`` and report nothing."""
    with pytest.raises(type(error)) as raised:
        attempt.run_only()
    assert raised.value is error
    assert not attempt.evidence_dir.exists()
    assert attempt.client.params("worker.finish") == []


def raise_once(call: Callable, error: BaseException) -> Callable:
    """``call``, except that the first time ``error`` is raised instead."""
    errors = [error]

    def wrapped(*args):
        if errors:
            raise errors.pop()
        return call(*args)

    return wrapped


def in_wait(attempt: Attempt, error: BaseException) -> None:
    attempt.on_wait = raise_once(attempt.on_wait, error)


def in_status(attempt: Attempt, error: BaseException) -> None:
    attempt.harness.status = raise_once(attempt.harness.status, error)


def in_a_later_heartbeat(attempt: Attempt, error: BaseException) -> None:
    attempt.harness.on_start = lambda task: attempt.write_group()
    attempt.client.replies["worker.heartbeat"] = [OK, error]


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("where", [in_wait, in_status, in_a_later_heartbeat])
def test_an_interrupt_while_the_harness_runs_stops_it_and_is_raised(attempt, where, error):
    interrupt = error()
    where(attempt, interrupt)
    assert_raised(attempt, interrupt)
    assert len(attempt.harness.started) == 1
    assert len(attempt.harness.cancels) == 1


def test_an_interrupt_while_a_lost_lease_stops_the_harness_stops_it_again(attempt):
    in_a_later_heartbeat(attempt, LEASE_LOST)
    interrupt = KeyboardInterrupt()
    cancel = raise_once(attempt.harness.cancel, interrupt)
    calls = []

    def logged(handle):
        calls.append(handle)
        cancel(handle)

    attempt.harness.cancel = logged
    assert_raised(attempt, interrupt)
    assert len(calls) == 2
    assert [handle for handle, _ in attempt.harness.cancels] == calls[1:]


def in_the_first_heartbeat(attempt: Attempt, monkeypatch, error: BaseException) -> None:
    attempt.client.replies["worker.heartbeat"] = [error]


def in_version(attempt: Attempt, monkeypatch, error: BaseException) -> None:
    attempt.harness.version = raise_once(attempt.harness.version, error)


def in_policy_hash(attempt: Attempt, monkeypatch, error: BaseException) -> None:
    attempt.harness.policy_hash = raise_once(attempt.harness.policy_hash, error)


def in_the_preparation(attempt: Attempt, monkeypatch, error: BaseException) -> None:
    prepare = raise_once(runner.prepare_harness_folders, error)
    monkeypatch.setattr(runner, "prepare_harness_folders", prepare)


def in_start(attempt: Attempt, monkeypatch, error: BaseException) -> None:
    attempt.harness.start = raise_once(attempt.harness.start, error)


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit, ValueError])
@pytest.mark.parametrize(
    "where", [in_the_first_heartbeat, in_version, in_policy_hash, in_the_preparation, in_start]
)
def test_an_error_before_the_harness_has_started_stops_nothing(attempt, monkeypatch, where, error):
    early = error()
    where(attempt, monkeypatch, early)
    assert_raised(attempt, early)
    assert attempt.harness.started == []
    assert attempt.harness.cancels == []


def normal(attempt: Attempt) -> None:
    pass


def not_ready(attempt: Attempt) -> None:
    (attempt.task_dir / "run/harness.pgid").mkdir()


def cancelled(attempt: Attempt) -> None:
    attempt.client.replies["worker.heartbeat"] = [CANCELLED]


def cancelled_later(attempt: Attempt) -> None:
    attempt.change(heartbeat_s=3)  # so that one would be due between the finishes
    stops_with_its_group(attempt)
    attempt.client.replies["worker.heartbeat"] = [OK, OK, CANCELLED]


def sandbox_off(attempt: Attempt) -> None:
    attempt.change(heartbeat_s=3)
    stops_with_its_group(attempt)
    needs_sandbox(attempt, SANDBOX_IS_OFF)


@pytest.mark.parametrize(
    ("make", "outcome", "first"),
    [
        (normal, "ok", DURATION_S),
        (not_ready, "error", 0),
        (cancelled, "cancelled", 0),
        (cancelled_later, "cancelled", 3),
        (sandbox_off, "error", 0),
    ],
)
def test_only_the_call_is_repeated_when_a_finish_gets_no_reply(
    attempt, monkeypatch, make, outcome, first
):
    make(attempt)
    attempt.client.replies["worker.finish"] = [DOWN, DOWN]
    steps = []

    def log(name, step):
        def logged(*args):
            steps.append(name)
            return step(*args)

        return logged

    for name in ["stage_evidence", "seal_evidence"]:
        monkeypatch.setattr(runner, name, log(name, getattr(runner, name)))
    attempt.run_only(graders=log("graders", lambda evidence_dir, trajectory: GRADES))
    assert steps == ["stage_evidence", "graders", "seal_evidence"]
    assert [method for method, _, _ in attempt.client.calls[-3:]] == ["worker.finish"] * 3
    assert attempt.client.times("worker.finish") == [first, first + 5, first + 10]
    one, two, three = attempt.client.params("worker.finish")
    assert one == two == three
    assert one["outcome"] == outcome


def test_the_runner_gives_up_when_no_finish_gets_a_reply(attempt):
    attempt.change(lease_ttl_s=72)
    attempt.client.outages = [range(1, FOREVER)]
    sent = []
    attempt.client.on_call = lambda method: sent.append(tree(attempt.home / "evidence"))
    with pytest.raises(ClientError, match="no daemon at 70 s"):
        attempt.run_only()
    assert attempt.client.times("worker.heartbeat") == [0]
    assert attempt.client.times("worker.finish") == [60, 65, 70]
    assert "uid-1/run.json" in sent[1]
    assert tree(attempt.home / "evidence") == sent[1]


def test_the_first_finish_is_sent_even_when_the_lease_has_run_out(attempt):
    attempt.client.outages = [range(1, FOREVER)]
    with pytest.raises(ClientError):
        attempt.run_only(graders=lambda evidence_dir, trajectory: attempt.clock.advance(2000) or [])
    assert attempt.client.times("worker.finish") == [DURATION_S + 2000]
    assert attempt.clock.now() - START == DURATION_S + 2000  # and there was no wait after it


@pytest.mark.parametrize("error", [LEASE_LOST, BAD_TOKEN])
@pytest.mark.parametrize("unanswered", [0, 1])
def test_a_finish_after_the_lease_was_lost_is_dropped(attempt, error, unanswered):
    attempt.client.replies["worker.finish"] = [DOWN] * unanswered + [error]
    attempt.run_only()
    assert len(attempt.client.params("worker.finish")) == unanswered + 1
    assert (attempt.evidence_dir / "run.json").exists()


def test_any_other_error_to_a_finish_is_raised_at_once(attempt):
    attempt.client.replies["worker.finish"] = [INVALID_STATE]
    with pytest.raises(EvalwrightError) as raised:
        attempt.run_only()
    assert raised.value is INVALID_STATE
    assert len(attempt.client.params("worker.finish")) == 1


def ends(attempt: Attempt, exit_code: int = 0, **summary) -> None:
    """Have the harness end with an exit code and these values in its trajectory's summary."""
    trajectory = Trajectory(EVENTS, summary={**SUMMARY, **summary})
    attempt.harness.play(exit_code=exit_code, trajectory=trajectory)


def never_ends(attempt: Attempt, cap_s: int) -> None:
    """Have the harness run until it's cancelled, so it writes no ``result``."""
    attempt.change(wall_clock_s=cap_s)
    ends(attempt, complete=0)
    attempt.harness.play(duration_s=FOREVER)


def assert_failed(attempt: Attempt, finish: dict, outcome: str, error_code: str | None) -> None:
    """Check a finish that isn't ``ok``. ``Attempt.run`` has checked that it's the only one."""
    assert (finish["outcome"], finish["error_code"]) == (outcome, error_code)
    assert "gate" not in finish
    assert "run.json" in listed(finish)
    assert read_json(attempt.evidence_dir / "run.json")["outcome"] == outcome
    files = {entry["path"]: (entry["sha256"], entry["bytes"]) for entry in finish["evidence"]}
    assert files == {
        name: (hashlib.sha256(data).hexdigest(), len(data))
        for name, data in tree(attempt.evidence_dir).items()
    }
    parse_finish(finish)  # the daemon takes it


def test_a_harness_still_running_at_the_wall_clock_cap_is_stopped(attempt):
    never_ends(attempt, 900)
    finish = attempt.run()
    assert [grace_s for _, grace_s in attempt.harness.cancels] == [10]
    assert attempt.client.times("worker.finish") == [900]
    assert_failed(attempt, finish, "timeout", None)
    assert finish["trajectory"] == {**SUMMARY, "complete": 0, "caps_hit": "wall_clock"}


@pytest.mark.parametrize("cap_s", [2700, 600, 7])
def test_the_wall_clock_cap_is_the_one_in_the_context(attempt, cap_s):
    never_ends(attempt, cap_s)
    attempt.harness.on_start = lambda task: attempt.write_group()  # so the lease is extended
    stopped = []

    def on_cancel():
        stopped.append(attempt.clock.now() - START)
        attempt.groups.clear()

    attempt.harness.on_cancel = on_cancel
    assert attempt.run()["outcome"] == "timeout"
    assert stopped == [cap_s]


@pytest.mark.parametrize("cap_s", [DURATION_S, DURATION_S + 1])
def test_a_harness_that_exits_before_the_cap_is_not_cancelled(attempt, cap_s):
    attempt.change(wall_clock_s=cap_s)
    finish = attempt.run()
    assert attempt.harness.cancels == []
    assert finish["outcome"] == "ok"
    assert finish["trajectory"]["caps_hit"] is None


DAY_S = 86_400


def jump_after_10_s(attempt: Attempt, monkeypatch, jump_s: int) -> None:
    """Have ``now()`` jump once while the harness runs. ``monotonic_ms()`` goes on as before."""
    now = attempt.clock.now

    def on_wait(elapsed):
        if attempt.clock.monotonic_ms() == 10_000:
            monkeypatch.setattr(attempt.clock, "now", lambda: now() + jump_s)

    attempt.on_wait = on_wait


@pytest.mark.parametrize("jump_s", [DAY_S, -DAY_S])
def test_a_run_that_ends_before_the_cap_is_not_cancelled_when_the_time_jumps(
    attempt, monkeypatch, jump_s
):
    jump_after_10_s(attempt, monkeypatch, jump_s)
    finish = attempt.run()
    assert abs(attempt.clock.now() - START) > DAY_S / 2  # it did jump
    assert attempt.clock.monotonic_ms() == 1000 * DURATION_S
    assert attempt.harness.cancels == []
    assert finish["outcome"] == "ok"


@pytest.mark.parametrize("jump_s", [DAY_S, -DAY_S])
def test_a_run_that_never_ends_is_stopped_at_the_cap_when_the_time_jumps(
    attempt, monkeypatch, jump_s
):
    never_ends(attempt, 100)
    jump_after_10_s(attempt, monkeypatch, jump_s)
    stopped_ms = []
    attempt.harness.on_cancel = lambda: stopped_ms.append(attempt.clock.monotonic_ms())
    finish = attempt.run()
    assert abs(attempt.clock.now() - START) > DAY_S / 2  # it did jump
    assert stopped_ms == [100_000]
    assert_failed(attempt, finish, "timeout", None)


def test_the_time_that_the_start_takes_counts_towards_the_cap(attempt):
    never_ends(attempt, 100)
    attempt.harness.on_start = lambda task: attempt.clock.advance(30)
    attempt.run()
    assert attempt.client.times("worker.finish") == [100]


def test_the_wait_for_the_first_heartbeat_does_not_count_towards_the_cap(attempt):
    never_ends(attempt, 8)
    attempt.client.replies["worker.heartbeat"] = [DOWN, DOWN]
    assert_failed(attempt, attempt.run(), "timeout", None)
    assert attempt.client.times("worker.heartbeat") == [0, 5, 10]
    assert attempt.client.times("worker.finish") == [18]


def test_a_timed_out_run_is_staged_only_once_it_and_its_group_are_over(attempt, monkeypatch):
    """The cap is at 100 s. The harness exits at 107 s and its last child at 112 s."""
    never_ends(attempt, 100)
    attempt.harness.on_start = lambda task: attempt.write_group()
    status = attempt.harness.status

    def slow_status(handle):
        return RunStatus("running") if attempt.clock.now() < START + 107 else status(handle)

    monkeypatch.setattr(attempt.harness, "status", slow_status)

    def on_wait(elapsed):
        if elapsed == 107:
            attempt.groups[GROUP] = None
        if elapsed == 112:
            attempt.groups.clear()
        assert len(attempt.harness.cancels) == (elapsed > 100)
        assert attempt.harness.read == []
        assert not attempt.evidence_dir.exists()
        assert attempt.client.params("worker.finish") == []

    attempt.on_wait = on_wait
    assert_failed(attempt, attempt.run(), "timeout", None)
    assert attempt.client.times("worker.finish") == [112]
    assert len(attempt.harness.cancels) == 1


def test_a_child_that_outlives_the_harness_is_stopped_at_the_cap(attempt):
    attempt.change(wall_clock_s=90)
    attempt.harness.on_start = lambda task: attempt.write_group()
    attempt.harness.on_cancel = attempt.groups.clear
    finish = attempt.run()
    assert attempt.client.times("worker.finish") == [90]
    assert_failed(attempt, finish, "timeout", None)
    assert finish["trajectory"]["complete"] == 1


def test_a_lease_lost_after_the_cap_is_still_not_reported(attempt):
    never_ends(attempt, 20)
    attempt.change(heartbeat_s=13)
    attempt.harness.on_start = lambda task: attempt.write_group()  # it outlives the cancel
    attempt.client.replies["worker.heartbeat"] = [OK, OK, OK, LEASE_LOST]
    attempt.run_only()
    assert attempt.client.times("worker.heartbeat") == [0, 0, 13, 26]
    assert attempt.client.params("worker.finish") == []
    assert not attempt.evidence_dir.exists()


INCOMPLETE = "TRAJECTORY_INCOMPLETE"


@pytest.mark.parametrize(
    ("exit_code", "summary", "error_code"),
    [
        (1, {"caps_hit": "turns"}, None),
        (0, {"caps_hit": "turns"}, None),
        (1, {}, None),
        (-15, {}, None),
        (0, {"complete": 0}, INCOMPLETE),
        (1, {"complete": 0}, INCOMPLETE),
        (1, {"complete": 0, "caps_hit": "turns"}, INCOMPLETE),
        (0, {"complete": None}, INCOMPLETE),
        (0, {"complete": 2}, INCOMPLETE),
        (0, {"complete": True}, INCOMPLETE),
    ],
)
def test_how_the_harness_ended_decides_the_error(attempt, exit_code, summary, error_code):
    ends(attempt, exit_code, **summary)
    finish = attempt.run()
    assert_failed(attempt, finish, "error", error_code)
    assert finish["trajectory"] == {**SUMMARY, **summary}
    assert attempt.harness.cancels == []


def test_a_harness_that_something_else_killed_is_an_error(attempt, monkeypatch):
    monkeypatch.setattr(attempt.harness, "status", lambda handle: RunStatus("killed"))
    assert_failed(attempt, attempt.run(), "error", None)


@pytest.mark.parametrize("exit_code", [0, 1])
def test_an_empty_summary_counts_as_incomplete(attempt, exit_code):
    attempt.harness.play(exit_code=exit_code, trajectory=Trajectory(EVENTS))
    finish = attempt.run()
    assert_failed(attempt, finish, "error", INCOMPLETE)
    assert finish["trajectory"]["complete"] == 0
    assert finish["trajectory"]["schema"] == 1
    assert finish["trajectory"]["source"] == "claude_stream"


def test_an_empty_summary_does_not_change_a_timeout(attempt):
    never_ends(attempt, 30)
    attempt.harness.play(trajectory=Trajectory(()))
    finish = attempt.run()
    assert_failed(attempt, finish, "timeout", None)
    assert (finish["trajectory"]["complete"], finish["trajectory"]["caps_hit"]) == (0, "wall_clock")


REFUSED = "provider_error_400"


def refused(attempt: Attempt, exit_code: int = 1, code: str | None = REFUSED, **summary) -> None:
    """Have the harness end like ``ends``, with this ``provider_error`` in its trajectory."""
    summary = {**SUMMARY, **summary}
    trajectory = StreamTrajectory(
        EVENTS, summary["complete"], summary["caps_hit"], {}, code, summary=summary
    )
    attempt.harness.play(exit_code=exit_code, trajectory=trajectory)


@pytest.mark.parametrize("code", [REFUSED, "provider_error", None])
def test_an_error_without_a_code_gets_that_of_the_provider(attempt, code):
    refused(attempt, code=code)
    finish = attempt.run()
    assert_failed(attempt, finish, "error", code)
    assert finish["trajectory"] == SUMMARY


def test_a_killed_harness_gets_no_provider_error(attempt, monkeypatch):
    refused(attempt)
    monkeypatch.setattr(attempt.harness, "status", lambda handle: RunStatus("killed"))
    assert_failed(attempt, attempt.run(), "error", None)


def test_an_incomplete_run_keeps_its_code_after_a_provider_error(attempt):
    refused(attempt, complete=0)
    assert_failed(attempt, attempt.run(), "error", INCOMPLETE)


def test_a_failed_output_check_keeps_its_code_after_a_provider_error(attempt):
    refused(attempt, exit_code=0)
    attempt.harness.outputs = {}
    assert_failed(attempt, attempt.run(), "error", "review_schema")


def test_a_timeout_and_a_cancel_get_no_provider_error(attempt):
    never_ends(attempt, 30)
    refused(attempt)
    assert_failed(attempt, attempt.run(), "timeout", None)
    attempt.next()
    cancelled_later(attempt)
    assert_failed(attempt, attempt.run(), "cancelled", None)


def test_a_task_that_the_provider_refuses_says_so_and_nothing_more(short_tmp, capfd, caplog):
    """From the harness's stream, over a real daemon, to ``evalwright show``."""
    caplog.set_level(0)
    attempt = Attempt(short_tmp)
    with serve(short_tmp) as daemon:
        served = Served(daemon)
        attempt.clock = served.clock
        attempt.client = SimpleNamespace(call=partial(call, home=short_tmp, timeout=30))
        lines = tuple(map(json.dumps, REFUSED_BY_THE_PROVIDER))
        attempt.harness.play(clock=served.clock, duration_s=0, exit_code=1, lines=lines)
        attempt.harness.trajectory = lambda handle: to_trajectory(
            handle.task_dir / "run/harness.jsonl", handle.task_dir / "run/hooks.jsonl"
        )
        task_id = served.store.insert_task(
            owner="user",
            class_="mr_review",
            template="mr",
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=TaskLabel.PRIVATE,
        )
        for delay_s in (60, 300, 1500, None):
            served.scheduler.tick()
            spawned = served.spawner.spawns[-1]
            attempt.change(
                attempt_id=spawned.attempt.id,
                n=spawned.attempt.n,
                runner_token=spawned.runner_token,
                run_spec=dataclasses.replace(
                    attempt.ctx.run_spec, evidence_dir=Path(spawned.attempt.evidence_dir)
                ),
            )
            attempt.run_only()
            now = served.clock.now()
            [(state, not_before)] = served.conn.execute("SELECT state, not_before FROM tasks")
            if delay_s is not None:
                assert (state, not_before) == ("queued", now + delay_s)
                served.clock.advance(delay_s)
        assert state == "failed"
        assert len(served.spawner.spawns) == 4
        assert main(["show", str(task_id), "--home", str(short_tmp)]) == 0
        rows = [*served.work().values(), served.audit()]

    out, err = capfd.readouterr()
    shown = out.splitlines()
    assert "  fail_reason: provider_error: 400" in shown
    assert shown.count("  error_code: provider_error_400") == 4
    account = re.search(r"\d{12}", API_ERROR)[0]
    for text in (API_ERROR, account):
        assert text not in repr(rows)
        assert text not in out + err + caplog.text
        found = [name for name, data in tree(short_tmp).items() if text.encode() in (data or b"")]
        assert found == ["tasks/7/run/harness.jsonl"]  # the harness's own


def imported(module: Path) -> set[str]:
    """The names that a module's file imports, each with those of the packages it's from."""
    names = set()
    for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names |= {node.module, *(f"{node.module}.{alias.name}" for alias in node.names)}
    return names


def test_the_runner_imports_nothing_of_one_adapter_but_the_sandbox_gate():
    names = imported(Path(runner.__file__))
    assert "evalwright.adapters.base" in names
    assert not [name for name in names if name.startswith("evalwright.adapters.claude")]
    of_the_gate = {name for name in names if name.startswith("evalwright.adapters.sandbox_gate.")}
    assert {name.rpartition(".")[2] for name in of_the_gate} == {"SandboxGate", "SandboxState"}


def link_an_output(attempt: Attempt, target: Path) -> None:
    """Give the class another output, which isn't checked, and have the harness make it a symlink.

    The harness writes the review after this.
    """
    attempt.change(class_outputs=("notes.md", "review.md", "review.json"))
    attempt.harness.on_start = lambda task: (task / "artifacts/notes.md").symlink_to(target)


@pytest.mark.parametrize("fixture", [False, True])
def test_a_class_output_that_is_a_symlink_fails_the_attempt(attempt, tmp_path, fixture):
    attempt.change(fixture=fixture)
    target = tmp_path / "outside.md"
    target.write_text("outside")
    attempt.harness.outputs = {"review.json": REVIEW["review.json"]}
    link_an_output(attempt, target)
    finish = attempt.run()
    assert_failed(attempt, finish, "error", "artifact_unsafe")
    assert "notes.md" not in listed(finish)
    assert not os.path.lexists(attempt.evidence_dir / "notes.md")
    assert target.read_text() == "outside"
    # The review was checked before that, so its files and its scores stay.
    for name, text in REVIEW.items():
        assert (attempt.evidence_dir / name).read_text() == text
    assert finish["scores"] == scores(comments=0, anchors_dropped=0)


@pytest.mark.parametrize(
    ("exit_code", "summary", "error_code"),
    [
        (1, {}, None),
        (1, {"caps_hit": "turns"}, None),
        (0, {"complete": 0}, INCOMPLETE),
        (0, {}, "review_schema"),  # there is no review
    ],
)
def test_an_unsafe_output_does_not_replace_an_earlier_failure(
    attempt, tmp_path, exit_code, summary, error_code
):
    ends(attempt, exit_code, **summary)
    attempt.harness.outputs = {}
    link_an_output(attempt, tmp_path)
    assert_failed(attempt, attempt.run(), "error", error_code)


def runner_file_is_a_folder(artifacts: Path, outside: Path) -> None:
    (artifacts / "scores.json").mkdir()


def copy_fails(artifacts: Path, outside: Path) -> None:
    """The test makes the copy fail, whatever is in the folder."""


@pytest.mark.parametrize("timed_out", [False, True])
@pytest.mark.parametrize("spoil", [linked, read_only, runner_file_is_a_folder, copy_fails])
def test_a_failed_staging_counts_as_an_unsafe_output(
    attempt, tmp_path, monkeypatch, spoil, timed_out
):
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ["review.md", "run.json", "scores.json"]:
        (outside / name).write_text("outside")
    before = tree(outside)
    if timed_out:
        never_ends(attempt, 30)
    if spoil is copy_fails:

        def copy_some(reader, writer):
            writer.write(reader.read(3))
            raise OSError(errno.ENOSPC, "no space left")

        monkeypatch.setattr(folders.shutil, "copyfileobj", copy_some)

    def on_wait(elapsed):
        if elapsed == 1:  # the harness has written its outputs
            spoil(attempt.task_dir / "artifacts", outside)

    attempt.on_wait = on_wait
    finish = attempt.run()
    if timed_out:
        assert_failed(attempt, finish, "timeout", None)
    else:
        assert_failed(attempt, finish, "error", "artifact_unsafe")
    if spoil is copy_fails:
        assert (attempt.evidence_dir / "review.md").read_text() == REVIEW["review.md"][:3]
    assert tree(outside) == before


@pytest.mark.parametrize("timed_out", [False, True])
def test_a_reading_copy_that_keeps_coming_back_counts_as_an_unsafe_output(
    attempt, monkeypatch, timed_out
):
    """A process that left the harness's group can make the file again after it's unlinked."""
    replace = folders._replace

    def replace_some(folder, name, data):
        if name == "scores.json":
            raise FileExistsError(errno.EEXIST, "File exists", name)
        replace(folder, name, data)

    monkeypatch.setattr(folders, "_replace", replace_some)
    if timed_out:
        never_ends(attempt, 30)
    finish = attempt.run()
    if timed_out:
        assert_failed(attempt, finish, "timeout", None)
    else:
        assert_failed(attempt, finish, "error", "artifact_unsafe")


def test_a_failed_staging_does_not_change_a_cancelled_attempt(attempt, monkeypatch):
    stage = runner.stage_evidence

    def fail_late(*args):
        stage(*args)
        raise OSError(errno.EIO, "an I/O error")

    monkeypatch.setattr(runner, "stage_evidence", fail_late)
    attempt.client.replies["worker.heartbeat"] = [CANCELLED]
    assert_failed(attempt, attempt.run(), "cancelled", None)


def test_run_json_is_written_after_the_staging_and_before_the_grades(attempt, monkeypatch):
    attempt.change(fixture=True)
    steps = []
    stage, add, seal = runner.stage_evidence, runner.add_runner_file, runner.seal_evidence

    def log_stage(task_dir, evidence_dir, files, class_outputs):
        steps.append(("stage", sorted(files)))
        return stage(task_dir, evidence_dir, files, class_outputs)

    def log_add(task_dir, evidence_dir, name, data):
        steps.append(("add", name))
        add(task_dir, evidence_dir, name, data)

    def log_seal(evidence_dir):
        steps.append(("seal", None))
        return seal(evidence_dir)

    def graders(evidence_dir, trajectory):
        steps.append(("grade", None))
        return GRADES

    monkeypatch.setattr(runner, "stage_evidence", log_stage)
    monkeypatch.setattr(runner, "add_runner_file", log_add)
    monkeypatch.setattr(runner, "seal_evidence", log_seal)
    attempt.client.on_call = lambda method: steps.append(("call", method))
    attempt.run(graders)
    checked = ["review.json", "review.md"]
    assert steps == [
        ("call", "worker.heartbeat"),
        ("stage", [*checked, "scope.json", "scores.json", "trajectory.jsonl"]),
        ("add", "run.json"),
        ("grade", None),
        ("add", "grades.json"),
        ("seal", None),
        ("call", "worker.finish"),
    ]


def test_a_folder_in_the_way_of_a_reading_copy_does_not_fail_the_attempt(attempt):
    def on_start(task):
        (task / "artifacts/run.json").mkdir()
        (task / "artifacts/grades.json").mkdir()

    attempt.harness.on_start = on_start
    finish = attempt.run(graders=lambda evidence_dir, trajectory: GRADES)
    assert (finish["outcome"], finish["error_code"]) == ("ok", None)
    assert finish["gate"] == {"artifacts": ["review.md", "review.json"]}
    assert {"run.json", "grades.json"} <= set(listed(finish))
    assert read_json(attempt.evidence_dir / "run.json")["outcome"] == "ok"


@pytest.mark.parametrize("name", ["run.json", "grades.json"])
@pytest.mark.parametrize("written", [None, b"", b"{"])
def test_a_runner_file_that_is_not_whole_in_the_evidence_ends_without_a_finish(
    attempt, monkeypatch, name, written
):
    add = runner.add_runner_file
    full = OSError(errno.ENOSPC, "no space left")

    def add_some(task_dir, evidence_dir, file, data):
        if file != name:
            return add(task_dir, evidence_dir, file, data)
        if written is not None:
            (evidence_dir / file).write_bytes(written)
        raise full

    monkeypatch.setattr(runner, "add_runner_file", add_some)
    with pytest.raises(OSError, match="no space left") as raised:
        attempt.run_only(graders=lambda evidence_dir, trajectory: GRADES)
    assert raised.value is full
    assert attempt.client.params("worker.finish") == []


def test_evidence_that_cannot_be_sealed_ends_without_a_finish(attempt, monkeypatch):
    full = OSError(errno.ENOSPC, "no space left")
    monkeypatch.setattr(runner, "seal_evidence", raise_once(runner.seal_evidence, full))
    with pytest.raises(OSError, match="no space left") as raised:
        attempt.run_only()
    assert raised.value is full
    assert attempt.client.params("worker.finish") == []


@pytest.mark.parametrize("make", [normal, not_ready, cancelled])
def test_an_evidence_folder_that_exists_is_left_alone(attempt, make):
    make(attempt)
    attempt.evidence_dir.mkdir()
    (attempt.evidence_dir / "review.md").write_text("another attempt's")
    before = tree(attempt.evidence_dir)
    with pytest.raises(FileExistsError):
        attempt.run_only()
    assert tree(attempt.evidence_dir) == before
    assert attempt.client.params("worker.finish") == []


def test_a_failed_fixture_attempt_is_still_graded(attempt):
    attempt.change(fixture=True)
    ends(attempt, exit_code=1)
    finish = attempt.run(graders=lambda evidence_dir, trajectory: GRADES)
    assert_failed(attempt, finish, "error", None)
    assert finish["grades"] == GRADES
    assert "grades.json" in listed(finish)


def test_the_graders_of_a_timed_out_fixture_attempt_see_the_cap(attempt):
    attempt.change(fixture=True)
    never_ends(attempt, 30)
    seen = []
    finish = attempt.run(graders=lambda evidence_dir, trajectory: seen.append(trajectory) or GRADES)
    assert_failed(attempt, finish, "timeout", None)
    assert finish["grades"] == GRADES
    assert seen == [finish["trajectory"]]
    assert seen[0]["caps_hit"] == "wall_clock"


def stops_with_its_group(attempt: Attempt) -> None:
    """Have the harness lead a process group from its start until it's cancelled."""
    attempt.harness.on_start = lambda task: attempt.write_group()
    attempt.harness.on_cancel = attempt.groups.clear


@pytest.mark.parametrize("fixture", [False, True])
@pytest.mark.parametrize(("accepted", "at"), [(1, 0), (2, 13), (4, 39)])
def test_a_cancel_reported_while_the_harness_runs_stops_it(attempt, accepted, at, fixture):
    """With one accepted heartbeat, it's the one right after the harness is spawned."""
    attempt.change(heartbeat_s=13, fixture=fixture)
    stops_with_its_group(attempt)
    attempt.client.replies["worker.heartbeat"] = [OK] * accepted + [CANCELLED]
    finish = attempt.run()
    assert [grace_s for _, grace_s in attempt.harness.cancels] == [10]
    assert len(attempt.client.params("worker.heartbeat")) == accepted + 1
    assert attempt.client.times("worker.heartbeat")[-1] == at
    assert attempt.client.times("worker.finish") == [at]
    assert attempt.harness.read == ["collect", "trajectory"]
    assert_failed(attempt, finish, "cancelled", None)
    assert set(REVIEW) <= set(listed(finish))
    assert finish["trajectory"]["caps_hit"] is None


@pytest.mark.parametrize("reply", [OK, {"ok": True, "cancelled": False}])
def test_a_heartbeat_that_reports_no_cancel_never_stops_the_harness(attempt, reply):
    attempt.change(heartbeat_s=13)
    attempt.harness.on_start = lambda task: attempt.write_group()
    attempt.on_wait = lambda elapsed: attempt.groups.clear() if elapsed == DURATION_S else None
    attempt.client.replies["worker.heartbeat"] = [reply] * 6
    assert attempt.run()["outcome"] == "ok"
    assert attempt.client.times("worker.heartbeat") == [0, 0, 13, 26, 39, 52]
    assert attempt.harness.cancels == []


def test_a_cancelled_run_is_staged_once_its_group_is_gone_and_no_heartbeat_is_sent(attempt):
    """The cancel is seen at 13 s. The last child is gone at 50 s, which is after the cap."""
    attempt.change(heartbeat_s=13, wall_clock_s=30)
    attempt.harness.on_start = lambda task: attempt.write_group()
    attempt.client.replies["worker.heartbeat"] = [OK, OK, CANCELLED]

    def on_wait(elapsed):
        assert attempt.harness.read == []
        assert not attempt.evidence_dir.exists()
        if elapsed == 50:
            attempt.groups.clear()

    attempt.on_wait = on_wait
    finish = attempt.run()
    assert attempt.client.times("worker.heartbeat") == [0, 0, 13]
    assert attempt.client.times("worker.finish") == [50]
    assert len(attempt.harness.cancels) == 1
    assert_failed(attempt, finish, "cancelled", None)
    assert finish["trajectory"]["caps_hit"] is None


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize("summary", [{**SUMMARY, "complete": 0}, {}])
def test_a_cancelled_run_with_an_incomplete_trajectory_stays_cancelled(attempt, summary, exit_code):
    stops_with_its_group(attempt)
    attempt.harness.play(trajectory=Trajectory(EVENTS, summary=summary), exit_code=exit_code)
    attempt.client.replies["worker.heartbeat"] = [OK, CANCELLED]
    finish = attempt.run()
    assert_failed(attempt, finish, "cancelled", None)
    assert finish["trajectory"]["complete"] == 0


def test_a_cancel_reported_after_the_cap_does_not_stop_the_harness_again(attempt):
    never_ends(attempt, 20)
    attempt.change(heartbeat_s=13)
    attempt.harness.on_start = lambda task: attempt.write_group()  # it outlives the cancel
    attempt.client.replies["worker.heartbeat"] = [OK, OK, OK, CANCELLED]
    attempt.on_wait = lambda elapsed: attempt.groups.clear() if elapsed == 45 else None
    finish = attempt.run()
    assert attempt.client.times("worker.heartbeat") == [0, 0, 13, 26]
    assert attempt.client.times("worker.finish") == [45]
    assert len(attempt.harness.cancels) == 1
    assert_failed(attempt, finish, "cancelled", None)
    assert finish["trajectory"]["caps_hit"] == "wall_clock"


def test_a_cancel_reported_after_the_harness_has_exited_stops_its_children(attempt):
    attempt.change(heartbeat_s=70)
    stops_with_its_group(attempt)
    attempt.client.replies["worker.heartbeat"] = [OK, OK, CANCELLED]
    finish = attempt.run()
    assert attempt.client.times("worker.finish") == [70]
    assert len(attempt.harness.cancels) == 1
    assert_failed(attempt, finish, "cancelled", None)


def test_a_cancelled_run_that_cannot_be_stopped_is_left_to_the_lease_expiry(attempt):
    attempt.change(lease_ttl_s=30)
    attempt.harness.on_start = lambda task: attempt.write_group()  # it outlives the cancel
    attempt.client.replies["worker.heartbeat"] = [OK, CANCELLED]
    attempt.run_only()
    assert attempt.clock.now() - START == 31
    assert attempt.client.times("worker.heartbeat") == [0, 0]
    assert attempt.client.params("worker.finish") == []
    assert not attempt.evidence_dir.exists()


SANDBOX_IS_ON = '{"type":"system","subtype":"init","sandbox_enabled":true}'
SANDBOX_IS_OFF = '{"type":"system","subtype":"init","sandbox_enabled":false}'
NO_FIELD = '{"type":"system","subtype":"init"}'
NOT_INIT = '{"type":"assistant","sandbox_enabled":true}'
MARKER = "fictitious-text-of-the-stream"
MIB = 1024 * 1024


class RecordingGate(SandboxGate):
    """A gate that records how it's used, and raises in the method named by ``fails``."""

    built_at: list[int]
    calls: list[tuple]  # each method's name and arguments
    threads: set[int]
    active: list[str]  # the calls that haven't returned yet
    fails: str | None

    def __init__(self, clock, kill):
        super().__init__(clock, kill)
        self.built_at.append(clock.now() - START)

    def _record(self, name, method, *args):
        if self.active:  # the gate calls itself
            return method(*args)
        self.calls.append((name, *args))
        self.threads.add(threading.get_ident())
        self.active.append(name)
        try:
            if self.fails == name:
                raise RuntimeError(MARKER)
            return method(*args)
        finally:
            self.active.pop()

    def feed(self, line):
        return self._record("feed", super().feed, line)

    def poll(self):
        return self._record("poll", super().poll)

    def close(self):
        return self._record("close", super().close)


@pytest.fixture
def gate(monkeypatch) -> type[RecordingGate]:
    """The class of every gate that the runner builds. It holds the records of them all."""

    class Gate(RecordingGate):
        built_at, calls, threads, active, fails = [], [], set(), [], None

    monkeypatch.setattr(runner, "SandboxGate", Gate)
    return Gate


def names(gate: type[RecordingGate]) -> list[str]:
    return [name for name, *_ in gate.calls]


def needs_sandbox(attempt: Attempt, *lines: str) -> Path:
    """Have the run need the sandbox and start with these lines. Returns the stream's file."""
    attempt.change(run_spec=dataclasses.replace(attempt.ctx.run_spec, sandbox=True))
    attempt.harness.play(lines=lines)
    return attempt.task_dir / "run/harness.jsonl"


def sandbox_reports(attempt: Attempt) -> list[dict]:
    """The heartbeats with a ``sandbox_off``, without what every heartbeat has."""
    return [
        {name: value for name, value in params.items() if name not in FIRST_HEARTBEAT}
        for params in attempt.client.params("worker.heartbeat")
        if "sandbox_off" in params
    ]


def assert_sandbox_off(attempt: Attempt, at: int, *, stopped_before: bool = False) -> dict:
    """Run an attempt that must be over at ``at`` seconds as its sandbox isn't confirmed.

    One heartbeat says so. The harness is stopped after that, or was ``stopped_before`` for
    another reason.
    """
    cancels_at_report = []

    def on_call(method):
        if "sandbox_off" in attempt.client.calls[-1][1]:
            cancels_at_report.append(len(attempt.harness.cancels))

    attempt.client.on_call = on_call
    finish = attempt.run()
    assert_failed(attempt, finish, "error", "SANDBOX_OFF")
    assert [grace_s for _, grace_s in attempt.harness.cancels] == [10]
    assert attempt.client.times("worker.finish") == [at]
    [report] = sandbox_reports(attempt)
    assert report["sandbox_off"] is True
    assert cancels_at_report == [int(stopped_before)]
    return finish


def test_a_run_with_its_sandbox_reports_nothing_about_it(attempt):
    needs_sandbox(attempt, SANDBOX_IS_ON)
    assert attempt.run()["outcome"] == "ok"
    assert sandbox_reports(attempt) == []


NAMED_GROUP = {"harness_pgid": GROUP, "harness_started_at": GROUP_STARTED_AT}


@pytest.mark.parametrize("group", [{}, NAMED_GROUP], ids=["no-group", "group"])
def test_the_report_of_a_missing_sandbox_names_the_group_if_there_is_one(attempt, group):
    needs_sandbox(attempt, SANDBOX_IS_OFF)
    if group:
        stops_with_its_group(attempt)
    assert_sandbox_off(attempt, 0)
    assert sandbox_reports(attempt) == [{**group, "sandbox_off": True}]


@pytest.mark.parametrize("answer", [DOWN, INVALID_STATE], ids=["no-reply", "other-error"])
def test_a_missing_sandbox_is_reported_once_and_the_harness_stopped_whatever_the_answer(
    attempt, answer
):
    needs_sandbox(attempt, SANDBOX_IS_OFF)
    attempt.client.replies["worker.heartbeat"] = [OK, answer]
    assert_sandbox_off(attempt, 0)
    assert attempt.client.times("worker.heartbeat") == [0, 0]


@pytest.mark.parametrize("error", [LEASE_LOST, BAD_TOKEN], ids=["lease-lost", "bad-token"])
def test_a_lease_lost_when_a_missing_sandbox_is_reported_ends_the_run_without_a_finish(
    attempt, error
):
    needs_sandbox(attempt, SANDBOX_IS_OFF)
    attempt.client.replies["worker.heartbeat"] = [OK, error]
    attempt.run_only()
    assert len(sandbox_reports(attempt)) == 1
    assert len(attempt.harness.cancels) == 1
    assert attempt.client.params("worker.finish") == []
    assert not attempt.evidence_dir.exists()


def test_an_interrupt_while_a_missing_sandbox_is_reported_stops_the_harness(attempt):
    needs_sandbox(attempt, SANDBOX_IS_OFF)
    interrupt = SystemExit()
    attempt.client.replies["worker.heartbeat"] = [OK, interrupt]
    assert_raised(attempt, interrupt)
    assert len(attempt.harness.cancels) == 1


def test_no_module_of_the_worker_imports_the_store():
    package = Path(runner.__file__).parent
    names = {name for path in package.rglob("*.py") for name in imported(path)}
    assert "evalwright.adapters.base" in names
    assert not [name for name in names if f"{name}.".startswith("evalwright.store.")]
    assert "db_path" not in {field.name for field in dataclasses.fields(AttemptContext)}


def test_a_missing_first_event_stops_the_harness_long_before_the_next_heartbeat(attempt):
    needs_sandbox(attempt)
    attempt.change(heartbeat_s=300)
    stops_with_its_group(attempt)
    assert_sandbox_off(attempt, 31)  # the first look after the 30 s
    assert attempt.client.times("worker.heartbeat") == [0, 0, 31]


def test_a_missing_stream_is_looked_for_again(attempt, gate):
    stream = needs_sandbox(attempt)
    start = attempt.harness.start

    def start_without_stream(run):
        handle = start(run)
        stream.unlink()
        return handle

    attempt.harness.start = start_without_stream
    assert_sandbox_off(attempt, 31)
    assert names(gate) == ["poll"] * 32


def test_the_30_s_count_from_when_the_harness_has_started(attempt, gate):
    needs_sandbox(attempt)
    attempt.harness.on_start = lambda task: attempt.clock.advance(40)
    assert_sandbox_off(attempt, 71)
    assert gate.built_at == [40]


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize("first", [NOT_INIT, NO_FIELD, SANDBOX_IS_OFF, "not JSON", ""])
def test_a_first_event_that_does_not_confirm_the_sandbox_stops_the_run(attempt, first, exit_code):
    needs_sandbox(attempt, first, SANDBOX_IS_ON)
    attempt.harness.play(exit_code=exit_code)
    stops_with_its_group(attempt)
    assert_sandbox_off(attempt, 0)


@pytest.mark.parametrize("at", [1, 30])
def test_a_first_event_in_time_lets_the_run_finish(attempt, gate, at):
    stream = needs_sandbox(attempt)

    def on_wait(elapsed):
        if elapsed == at:
            stream.write_text(f"{SANDBOX_IS_ON}\n{SANDBOX_IS_OFF}\n")

    attempt.on_wait = on_wait
    finish = attempt.run()
    assert (finish["outcome"], finish["error_code"]) == ("ok", None)
    assert "gate" in finish
    assert attempt.harness.cancels == []
    assert attempt.client.times("worker.finish") == [DURATION_S]
    assert gate.calls == [("poll",)] * at + [("feed", f"{SANDBOX_IS_ON}\n".encode())]


def test_a_first_event_that_comes_too_late_stops_the_run(attempt):
    stream = needs_sandbox(attempt)
    attempt.on_wait = lambda elapsed: elapsed == 31 and stream.write_text(f"{SANDBOX_IS_ON}\n")
    assert_sandbox_off(attempt, 31)


def test_a_partly_written_first_line_is_read_again(attempt, gate):
    stream = needs_sandbox(attempt)
    parts = {3: SANDBOX_IS_ON[:20], 5: SANDBOX_IS_ON[20:], 7: "\n"}

    def on_wait(elapsed):
        with stream.open("a") as file:
            file.write(parts.get(elapsed, ""))

    attempt.on_wait = on_wait
    assert attempt.run()["outcome"] == "ok"
    assert attempt.harness.cancels == []
    assert gate.calls == [("poll",)] * 7 + [("feed", f"{SANDBOX_IS_ON}\n".encode())]


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize("written", ["", SANDBOX_IS_ON[:20], SANDBOX_IS_ON])
def test_a_harness_that_exits_without_a_whole_first_line_had_no_sandbox(
    attempt, gate, written, exit_code
):
    stream = needs_sandbox(attempt)
    ends(attempt, exit_code, complete=0)
    attempt.harness.play(duration_s=5)
    attempt.on_wait = lambda elapsed: stream.write_text(written)
    finish = assert_sandbox_off(attempt, 5)
    assert finish["trajectory"]["complete"] == 0
    assert "feed" not in names(gate)
    assert names(gate)[-1] == "close"


def test_a_first_line_written_just_before_the_exit_still_counts(attempt, gate):
    stream = needs_sandbox(attempt)
    attempt.harness.play(duration_s=5)
    attempt.on_wait = lambda elapsed: elapsed == 5 and stream.write_text(f"{SANDBOX_IS_ON}\n")
    assert attempt.run()["outcome"] == "ok"
    assert attempt.harness.cancels == []
    assert names(gate) == ["poll"] * 5 + ["feed", "close"]


@pytest.mark.parametrize(
    ("fails", "lines", "at"), [("feed", [SANDBOX_IS_ON], 0), ("poll", [], 0), ("close", [], 5)]
)
def test_a_gate_that_fails_counts_as_no_sandbox_and_its_error_is_not_shown(
    attempt, gate, capfd, caplog, fails, lines, at
):
    caplog.set_level(0)
    gate.fails = fails
    needs_sandbox(attempt, *lines)
    attempt.harness.play(duration_s=5)
    finish = assert_sandbox_off(attempt, at)
    assert names(gate).count(fails) == 1
    assert MARKER not in json.dumps(finish)
    assert MARKER not in "".join([*capfd.readouterr(), caplog.text])
    assert all(MARKER.encode() not in (data or b"") for data in tree(attempt.home).values())


def test_a_stream_that_cannot_be_read_counts_as_no_sandbox(attempt):
    stream = needs_sandbox(attempt)

    def on_wait(elapsed):
        if elapsed == 3:
            stream.unlink()
            stream.mkdir()

    attempt.on_wait = on_wait
    assert_sandbox_off(attempt, 3)


def replace_stream(stream: Path, kind: str) -> None:
    """Put something that isn't a readable regular file in place of the stream."""
    stream.unlink()
    if kind == "folder":
        stream.mkdir()
    elif kind == "fifo":
        os.mkfifo(stream)
    elif kind == "link":
        other = stream.with_name("other.jsonl")
        other.write_text(f"{SANDBOX_IS_ON}\n")
        stream.symlink_to(other)
    else:
        stream.symlink_to("/dev/zero")


@pytest.mark.parametrize("kind", ["folder", "fifo", "link", "endless"])
def test_a_replaced_stream_still_ends_with_one_sandbox_off_finish(attempt, monkeypatch, kind):
    """The harness reads its stream in collect and trajectory, as the real adapter does."""
    stream = needs_sandbox(attempt)
    stops_with_its_group(attempt)
    hooks = attempt.task_dir / "run/hooks.jsonl"
    monkeypatch.setattr(
        attempt.harness, "collect", lambda h: RunResult(None, read_usage(stream, "1.0"), stream)
    )
    monkeypatch.setattr(attempt.harness, "trajectory", lambda h: to_trajectory(stream, hooks))
    attempt.on_wait = lambda elapsed: elapsed == 3 and replace_stream(stream, kind)
    finish = assert_sandbox_off(attempt, 3)
    assert finish["trajectory"]["complete"] == 0


@pytest.mark.parametrize("method", ["collect", "trajectory"])
@pytest.mark.parametrize("timed_out", [False, True])
def test_a_run_without_a_sandbox_that_cannot_be_read_has_an_empty_usage(
    attempt, capfd, caplog, method, timed_out
):
    caplog.set_level(0)
    needs_sandbox(attempt, *([] if timed_out else [SANDBOX_IS_OFF]))
    if timed_out:
        never_ends(attempt, 20)
    read = getattr(attempt.harness, method)
    setattr(attempt.harness, method, raise_once(read, ValueError(MARKER)))
    finish = assert_sandbox_off(attempt, 20 if timed_out else 0, stopped_before=timed_out)
    usage = finish["usage"]
    assert usage.pop("harness_version") == "1.2.3"
    assert set(usage.values()) == {None}
    assert finish["trajectory"]["complete"] == 0
    assert finish["trajectory"]["caps_hit"] == ("wall_clock" if timed_out else None)
    assert MARKER not in json.dumps(finish)
    assert MARKER not in "".join([*capfd.readouterr(), caplog.text])
    assert all(MARKER.encode() not in (data or b"") for data in tree(attempt.home).values())


def confirmed(attempt: Attempt) -> None:
    needs_sandbox(attempt, SANDBOX_IS_ON)


def confirmed_and_cancelled(attempt: Attempt) -> None:
    confirmed(attempt)
    cancelled_later(attempt)


def confirmed_and_timed_out(attempt: Attempt) -> None:
    confirmed(attempt)
    never_ends(attempt, 20)


@pytest.mark.parametrize("method", ["collect", "trajectory"])
@pytest.mark.parametrize(
    ("make", "error"),
    [
        (normal, OSError),
        (confirmed, OSError),
        (confirmed_and_cancelled, OSError),
        (confirmed_and_timed_out, OSError),
        (sandbox_off, KeyboardInterrupt),
    ],
)
def test_any_other_error_while_the_run_is_read_is_raised(attempt, make, error, method):
    make(attempt)
    raised = error("fictitious")
    setattr(attempt.harness, method, raise_once(getattr(attempt.harness, method), raised))
    assert_raised(attempt, raised)


@pytest.mark.parametrize("line_end", ["", "\n"])
def test_a_first_line_over_1_mib_is_never_fed(attempt, gate, line_end):
    stream = needs_sandbox(attempt)
    line = SANDBOX_IS_ON.ljust(MIB + 1) + line_end
    attempt.on_wait = lambda elapsed: elapsed == 2 and stream.write_text(line)
    assert_sandbox_off(attempt, 2)
    assert "feed" not in names(gate)


def test_a_first_line_of_exactly_1_mib_is_fed(attempt, gate):
    needs_sandbox(attempt, SANDBOX_IS_ON.ljust(MIB))
    assert attempt.run()["outcome"] == "ok"
    [(name, line)] = gate.calls
    assert (name, len(line)) == ("feed", MIB + 1)


@pytest.mark.parametrize("first", [SANDBOX_IS_ON, SANDBOX_IS_OFF])
def test_the_gate_is_called_from_one_thread_and_never_stops_the_harness_itself(
    attempt, gate, first
):
    stream = needs_sandbox(attempt)
    attempt.on_wait = lambda elapsed: elapsed == 4 and stream.write_text(f"{first}\n")
    active = []
    attempt.harness.on_cancel = lambda: active.append(list(gate.active))
    attempt.run()
    assert gate.threads == {threading.get_ident()}
    assert names(gate) == ["poll"] * 4 + ["feed"]
    assert len(gate.built_at) == 1
    assert active == ([] if first == SANDBOX_IS_ON else [[]])


def test_an_error_while_a_run_without_a_sandbox_is_stopped_is_raised(attempt, gate):
    """It couldn't be stopped, so it's left to the lease expiry. The gate's error isn't shown."""
    gate.fails = "poll"
    needs_sandbox(attempt)
    error = TimeoutError("still there")
    attempt.harness.on_cancel = raise_once(lambda: None, error)
    assert_raised(attempt, error)
    assert error.__context__ is None


@pytest.mark.parametrize("first", [SANDBOX_IS_ON, SANDBOX_IS_OFF])
def test_the_stream_keeps_every_byte(attempt, first):
    lines = [first, '{"type":"assistant"}', "not JSON", '{"type":"result"}']
    stream = needs_sandbox(attempt, *lines)
    attempt.run()
    assert len(attempt.harness.cancels) == (first == SANDBOX_IS_OFF)
    assert stream.read_bytes() == "".join(f"{line}\n" for line in lines).encode()


@pytest.mark.parametrize("lines", [(), (NOT_INIT,), (NO_FIELD,), (SANDBOX_IS_OFF,)])
def test_a_run_that_needs_no_sandbox_is_not_checked(attempt, gate, lines):
    attempt.harness.play(lines=lines)
    finish = attempt.run()
    assert (finish["outcome"], finish["error_code"]) == ("ok", None)
    assert attempt.harness.cancels == []
    assert gate.built_at == []


def test_a_run_stopped_at_the_cap_without_a_first_event_had_no_sandbox(attempt):
    needs_sandbox(attempt)
    never_ends(attempt, 20)
    finish = assert_sandbox_off(attempt, 20, stopped_before=True)
    assert finish["trajectory"]["caps_hit"] == "wall_clock"


def test_a_run_cancelled_before_its_first_event_is_cancelled(attempt):
    needs_sandbox(attempt)
    stops_with_its_group(attempt)
    attempt.client.replies["worker.heartbeat"] = [OK, CANCELLED]
    assert_failed(attempt, attempt.run(), "cancelled", None)
    assert len(attempt.harness.cancels) == 1


@pytest.mark.parametrize(
    ("accepted", "times"), [(2, [0, 0, 0]), (3, [0, 0, 0, 13])], ids=["at-the-report", "later"]
)
def test_a_cancel_reported_after_the_sandbox_was_found_off_does_not_hide_that(
    attempt, accepted, times
):
    needs_sandbox(attempt, SANDBOX_IS_OFF)
    attempt.change(heartbeat_s=13)
    attempt.harness.on_start = lambda task: attempt.write_group()  # it outlives the cancel
    attempt.client.replies["worker.heartbeat"] = [OK] * accepted + [CANCELLED]
    attempt.on_wait = lambda elapsed: attempt.groups.clear() if elapsed == 45 else None
    assert_sandbox_off(attempt, 45)
    assert attempt.client.times("worker.heartbeat") == times


def cancel_raises(attempt: Attempt, *errors: BaseException) -> list[dict]:
    """Have the first ``cancel`` calls raise these. Returns the keywords of every call."""
    calls = []
    cancel = attempt.harness.cancel
    left = list(errors)

    def logged(handle, **keywords):
        calls.append(keywords)
        if left:
            raise left.pop(0)
        cancel(handle, **keywords)

    attempt.harness.cancel = logged
    return calls


AT_ONCE = {"grace_s": 0}


@pytest.mark.parametrize(
    ("errors", "calls", "stopped"),
    [
        ([], [{}], 1),
        ([SystemExit], [{}, AT_ONCE], 1),
        ([SystemExit, KeyboardInterrupt, SystemExit], [{}, AT_ONCE, AT_ONCE, AT_ONCE], 1),
        ([TimeoutError], [{}], 0),
        ([SystemExit, TimeoutError], [{}, AT_ONCE], 0),
    ],
)
@pytest.mark.parametrize(
    ("where", "first"),
    [(in_wait, KeyboardInterrupt()), (in_a_later_heartbeat, INVALID_STATE)],
)
def test_an_interrupted_clean_up_goes_on_until_the_harness_is_stopped(
    attempt, where, first, errors, calls, stopped
):
    where(attempt, first)
    made = cancel_raises(attempt, *[error() for error in errors])
    assert_raised(attempt, first)
    assert made == calls
    assert len(attempt.harness.cancels) == stopped


# The check on a review

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "evals/fixtures/mr-none-check"
KNOWN_PASS = ROOT / "tests/evals/cases/mr-none-check/known-pass/review.json"
DROPPED = "brown-fox"  # stands for a comment's text that must not be passed on
HALF = '{"schema": "review.v1", "comm'


def comment(line: int, text: str = "Slow.") -> dict:
    """A comment on ``app.py``. Only line 1 is in the diff."""
    return {"file": "app.py", "line": line, "severity": "major", "comment": text, "evidence": ""}


def review_of(*comments: dict) -> str:
    return json.dumps({"schema": "review.v1", "source": SOURCE, "comments": list(comments)})


def in_both(attempt: Attempt, name: str) -> str:
    """The text of a file that is the same in the evidence and in ``artifacts/``."""
    artifact = attempt.task_dir / "artifacts" / name
    assert not artifact.is_symlink()
    data = (attempt.evidence_dir / name).read_bytes()
    assert artifact.read_bytes() == data
    return data.decode()


def assert_nowhere(marker: str, attempt: Attempt, capfd, caplog) -> None:
    """The text is in no call to the daemon and no output."""
    assert marker not in repr(attempt.client.calls)
    assert marker not in "".join([*capfd.readouterr(), caplog.text])


@pytest.mark.parametrize("fixture", [False, True])
def test_only_the_checked_review_is_staged_and_shown(attempt, capfd, caplog, fixture):
    caplog.set_level(0)
    attempt.change(fixture=fixture)
    attempt.harness.outputs = {
        "review.md": "# The harness's own\n",
        "review.json": review_of(comment(1), comment(1, DROPPED) | {"file": "other.py"}),
    }
    finish = attempt.run()
    assert (finish["outcome"], finish["error_code"]) == ("ok", None)
    assert json.loads(in_both(attempt, "review.json")) == json.loads(review_of(comment(1)))
    review_md = in_both(attempt, "review.md")
    assert review_md.startswith("# Review\n")
    assert "    Slow.\n" in review_md
    assert "The harness's own" not in review_md
    assert DROPPED not in review_md
    assert finish["scores"] == scores(comments=1, anchors_dropped=1)
    assert json.loads(in_both(attempt, "scores.json")) == finish["scores"]
    gate = None if fixture else {"artifacts": ["review.md", "review.json"]}
    assert finish.get("gate") == gate
    assert set(REVIEW) <= set(listed(finish))
    parse_finish(finish)  # the daemon takes it
    assert_nowhere(DROPPED, attempt, capfd, caplog)


def test_the_reply_to_copy_has_no_path_of_the_snapshot(attempt, monkeypatch):
    monkeypatch.setenv("HOME", str(attempt.home.parent))  # the evalwright home is in it, as usual
    text = f"See {attempt.task_dir}/work/files/app.py."
    attempt.harness.outputs = {"review.json": review_of(comment(1, text))}
    assert attempt.run()["outcome"] == "ok"
    assert in_both(attempt, "review.md").endswith(
        "\n\n    app.py:1\n    > x = 1\n    See app.py.\n~~~~\n"
    )
    assert json.loads(in_both(attempt, "review.json")) == json.loads(review_of(comment(1, text)))


@pytest.mark.parametrize("folder", ["user", "evalwright"])
def test_there_is_no_reply_to_copy_with_a_home_in_it(attempt, monkeypatch, folder):
    monkeypatch.setenv("HOME", "/home/example")
    home = {"user": "/home/example", "evalwright": attempt.home}[folder]
    attempt.harness.outputs = {"review.json": review_of(comment(1, f"See {home}/notes."))}
    assert attempt.run()["outcome"] == "ok"
    assert in_both(attempt, "review.md").endswith(
        "\n\n## Reply to copy\n\nThere is none: a comment names a folder of this computer.\n"
    )


@pytest.mark.parametrize(
    ("text", "ending"),
    [
        (
            "See {real}/tasks/7/work/files/app.py.",
            "\n\n    app.py:1\n    > x = 1\n    See app.py.\n~~~~\n",
        ),
        (
            "See {real}/config.yaml.",
            "\n\nThere is none: a comment names a folder of this computer.\n",
        ),
    ],
    ids=["snapshot", "evalwright home"],
)
def test_a_home_behind_a_link_is_not_in_the_reply(attempt, monkeypatch, text, ending):
    monkeypatch.setenv("HOME", "/home/example")
    real = attempt.home.rename(attempt.home.with_name("disk")).resolve()
    attempt.home.symlink_to(real)
    attempt.harness.outputs = {"review.json": review_of(comment(1, text.format(real=real)))}
    assert attempt.run()["outcome"] == "ok"
    assert in_both(attempt, "review.md").endswith(ending)


def test_a_user_home_behind_a_link_leaves_no_reply(attempt, monkeypatch, tmp_path):
    real = tmp_path.resolve() / "disk"
    real.mkdir()
    (tmp_path / "user").symlink_to(real)
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    attempt.harness.outputs = {"review.json": review_of(comment(1, f"See {real}/notes."))}
    assert attempt.run()["outcome"] == "ok"
    assert in_both(attempt, "review.md").endswith(
        "\n\nThere is none: a comment names a folder of this computer.\n"
    )


def test_what_the_harness_writes_to_work_does_not_change_the_check(attempt):
    def on_start(task):
        longer = PATCH.replace("+1 @@", "+1,2 @@") + "+y = 2\n"
        assert len(runner.parse_patch(longer.encode())[0].new_lines) == 2  # it would be taken
        (task / "work/diff.patch").write_text(longer)
        (task / "work/meta.json").write_text(json.dumps(META | {"head": "other-head"}))

    attempt.harness.on_start = on_start
    attempt.harness.outputs = {"review.json": review_of(comment(2))}
    finish = attempt.run()
    assert finish["outcome"] == "ok"
    assert finish["scores"] == scores(comments=1, anchors_dropped=0)
    assert json.loads(in_both(attempt, "review.json")) == json.loads(review_of(comment(2)))
    review_md = in_both(attempt, "review.md")
    assert "\n\nLine: 2, which isn't in the diff\n\n" in review_md
    assert "other-head" not in review_md


@pytest.mark.parametrize("fixture", [False, True])
def test_a_comment_on_an_unchanged_file_is_staged_and_shown_as_such(attempt, fixture):
    attempt.change(fixture=fixture)
    (attempt.task_dir / "work/files/src").mkdir()
    (attempt.task_dir / "work/files/src/market.py").write_text("sell = 1\n")
    kept = comment(1, "Sells it twice.") | {"file": "src/market.py", "severity": "blocker"}
    attempt.harness.outputs = {"review.json": review_of(kept)}
    finish = attempt.run()
    assert finish["outcome"] == "ok"
    assert finish["scores"] == scores(comments=1, anchors_dropped=0)
    assert json.loads(in_both(attempt, "review.json")) == json.loads(review_of(kept))
    review_md = in_both(attempt, "review.md")
    assert "Suggestion: request changes (1 blocker: src/market.py)\n" in review_md
    assert "\n\nLine: 1, in a file that isn't part of the change\n\n" in review_md
    assert "sell = 1" not in review_md  # its code isn't shown
    parse_finish(finish)  # the daemon takes it


def test_what_the_harness_does_to_the_snapshot_does_not_change_which_files_are_in_it(attempt):
    files = attempt.task_dir / "work/files"
    (files / "market.py").write_text("sell = 1\n")

    def on_start(task):
        (files / "market.py").unlink()
        (files / "planted.py").write_text(DROPPED)

    attempt.harness.on_start = on_start
    kept = comment(1) | {"file": "market.py"}
    planted = comment(1, DROPPED) | {"file": "planted.py"}
    attempt.harness.outputs = {"review.json": review_of(kept, planted)}
    assert attempt.run()["scores"] == scores(comments=1, anchors_dropped=1)
    assert json.loads(in_both(attempt, "review.json")) == json.loads(review_of(kept))
    assert DROPPED not in in_both(attempt, "review.md")


def change_earlier(path: Path) -> None:
    other = {"task_id": 4, "comments": [comment(1, DROPPED)]}
    path.write_text(json.dumps(NO_EARLIER | other))


def delete_earlier(path: Path) -> None:
    path.unlink()


@pytest.mark.parametrize("spoil", [change_earlier, delete_earlier])
def test_what_the_harness_does_to_the_earlier_review_does_not_change_the_draft(attempt, spoil):
    path = attempt.task_dir / "work/earlier_review.json"
    earlier = {"task_id": 3, "comments": [comment(12, "The fox is late.")]}
    path.write_text(json.dumps(NO_EARLIER | earlier))
    attempt.harness.on_start = lambda task: spoil(path)
    finish = attempt.run()
    assert finish["outcome"] == "ok"
    assert finish["scores"] == scores(comments=0, anchors_dropped=0)
    assert in_both(attempt, "review.json") == REVIEW["review.json"]
    review_md = in_both(attempt, "review.md")
    section = review_md.removeprefix(REVIEW["review.md"])
    assert section != review_md  # what comes before it is as without an earlier review
    assert section.startswith("\n## Comments of the earlier review\n")
    assert "`review.json` of task 3," in section
    assert section.endswith("\nLine: 12\n\nComment:\n\n    The fox is late.\n")
    assert DROPPED not in section


def no_review(path: Path) -> None:
    pass


def an_invalid_review(path: Path) -> None:
    path.write_text(HALF)


def a_linked_review(path: Path) -> None:
    target = path.parents[1] / "work/review.json"
    target.write_text(REVIEW["review.json"])
    path.symlink_to(target)


def a_review_over_1_mib(path: Path) -> None:
    path.write_text(REVIEW["review.json"].ljust(MIB + 1))


@pytest.mark.parametrize("fixture", [False, True])
@pytest.mark.parametrize(
    ("write", "error_code", "staged"),
    [
        (no_review, "review_schema", None),
        (an_invalid_review, "review_schema", HALF),
        (a_linked_review, "artifact_unsafe", None),
        (a_review_over_1_mib, "artifact_unsafe", None),
    ],
)
def test_a_review_that_fails_the_check_fails_the_attempt(
    attempt, write, error_code, staged, fixture
):
    attempt.change(fixture=fixture)
    attempt.harness.outputs = {"review.md": "# The harness's own\n"}
    attempt.harness.on_start = lambda task: write(task / "artifacts/review.json")
    finish = attempt.run(graders=lambda evidence_dir, trajectory: GRADES)
    assert_failed(attempt, finish, "error", error_code)
    assert (attempt.evidence_dir / "review.md").read_text() == "# The harness's own\n"
    assert ("review.json" in listed(finish)) is (staged is not None)
    if staged is not None:
        assert (attempt.evidence_dir / "review.json").read_text() == staged
    assert finish["scores"] == read_json(attempt.evidence_dir / "scores.json") == []
    assert finish["grades"] == GRADES


def test_a_review_that_cannot_be_opened_still_ends_in_one_finish(
    attempt, monkeypatch, capfd, caplog
):
    """A kernel lease on the file gives this error."""
    caplog.set_level(0)

    def leased(task_dir, name):
        raise BlockingIOError(errno.EAGAIN, MARKER, name)

    monkeypatch.setattr(runner, "read_class_output", leased)
    assert_failed(attempt, attempt.run(), "error", "artifact_unsafe")
    assert_nowhere(MARKER, attempt, capfd, caplog)


def timed_out(attempt: Attempt) -> None:
    never_ends(attempt, 30)


def exits_with_1(attempt: Attempt) -> None:
    ends(attempt, exit_code=1)


@pytest.mark.parametrize(
    ("make", "outcome"),
    [(timed_out, "timeout"), (exits_with_1, "error"), (cancelled_later, "cancelled")],
)
def test_the_review_of_a_run_that_failed_is_staged_unread(attempt, monkeypatch, make, outcome):
    make(attempt)
    attempt.harness.outputs = {"review.json": HALF}
    read = []
    monkeypatch.setattr(runner, "read_class_output", lambda *args: read.append(args))
    finish = attempt.run()
    assert_failed(attempt, finish, outcome, None)
    assert read == []
    assert (attempt.evidence_dir / "review.json").read_text() == HALF
    assert "review.md" not in listed(finish)
    assert finish["scores"] == read_json(attempt.evidence_dir / "scores.json") == []


def test_a_link_in_place_of_review_md_is_replaced(attempt, tmp_path):
    target = tmp_path / "outside.md"
    target.write_text("outside")
    attempt.harness.outputs = {"review.json": REVIEW["review.json"]}
    attempt.harness.on_start = lambda task: (task / "artifacts/review.md").symlink_to(target)
    finish = attempt.run()
    assert finish["outcome"] == "ok"
    assert in_both(attempt, "review.md") == REVIEW["review.md"]
    assert target.read_text() == "outside"


def is_missing(path: Path) -> None:
    path.unlink()


def is_a_link(path: Path) -> None:
    path.symlink_to(path.rename(path.with_name("moved")))


def is_cut_off(path: Path) -> None:
    path.write_bytes(path.read_bytes()[:-3])


@pytest.mark.parametrize("fixture", [False, True])
@pytest.mark.parametrize("name", ["diff.patch", "meta.json", "earlier_review.json"])
@pytest.mark.parametrize("spoil", [is_missing, is_a_link, is_cut_off])
def test_without_a_readable_source_the_harness_is_not_started(attempt, spoil, name, fixture):
    attempt.change(fixture=fixture)
    spoil(attempt.task_dir / "work" / name)
    finish = attempt.run()
    assert_not_started(attempt, finish)
    assert listed(finish) == ["run.json", "scores.json", "trajectory.jsonl"]
    assert finish["scores"] == []


UNUSABLE_META = {
    "a list": b"[]",
    "not utf-8": b"\xff",
    "too deep": b"[" * 200_000,
    "a source that is no string": json.dumps(META | {"source": None}).encode(),
    "a base that is no string": json.dumps(META | {"base": 1}).encode(),
    "no head": json.dumps({"source": SOURCE, "base": "main"}).encode(),
}


@pytest.mark.parametrize("meta", UNUSABLE_META.values(), ids=UNUSABLE_META.keys())
def test_a_meta_json_that_the_check_cannot_use_ends_the_attempt_before_the_start(attempt, meta):
    (attempt.task_dir / "work/meta.json").write_bytes(meta)
    assert_not_started(attempt, attempt.run())


def test_a_checked_fixture_review_passes_the_schema_grader(attempt):
    attempt.change(fixture=True)
    for source, name in [("diff.patch", "diff.patch"), ("pr.json", "meta.json")]:
        (attempt.task_dir / "work" / name).write_bytes((FIXTURE / source).read_bytes())
    attempt.harness.outputs = {"review.json": KNOWN_PASS.read_text(encoding="utf-8")}
    schema = runpy.run_path(str(ROOT / "evals/graders.py"))["GRADERS"]["schema"]
    results = []

    def graders(evidence_dir, trajectory):
        results.append(schema(evidence_dir, trajectory, FIXTURE))
        return GRADES

    finish = attempt.run(graders)
    assert finish["outcome"] == "ok"
    assert finish["scores"] == scores(comments=2, anchors_dropped=0)
    [result] = results
    assert (result.name, result.passed) == ("schema", True)


def test_a_class_without_a_review_runs_without_reading_the_source(attempt, monkeypatch):
    attempt.change(class_outputs=("review.md",))
    attempt.harness.outputs = {"review.md": "# Notes\n", "review.json": HALF}
    for name in ["diff.patch", "meta.json", "earlier_review.json"]:
        (attempt.task_dir / "work" / name).unlink()
    read = []
    for name in ["read_work_file", "read_class_output"]:
        monkeypatch.setattr(runner, name, lambda *args: read.append(args))
    finish = attempt.run()
    assert (finish["outcome"], finish["error_code"]) == ("ok", None)
    assert read == []
    assert in_both(attempt, "review.md") == "# Notes\n"
    assert finish["gate"] == {"artifacts": ["review.md"]}
    assert "review.json" not in listed(finish)
    assert finish["scores"] == read_json(attempt.evidence_dir / "scores.json") == []


def test_grade_attempt_as_the_hook_gives_the_same_grades_everywhere(attempt):
    attempt.change(fixture=True)
    summary = {**SUMMARY, "refusals": 0, "loops": 0}
    attempt.harness.play(trajectory=Trajectory(EVENTS, summary=summary))
    given, returned = [], []

    def passes(evidence_dir, trajectory, fixture):
        given.append((evidence_dir, trajectory, fixture))
        return SimpleNamespace(name="passes", version=1, passed=True, value=1.0, detail="café")

    def breaks(evidence_dir, trajectory, fixture):
        raise RuntimeError("broken")

    hook = partial(grade_attempt, fixture=FIXTURE, graders={"passes": passes, "breaks": breaks})

    def graders(evidence_dir, trajectory):
        returned.append(hook(evidence_dir, trajectory))
        return returned[-1]

    finish = attempt.run(graders)  # which checks that it's the only finish
    assert finish["outcome"] == "ok"
    assert given == [(attempt.evidence_dir, summary, FIXTURE)]  # and so never artifacts/
    assert [(grade["grader"], grade["passed"]) for grade in finish["grades"]] == [
        ("breaks", False),
        ("passes", True),
        ("no_refusals", True),
        ("no_caps_hit", True),
        ("no_loops", True),
    ]
    data = (attempt.evidence_dir / "grades.json").read_bytes()
    assert returned == [finish["grades"]] == [json.loads(data)]
    assert (attempt.task_dir / "artifacts/grades.json").read_bytes() == data
    parse_finish(finish)  # the daemon takes it


def test_a_link_that_the_harness_planted_at_grades_json_is_replaced(attempt, tmp_path):
    attempt.change(fixture=True)
    target = tmp_path / "target.json"
    target.write_text("untouched")
    copied = attempt.task_dir / "artifacts/grades.json"
    attempt.harness.on_start = lambda task: copied.symlink_to(target)
    attempt.run(partial(grade_attempt, fixture=FIXTURE, graders={}))
    assert target.read_text() == "untouched"
    assert not copied.is_symlink()
    assert copied.read_bytes() == (attempt.evidence_dir / "grades.json").read_bytes()


def test_a_grade_that_names_a_file_whose_name_is_not_utf8_can_be_sent(attempt, monkeypatch):
    """macOS can't have such a file, so only the snapshot has it."""
    attempt.change(fixture=True)
    snapshots = [{}, {os.fsdecode(b"odd\xff"): "other"}]
    monkeypatch.setattr(runner, "snapshot_scope", lambda task_dir: snapshots.pop(0))
    graders = load_graders(ROOT / "evals/graders.py")
    finish = attempt.run(partial(grade_attempt, fixture=FIXTURE, graders=graders))
    [scope] = [grade for grade in finish["grades"] if grade["grader"] == "scope"]
    assert scope["passed"] is False
    assert r"odd\udcff" in scope["detail"]
    parse_finish(finish)  # the daemon refuses a lone surrogate
