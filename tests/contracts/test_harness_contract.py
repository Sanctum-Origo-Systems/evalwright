"""The contract every ``Harness`` keeps. A new adapter joins by adding a line to FACTORIES.

A factory takes a ``RunSpec`` and returns an object with the methods of ``Runs``. An adapter whose
runs are over once they have started joins in INSTANT_FACTORIES instead: it has no
``in_progress``, so only the test that stops such a run leaves it out.
"""

import json
import subprocess
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Protocol

import pytest

from evalwright.adapters.base import (
    Harness,
    RunSpec,
    RunStatus,
    SelfTestReport,
    Trajectory,
    Usage,
    to_jsonl,
)
from evalwright.adapters.claude_code import ClaudeCode, Recording
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.adapters.replay import ReplayHarness
from evalwright.core.clock import FakeClock

STREAMS = Path(__file__).resolve().parents[2] / "tests/fixtures/streams"


@dataclass(frozen=True)
class Scenario:
    """A harness ready to start ``run``, and what that run should give."""

    harness: Harness
    run: RunSpec
    clock: FakeClock
    duration_s: int  # the run is over once the clock has advanced this far
    lines: tuple[str, ...]
    usage: Usage
    exit_code: int = 0
    caps_hit: str | None = None


class InstantRuns(Protocol):
    def completing(self, *, reports_usage: bool = True) -> Scenario:
        """A run that exits by itself, with 0 unless it hits a cap.

        Without ``reports_usage`` it reports only the harness version.
        """
        ...


class Runs(InstantRuns, Protocol):
    def in_progress(self) -> Scenario:
        """A run that is still going right after ``start``."""
        ...


class FakeRuns:
    def __init__(self, run: RunSpec) -> None:
        self._run = run

    def completing(self, *, reports_usage: bool = True) -> Scenario:
        reported = (0.25, 1200, 340, 61_500, 6, "model-a") if reports_usage else (None,) * 6
        clock = FakeClock(1000)
        script = FakeScript(
            clock=clock,
            duration_s=60,
            exit_code=0,
            lines=('{"type":"system"}', '{"type":"result"}'),
            artifacts={},
            usage=Usage(*reported, harness_version="1.2.3"),
            trajectory=Trajectory(
                ({"type": "turn_start"}, {"type": "result"}),
                summary={"complete": 1, "caps_hit": None},
            ),
            self_test=SelfTestReport(passed=True, report="{}", cost_usd=None),
        )
        return Scenario(
            harness=FakeHarness(script),
            run=self._run,
            clock=clock,
            duration_s=script.duration_s,
            lines=script.lines,
            usage=script.usage,
        )

    def in_progress(self) -> Scenario:
        return self.completing()


@dataclass(frozen=True)
class Recorded:
    """One of the recordings in ``tests/fixtures/streams``, and what its run gave."""

    name: str
    usage: Usage
    exit_code: int = 0
    caps_hit: str | None = None

    @property
    def stream(self) -> Path:
        return STREAMS / f"claude-code-2.1.358-{self.name}.jsonl"

    @property
    def golden(self) -> Path:
        return STREAMS / f"claude-code-2.1.358-{self.name}.trajectory.jsonl"


def _usage(cost_usd: float, input_tokens: int, output_tokens: int, ms: int, turns: int) -> Usage:
    model = "claude-sonnet-5-6"
    return Usage(cost_usd, input_tokens, output_tokens, ms, turns, model, "2.1.358")


RECORDED = [
    Recorded("normal", _usage(0.0423842, 8 + 7864 + 70022, 391, 6667, 5)),
    Recorded("multitool", _usage(0.063029, 10 + 12403 + 47270, 867, 9152, 8)),
    # At the turn cap, claude exits 1.
    Recorded("termination", _usage(0.0122958, 6 + 1774 + 32078, 198, 5243, 4), 1, "turns"),
]


class ClaudeRuns:
    """``ClaudeCode`` playing back a recording."""

    def __init__(self, recorded: Recorded, run: RunSpec) -> None:
        self._recorded = recorded
        self._run = run
        (run.task_dir / "run").mkdir(parents=True)
        run.mcp_config.write_text("{}")

    def completing(self, *, reports_usage: bool = True) -> Scenario:
        stream, usage = self._recorded.stream, self._recorded.usage
        if not reports_usage:
            stream = self._run.task_dir.parent / "no-usage.jsonl"
            stream.write_text(json.dumps({"type": "result", "is_error": False}) + "\n")
            usage = Usage(*(None,) * 6, harness_version=usage.harness_version)
        clock = FakeClock(1000)
        recording = Recording(
            stream, usage.harness_version, exit_code=self._recorded.exit_code, duration_s=60
        )
        return Scenario(
            harness=ClaudeCode(Path("/srv/evalwright"), {}, clock, recording=recording),
            run=self._run,
            clock=clock,
            duration_s=recording.duration_s,
            lines=tuple(stream.read_text(encoding="utf-8").splitlines()),
            usage=usage,
            exit_code=recording.exit_code,
            caps_hit=self._recorded.caps_hit,
        )

    def in_progress(self) -> Scenario:
        return self.completing()


