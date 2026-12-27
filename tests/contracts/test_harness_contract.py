"""The contract every ``Harness`` keeps. A new adapter joins by adding a line to FACTORIES.

A factory takes a ``RunSpec`` and returns an object with the methods of ``Runs``.
"""

from dataclasses import dataclass
from typing import Protocol

import pytest

from evalwright.adapters.base import (
    Harness,
    RunSpec,
    RunStatus,
    SelfTestReport,
    Trajectory,
    Usage,
)
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.core.clock import FakeClock


@dataclass(frozen=True)
class Scenario:
    """A harness ready to start ``run``, and what that run should give."""

    harness: Harness
    run: RunSpec
    clock: FakeClock
    duration_s: int  # the run is over once the clock has advanced this far
    lines: tuple[str, ...]
    usage: Usage


class Runs(Protocol):
    def completing(self, *, reports_usage: bool = True) -> Scenario:
        """A run that exits 0. Without ``reports_usage`` it reports only the harness version."""
        ...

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


FACTORIES = [
    pytest.param(FakeRuns, id="FakeHarness"),
]


@pytest.fixture(params=FACTORIES)
def runs(request: pytest.FixtureRequest, run_spec: RunSpec) -> Runs:
    return request.param(run_spec)


def test_a_completed_run_exits_0_and_is_collected(runs):
    scenario = runs.completing()
    handle = scenario.harness.start(scenario.run)
    scenario.clock.advance(scenario.duration_s + 1)
    assert scenario.harness.status(handle) == RunStatus("exited", 0)

    result = scenario.harness.collect(handle)
    assert result.exit_code == 0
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
    assert trajectory.summary["caps_hit"] is None


def test_a_cancelled_run_is_killed_and_stays_killed(runs):
    scenario = runs.in_progress()
    handle = scenario.harness.start(scenario.run)
    assert scenario.harness.status(handle) == RunStatus("running")

    scenario.harness.cancel(handle)
    assert scenario.harness.status(handle) == RunStatus("killed")
    scenario.clock.advance(scenario.duration_s + 1)
    assert scenario.harness.status(handle) == RunStatus("killed")
    assert scenario.harness.collect(handle).exit_code is None
