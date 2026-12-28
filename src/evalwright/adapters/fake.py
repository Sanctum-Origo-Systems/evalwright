"""A scripted harness for tests. It writes files but never starts a process."""

import hashlib
import json
from collections.abc import Callable, Mapping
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
    """What a run of a ``FakeHarness`` does."""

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

    Every run plays ``script``, unless there is a ``per_run``: ``start`` calls that with the
    ``RunSpec`` and plays what it returns. ``script`` still answers what isn't about one run.

    ``runs`` holds the ``RunSpec`` of each ``start`` call, in order, and ``cancels`` the handle
    and ``grace_s`` of each ``cancel`` call.
    """

    name = "fake"

    def __init__(
        self, script: FakeScript, per_run: Callable[[RunSpec], FakeScript] | None = None
    ) -> None:
        self.runs: list[RunSpec] = []
        self.cancels: list[tuple[RunHandle, int]] = []
        self._script = script
        self._per_run = per_run
        self._scripts: dict[RunHandle, FakeScript] = {}
        self._started_ms: dict[RunHandle, int] = {}
        self._killed: set[RunHandle] = set()

    def start(self, run: RunSpec) -> RunHandle:
        """Write the transcript and the artifacts, all of them at once."""
        self.runs.append(run)
        script = self._script if self._per_run is None else self._per_run(run)
        _write(_transcript(run.task_dir), "".join(f"{line}\n" for line in script.lines))
        for path, content in script.artifacts.items():
            _write(run.evidence_dir / path, content)
        handle = RunHandle(task_dir=run.task_dir, started_at=script.clock.now())
        self._scripts[handle] = script
        self._started_ms[handle] = script.clock.monotonic_ms()
        # A run restarted within the same second has an equal handle.
        self._killed.discard(handle)
        return handle

    def status(self, h: RunHandle) -> RunStatus:
        if h in self._killed:
            return RunStatus("killed")
        script = self._scripts[h]
        elapsed_ms = script.clock.monotonic_ms() - self._started_ms[h]
        if elapsed_ms < script.duration_s * 1000:
            return RunStatus("running")
        return RunStatus("exited", script.exit_code)

    def collect(self, h: RunHandle) -> RunResult:
        return RunResult(
            exit_code=self.status(h).exit_code,
            usage=self._scripts[h].usage,
            transcript=_transcript(h.task_dir),
        )

    def trajectory(self, h: RunHandle) -> Trajectory:
        return self._scripts[h].trajectory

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
