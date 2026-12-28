"""One attempt from start to ``worker.finish``, with a fake harness, clock and daemon.

Nothing here waits: the fake ``wait`` moves the fake clock on.
"""

import copy
import dataclasses
import hashlib
import json
import os
import signal
import subprocess
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from evalwright.adapters.base import RunSpec, RunStatus, SelfTestReport, Trajectory, Usage
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.cli.client import ClientError, DaemonNotRunningError
from evalwright.cli.launch import process_start_time
from evalwright.cli.main import build_parser
from evalwright.config.load import Config
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.mcp.worker_server import server_from_env
from evalwright.worker import runner
from evalwright.worker.folders import RUNNER_FILES
from evalwright.worker.runner import AttemptContext, run_attempt

START = 1_000_000
DURATION_S = 60
RUNNER_TOKEN = "fictitious-runner-token"
BRIDGE_TOKEN = "fictitious-bridge-token"
GROUP, GROUP_STARTED_AT = 4242, 777
OLD_GROUP = 4000
REVIEW = {"review.md": "# Review\n", "review.json": '{"comments": []}'}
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
    """A fake harness that also writes ``artifacts/`` files, and its process group when told to."""

    def __init__(self, script: FakeScript, outputs: Mapping[str, str]) -> None:
        super().__init__(script)
        self.outputs = outputs
        self.started: list[RunSpec] = []
        self.on_start: Callable[[Path], object] = lambda task_dir: None
        self.read: list[str] = []  # the calls that need a finished run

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
            policy_hash="b" * 64,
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
    assert finish["scores"] == []
    json.dumps(finish)  # it can be sent


def test_each_attempt_has_its_own_idempotency_key(attempt):
    first = attempt.run()
    attempt.next()
    assert attempt.run()["idempotency_key"] != first["idempotency_key"]


def test_the_harness_version_is_the_one_the_harness_reports_itself(attempt, monkeypatch):
    monkeypatch.setattr(attempt.harness, "version", lambda: "9.9.9")
    assert attempt.run()["usage"]["harness_version"] == "9.9.9"
    assert read_json(attempt.evidence_dir / "run.json")["harness_version"] == "9.9.9"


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
    first = attempt.run()
    assert "review.md" in listed(first)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "review.md").write_text("outside")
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
    assert "review.md" not in listed(second)
    assert second["gate"] == {"artifacts": ["review.json"]}
    assert [path.name for path in outside.iterdir()] == ["review.md"]
    assert (outside / "review.md").read_text() == "outside"
    assert (attempt.task_dir / "work/files/app.py").read_text() == "x = 1\n"
    first_evidence = attempt.home / "evidence/uid-1/review.md"
    assert first_evidence.read_text() == REVIEW["review.md"]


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
        "started_at": START + 5,
        "ended_at": START + 5 + DURATION_S,
        "outcome": "ok",
    }
    assert read_json(attempt.evidence_dir / "scores.json") == []
    trajectory = (attempt.evidence_dir / "trajectory.jsonl").read_bytes()
    assert trajectory == b'{"v":1,"seq":1,"t_ms":0,"type":"result","status":"ok"}\n'
    assert (attempt.task_dir / "artifacts/trajectory.jsonl").read_bytes() == trajectory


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
        "work/files",
        "work/files/app.py",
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


def in_the_preparation(attempt: Attempt, monkeypatch, error: BaseException) -> None:
    prepare = raise_once(runner.prepare_harness_folders, error)
    monkeypatch.setattr(runner, "prepare_harness_folders", prepare)


def in_start(attempt: Attempt, monkeypatch, error: BaseException) -> None:
    attempt.harness.start = raise_once(attempt.harness.start, error)


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit, ValueError])
@pytest.mark.parametrize(
    "where", [in_the_first_heartbeat, in_version, in_the_preparation, in_start]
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


@pytest.mark.parametrize(
    ("make", "outcome", "first"),
    [(normal, "ok", DURATION_S), (not_ready, "error", 0), (cancelled, "cancelled", 0)],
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