class ReplayRuns:
    """``ReplayHarness`` with a recording folder made from a recorded stream."""

    def __init__(self, recorded: Recorded, run: RunSpec) -> None:
        self._recorded = recorded
        self._run = run

    def completing(self, *, reports_usage: bool = True) -> Scenario:
        stream, usage = self._recorded.stream.read_bytes(), self._recorded.usage
        exit_code = self._recorded.exit_code
        if not reports_usage:
            stream = json.dumps({"type": "result", "is_error": False}).encode() + b"\n"
            usage = Usage(*(None,) * 6, harness_version="unavailable")
            exit_code = 0
        folder = self._run.task_dir.parent / "recording"
        folder.mkdir()
        (folder / "harness.jsonl").write_bytes(stream)
        (folder / "hooks.jsonl").touch()
        clock = FakeClock(1000)
        return Scenario(
            harness=ReplayHarness(folder, clock=clock),
            run=self._run,
            clock=clock,
            duration_s=0,
            lines=tuple(stream.decode("utf-8").splitlines()),
            usage=usage,
            exit_code=exit_code,
            caps_hit=self._recorded.caps_hit,
        )


FACTORIES = [
    pytest.param(FakeRuns, id="FakeHarness"),
    *(pytest.param(partial(ClaudeRuns, r), id=f"ClaudeCode-{r.name}") for r in RECORDED),
]
INSTANT_FACTORIES = [
    pytest.param(partial(ReplayRuns, r), id=f"ReplayHarness-{r.name}") for r in RECORDED
]


@pytest.fixture(autouse=True)
def _no_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """No harness here may start a process, whatever its program is."""

    def refuse(*args, **kwargs):
        pytest.fail(f"started a process: {args}")

    monkeypatch.setattr(subprocess, "Popen", refuse)


@pytest.fixture(params=[*FACTORIES, *INSTANT_FACTORIES])
def runs(request: pytest.FixtureRequest, run_spec: RunSpec) -> InstantRuns:
    return request.param(run_spec)


@pytest.fixture(params=FACTORIES)
def lasting_runs(request: pytest.FixtureRequest, run_spec: RunSpec) -> Runs:
    return request.param(run_spec)


def test_a_completed_run_exits_with_its_code_and_is_collected(runs):
    scenario = runs.completing()
    handle = scenario.harness.start(scenario.run)
    scenario.clock.advance(scenario.duration_s + 1)
    assert scenario.harness.status(handle) == RunStatus("exited", scenario.exit_code)

    result = scenario.harness.collect(handle)
    assert result.exit_code == scenario.exit_code
    assert result.usage == scenario.usage
    assert result.transcript == scenario.run.task_dir / "run/harness.jsonl"
    assert result.transcript.read_text(encoding="utf-8").splitlines() == list(scenario.lines)


def test_usage_the_harness_does_not_report_is_none(runs):
    scenario = runs.completing(reports_usage=False)
    handle = scenario.harness.start(scenario.run)
    scenario.clock.advance(scenario.duration_s + 1)
    usage = scenario.harness.collect(handle).usage
    assert usage.cost_usd is None
    assert usage.input_tokens is None
    assert usage.output_tokens is None
    assert usage.duration_ms is None
    assert usage.num_turns is None
    assert usage.model is None
    assert isinstance(usage.harness_version, str)


def test_a_completed_runs_trajectory_ends_in_a_result(runs):
    scenario = runs.completing()
    handle = scenario.harness.start(scenario.run)
    scenario.clock.advance(scenario.duration_s + 1)
    trajectory = scenario.harness.trajectory(handle)
    assert isinstance(trajectory, Trajectory)
    assert trajectory.events[-1]["type"] == "result"
    assert trajectory.summary["complete"] == 1
    assert trajectory.summary["caps_hit"] == scenario.caps_hit


@pytest.mark.parametrize("recorded", RECORDED, ids=lambda recorded: recorded.name)
def test_a_recording_gives_its_golden_trajectory_and_stays_unchanged(recorded, run_spec):
    before = recorded.stream.read_bytes()
    scenario = ClaudeRuns(recorded, run_spec).completing()
    handle = scenario.harness.start(scenario.run)
    (scenario.run.task_dir / "run/hooks.jsonl").touch()
    assert to_jsonl(scenario.harness.trajectory(handle)) == recorded.golden.read_bytes()
    assert (scenario.run.task_dir / "run/harness.jsonl").read_bytes() == before
    assert recorded.stream.read_bytes() == before


def test_cancelling_a_run_that_is_over_changes_nothing(runs):
    scenario = runs.completing()
    handle = scenario.harness.start(scenario.run)
    scenario.clock.advance(scenario.duration_s + 1)
    result = scenario.harness.collect(handle)
    scenario.harness.cancel(handle)
    assert scenario.harness.status(handle) == RunStatus("exited", scenario.exit_code)
    assert scenario.harness.collect(handle) == result


def test_a_cancelled_run_is_killed_and_stays_killed(lasting_runs):
    scenario = lasting_runs.in_progress()
    handle = scenario.harness.start(scenario.run)
    assert scenario.harness.status(handle) == RunStatus("running")

    scenario.harness.cancel(handle)
    assert scenario.harness.status(handle) == RunStatus("killed")
    scenario.clock.advance(scenario.duration_s + 1)
    assert scenario.harness.status(handle) == RunStatus("killed")
    assert scenario.harness.collect(handle).exit_code is None
