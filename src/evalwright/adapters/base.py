"""The harness seam of SPEC.md#harness-adapter-contract: the protocol and the types it uses."""

import errno
import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Literal, Protocol

UNAVAILABLE = "unavailable"  # in a trajectory's lines, a value the harness doesn't expose


def open_run_file(path: Path) -> BinaryIO:
    """Open a file that the harness could have replaced, for reading. It never blocks.

    Raises ``OSError`` if it isn't a regular file, a symlink to one included.
    """

    def opener(name: str, flags: int) -> int:
        # O_NONBLOCK: opening a fifo that has no writer would wait for one.
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    file = open(path, "rb", opener=opener)
    try:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
    except BaseException:
        file.close()
        raise
    return file


@dataclass(frozen=True)
class RunSpec:
    """Everything an adapter needs for one run. It never reads labels or config."""

    task_dir: Path  # the task folder; the harness runs in task_dir / "work"
    prompt: str  # rendered class template, inputs inside an untrusted-data block
    turn_cap: int
    allowed_tools: tuple[str, ...]
    endpoint_env: Mapping[str, str]  # only the endpoint's variables, chosen by the daemon
    mcp_config: Path  # run/mcp.json, the MCP bridge config (holds only the bridge token)
    sandbox: bool  # the class needs the sandbox; set by the daemon from the class and config
    evidence_dir: Path


@dataclass(frozen=True)
class Usage:
    """What a run used. A value the harness doesn't report is ``None``, never zero."""

    cost_usd: float | None
    input_tokens: int | None
    output_tokens: int | None
    duration_ms: int | None
    num_turns: int | None
    model: str | None
    harness_version: str


@dataclass(frozen=True)
class RunResult:
    exit_code: int | None  # None when killed
    usage: Usage
    transcript: Path  # run/harness.jsonl


@dataclass(frozen=True)
class RunHandle:
    """A started run. Its files, ``run/harness.pgid`` included, are found from ``task_dir``."""

    task_dir: Path
    started_at: int  # Unix seconds


@dataclass(frozen=True)
class RunStatus:
    state: Literal["running", "exited", "killed"]
    exit_code: int | None = None  # set only when exited


@dataclass(frozen=True)
class Trajectory:
    """The lines of ``trajectory.jsonl`` as objects, in order (SPEC.md#trajectory-format)."""

    events: tuple[Mapping[str, object], ...]
    # The `trajectory` object of SPEC.md#workerfinish. A value the harness doesn't expose is None.
    summary: Mapping[str, object] = field(default_factory=dict, kw_only=True)


def to_jsonl(trajectory: Trajectory) -> bytes:
    """The bytes of ``trajectory.jsonl``."""
    text = "".join(
        json.dumps(event, separators=(",", ":"), ensure_ascii=False) + "\n"
        for event in trajectory.events
    )
    # Only a lone surrogate can't be encoded. Its backslash form is also its JSON escape.
    return text.encode("utf-8", "backslashreplace")


@dataclass(frozen=True)
class SelfTestReport:
    """What the ``selftests`` row needs from a self-test. The caller hashes ``report``."""

    passed: bool
    report: str  # one line of JSON
    cost_usd: float | None


class Harness(Protocol):
    """An agent harness behind one small contract."""

    name: str

    def start(self, run: RunSpec) -> RunHandle:
        """Start the harness and return without waiting for it."""
        ...

    def status(self, h: RunHandle) -> RunStatus:
        """Whether the run is still going, exited with a code, or was killed."""
        ...

    def collect(self, h: RunHandle) -> RunResult:
        """The exit code, usage and transcript of a run that has ended."""
        ...

    def trajectory(self, h: RunHandle) -> Trajectory:
        """The run's events. A completed run's last event is its ``result``."""
        ...

    def cancel(self, h: RunHandle, grace_s: int = 10) -> None:
        """Send TERM to the run's process group, then KILL after ``grace_s`` seconds."""
        ...

    def self_test(self, home: Path, tools: tuple[str, ...], sandbox: bool) -> SelfTestReport:
        """Check that the confinement policy for these tools holds."""
        ...

    def version(self) -> str:
        """The installed harness's version."""
        ...

    def policy_hash(self, tools: tuple[str, ...], sandbox: bool) -> str:
        """A hash of the settings and flags the harness would run with."""
        ...
