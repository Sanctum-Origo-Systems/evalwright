"""A scripted harness for tests. It writes files but never starts a process."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from evalwright.adapters.base import (
    RunHandle,
    RunResult,
    RunSpec,
    RunStatus,
    SelfTestReport,
    Trajectory,
    Usage,
)
from evalwright.core.clock import Clock


@dataclass(frozen=True)
class FakeScript:
    """What every run of a ``FakeHarness`` does."""

    clock: Clock
    duration_s: int  # how long the run stays in progress; 0 means it exits at once
    exit_code: int
    lines: tuple[str, ...]  # of run/harness.jsonl, without line ends
    artifacts: Mapping[str, str]  # path relative to the evidence folder -> content
    usage: Usage
    trajectory: Trajectory
    self_test: SelfTestReport


class FakeHarness:
    """Plays a ``FakeScript``. Only the script's clock moves a run forward.

    ``cancels`` holds the handle and ``grace_s`` of each ``cancel`` call, in order.
    """

    name = "fake"

    def __init__(self, script: FakeScript) -> None:
        self.cancels: list[tuple[RunHandle, int]] = []
        self._script = script
        self._started_ms: dict[RunHandle, int] = {}
        self._killed: set[RunHandle] = set()

    def start(self, run: RunSpec) -> RunHandle:
        """Write the transcript and the artifacts, all of them at once."""
        _write(_transcript(run.task_dir), "".join(f"{line}\n" for line in self._script.lines))
        for path, content in self._script.artifacts.items():
            _write(run.evidence_dir / path, content)
        handle = RunHandle(task_dir=run.task_dir, started_at=self._script.clock.now())
        self._started_ms[handle] = self._script.clock.monotonic_ms()
        # A run restarted within the same second has an equal handle.
        self._killed.discard(handle)
        return handle

    def status(self, h: RunHandle) -> RunStatus:
        if h in self._killed:
            return RunStatus("killed")
        elapsed_ms = self._script.clock.monotonic_ms() - self._started_ms[h]
        if elapsed_ms < self._script.duration_s * 1000:
            return RunStatus("running")
        return RunStatus("exited", self._script.exit_code)

    def collect(self, h: RunHandle) -> RunResult:
        return RunResult(
            exit_code=self.status(h).exit_code,
            usage=self._script.usage,
            transcript=_transcript(h.task_dir),
        )

    def trajectory(self, h: RunHandle) -> Trajectory:
        return self._script.trajectory

    def cancel(self, h: RunHandle, grace_s: int = 10) -> None:
        """Record the call, and kill the run if it's still in progress."""
        self.cancels.append((h, grace_s))
        if self.status(h).state == "running":
            self._killed.add(h)

    def self_test(self, home: Path, tools: tuple[str, ...], sandbox: bool) -> SelfTestReport:
        return self._script.self_test

    def version(self) -> str:
        return self._script.usage.harness_version

    def policy_hash(self, tools: tuple[str, ...], sandbox: bool) -> str:
        return hashlib.sha256(json.dumps([tools, sandbox]).encode()).hexdigest()


def _transcript(task_dir: Path) -> Path:
    return task_dir / "run/harness.jsonl"


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
