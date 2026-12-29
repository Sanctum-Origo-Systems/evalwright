"""``ReplayHarness``, which replays a recorded run. It never starts a process or calls a model."""

import hashlib
import json
import os
from pathlib import Path

from evalwright.adapters.base import (
    UNAVAILABLE,
    RunHandle,
    RunResult,
    RunSpec,
    RunStatus,
    SelfTestReport,
    Trajectory,
    open_run_file,
)
from evalwright.adapters.claude_config import _replace
from evalwright.adapters.claude_stream import (
    read_exit_code,
    read_usage,
    read_version,
    to_trajectory,
)
from evalwright.core.clock import Clock, SystemClock

_STREAM = "harness.jsonl"
_HOOKS = "hooks.jsonl"
_ARTIFACTS = "artifacts"


class ReplayHarness:
    """Replays the Claude Code run in the folder ``recording``. A replay is over once it starts.

    The folder holds ``harness.jsonl``, ``hooks.jsonl`` unless no hook fired, and ``artifacts/``
    if the run wrote any. Other regular files and folders are ignored.

    A stream doesn't hold the exit code, so that is what ``read_exit_code`` makes of it. A
    recording that was cut off counts as killed.
    """

    name = "replay"

    def __init__(self, recording: Path, *, clock: Clock | None = None) -> None:
        self._recording = recording
        self._clock = clock or SystemClock()  # only for the time in the handle

    def start(self, run: RunSpec) -> RunHandle:
        """Copy the recording into ``run/`` and ``artifacts/``, replacing files that are there.

        As for any harness, the caller has emptied ``artifacts/``. Raises ``ValueError``, with
        nothing copied, if the recording has no ``harness.jsonl``, or if it holds a symlink or
        anything else that isn't a regular file or a folder. The message names the entry.
        """
        files = _read_recording(self._recording)
        # An earlier attempt's hook lines would be read as this run's.
        (run.task_dir / "run" / _HOOKS).unlink(missing_ok=True)
        for name, data in files.items():
            folder = run.task_dir / "run" if name in (_STREAM, _HOOKS) else run.task_dir
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            _replace(path, data)
        return RunHandle(task_dir=run.task_dir, started_at=self._clock.now())

    def status(self, h: RunHandle) -> RunStatus:
        exit_code = read_exit_code(_transcript(h))
        return RunStatus("killed") if exit_code is None else RunStatus("exited", exit_code)

    def collect(self, h: RunHandle) -> RunResult:
        transcript = _transcript(h)
        return RunResult(
            exit_code=read_exit_code(transcript),
            usage=read_usage(transcript, read_version(transcript) or UNAVAILABLE),
            transcript=transcript,
        )

    def trajectory(self, h: RunHandle) -> Trajectory:
        return to_trajectory(_transcript(h), h.task_dir / "run" / _HOOKS, task_dir=h.task_dir)

    def cancel(self, h: RunHandle, grace_s: int = 10) -> None:
        """Do nothing: nothing is running."""

    def self_test(self, home: Path, tools: tuple[str, ...], sandbox: bool) -> SelfTestReport:
        """Never passes: a replay runs nothing, so it can't show that a policy holds."""
        return SelfTestReport(passed=False, report='{"reason":"REPLAY"}', cost_usd=None)

    def version(self) -> str:
        """The version of the harness that was recorded, or ``unavailable``."""
        return read_version(self._recording / _STREAM) or UNAVAILABLE

    def policy_hash(self, tools: tuple[str, ...], sandbox: bool) -> str:
        """Never the hash of a real harness, so neither one's self-test can count for the other."""
        return hashlib.sha256(json.dumps([self.name, tools, sandbox]).encode()).hexdigest()


def _transcript(h: RunHandle) -> Path:
    return h.task_dir / "run" / _STREAM


def _read_recording(recording: Path) -> dict[str, bytes]:
    """The files to copy, by their path in the recording. All are read before any is written."""
    if recording.is_symlink() or not recording.is_dir():
        raise ValueError(f"the recording is not a real folder: {recording}")
    files: dict[str, bytes] = {}
    folders = [recording]
    while folders:
        with os.scandir(folders.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                name = path.relative_to(recording).as_posix()
                if entry.is_symlink():
                    raise ValueError(f"the recording has a symlink: {name}")
                if entry.is_dir(follow_symlinks=False) and name not in (_STREAM, _HOOKS):
                    folders.append(path)
                elif not entry.is_file(follow_symlinks=False) or name == _ARTIFACTS:
                    raise ValueError(f"the recording has an entry of the wrong type: {name}")
                elif name in (_STREAM, _HOOKS) or name.startswith(f"{_ARTIFACTS}/"):
                    with open_run_file(path) as file:
                        files[name] = file.read()
    if _STREAM not in files:
        raise ValueError(f"the recording has no {_STREAM}: {recording}")
    return files
