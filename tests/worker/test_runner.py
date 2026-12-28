"""One attempt from start to ``worker.finish``, with a fake harness, clock and daemon.

Nothing here waits: the fake ``wait`` moves the fake clock on.
"""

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
from evalwright.cli.launch import process_start_time
from evalwright.cli.main import build_parser
from evalwright.config.load import Config
from evalwright.core.clock import FakeClock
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


class FakeClient:
    """Records each call to the daemon, with the time it was made."""

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self.calls: list[tuple[str, dict, int]] = []

    def call(self, method, params):
        self.calls.append((method, params, self._clock.now()))
        return {"ok": True}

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

    def run(self, graders=None) -> dict:
        """Run the attempt and return the params of its one ``worker.finish``, the last call."""
        done = len(self.client.params("worker.finish"))
        run_attempt(self.ctx, self.harness, self.client, self.clock, self.wait, graders)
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
    assert [beat["harness_pgid"] for beat in attempt.client.params("worker.heartbeat")] == [GROUP]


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
    assert attempt.client.params("worker.heartbeat") == []


def test_the_first_heartbeat_comes_when_the_group_is_on_disk_and_names_it(attempt):
    def on_wait(elapsed):
        if elapsed == 7:
            attempt.write_group()
        if elapsed == DURATION_S:
            attempt.groups.clear()

    attempt.on_wait = on_wait
    attempt.run()
    assert attempt.client.params("worker.heartbeat") == [
        {
            "attempt_id": 41,
            "auth": {"token": RUNNER_TOKEN},
            "harness_pgid": GROUP,
            "harness_started_at": GROUP_STARTED_AT,
        }
    ]
    assert attempt.client.times("worker.heartbeat") == [7]


@pytest.mark.parametrize(("heartbeat_s", "times"), [(13, [0, 13, 26, 39, 52]), (25, [0, 25, 50])])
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
