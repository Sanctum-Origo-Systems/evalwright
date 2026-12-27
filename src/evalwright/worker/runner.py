"""Runs one attempt in a harness and reports it to the daemon with one ``worker.finish``.

The order is the one of SPEC.md#finalize. The runner token stays in this process: it goes only to
the daemon, never to a file or to the harness.
"""

import json
import os
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Protocol

from evalwright.adapters.base import Harness, RunHandle, RunSpec, Trajectory, Usage
from evalwright.adapters.claude_stream import to_jsonl
from evalwright.adapters.trajectory_counters import summarize
from evalwright.cli.launch import process_start_time
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode
from evalwright.core.types import TerminalReason
from evalwright.daemon.leases import _read_pgid_file
from evalwright.mcp.worker_server import ATTEMPT_VARIABLE, TOKEN_VARIABLE
from evalwright.worker.folders import (
    add_runner_file,
    prepare_harness_folders,
    remove_run_files,
    seal_evidence,
    snapshot_scope,
    stage_evidence,
    write_run_file,
)

_POLL_S = 1

# What an earlier attempt leaves in run/. Its group file would name the wrong process to stop, and
# the hook log is appended to.
_LEFTOVERS = ("harness.pgid", "harness.jsonl", "hooks.jsonl")


class RpcClient(Protocol):
    """Calls the daemon."""

    def call(self, method: str, params: dict[str, object]) -> dict[str, object]:
        """Call a method and return its result. Raises if the daemon refuses or can't be reached."""
        ...


GraderHook = Callable[[Path, Mapping[str, object]], Sequence[Mapping[str, object]]]
"""Takes the evidence folder and the trajectory's summary, as a grader of SPEC.md#graders does.
Returns the ``grades`` of SPEC.md#workerfinish."""


@dataclass(frozen=True)
class AttemptContext:
    """Everything the runner knows about its attempt before it starts.

    ``task_dir`` and ``evidence_dir`` are only in ``run_spec``, not here as well: two copies could
    contradict each other.
    """

    attempt_id: int
    attempt_uid: str
    n: int  # which attempt of the task it is, from 1
    home: Path  # the evalwright home, not the user's
    run_spec: RunSpec = field(repr=False)  # its endpoint_env may be private
    fixture: bool  # a fixture task: graded, and never opens a gate
    class_outputs: tuple[str, ...]  # the files the class writes to artifacts/
    policy_hash: str
    runner_token: str = field(repr=False)
    bridge_token: str = field(repr=False)
    wall_clock_s: int  # for the cap on the run's time, which isn't built yet
    lease_ttl_s: int  # for the rule on a lost lease, which isn't built yet
    heartbeat_s: int


def run_attempt(
    ctx: AttemptContext,
    harness: Harness,
    client: RpcClient,
    clock: Clock,
    wait: Callable[[float], object],
    graders: GraderHook | None = None,
) -> None:
    """Run the harness to its end, stage the evidence and send ``worker.finish``.

    If the task folder can't be made ready, the harness isn't started and the outcome is
    ``error``. Otherwise it's ``ok``: how the harness ended isn't judged here yet. An error from
    the daemon, the harness or the staging is raised, and then the lease runs out.
    """
    started_at = clock.now()
    version = harness.version()
    try:
        before = _prepare(ctx)
    except (OSError, RecursionError):  # RecursionError: folders nested too deeply
        # Nothing in the task folder is this attempt's, so none of it becomes evidence.
        _finish(
            ctx,
            client,
            clock,
            graders,
            started_at=started_at,
            usage=Usage(None, None, None, None, None, None, harness_version=version),
            trajectory=_no_trajectory(),
            scope=None,
            started=False,
        )
        return

    handle = harness.start(ctx.run_spec)
    _watch(ctx, harness, handle, client, clock, wait)
    scope = None
    if ctx.fixture:
        after = snapshot_scope(ctx.run_spec.task_dir)
        scope = {"schema": "scope.v1", "before": before, "after": after}
    usage = replace(harness.collect(handle).usage, harness_version=version)
    _finish(
        ctx,
        client,
        clock,
        graders,
        started_at=started_at,
        usage=usage,
        trajectory=harness.trajectory(handle),
        scope=scope,
        started=True,
    )


def _prepare(ctx: AttemptContext) -> dict[str, str] | None:
    """Make the task folder ready for the harness. Returns a fixture task's ``before`` snapshot."""
    task_dir = ctx.run_spec.task_dir
    remove_run_files(task_dir, _LEFTOVERS)
    prepare_harness_folders(task_dir)
    write_run_file(task_dir, "mcp.json", _mcp_config(ctx))
    return snapshot_scope(task_dir) if ctx.fixture else None


def _mcp_config(ctx: AttemptContext) -> bytes:
    """``run/mcp.json``, which has the harness start ``evalwright mcp worker`` for this attempt."""
    bridge = {
        "command": "evalwright",
        "args": ["--home", str(ctx.home), "mcp", "worker"],
        "env": {TOKEN_VARIABLE: ctx.bridge_token, ATTEMPT_VARIABLE: str(ctx.attempt_id)},
    }
    return _to_json({"mcpServers": {"evalwright": bridge}})


def _watch(
    ctx: AttemptContext,
    harness: Harness,
    handle: RunHandle,
    client: RpcClient,
    clock: Clock,
    wait: Callable[[float], object],
) -> None:
    """Send heartbeats until the harness has exited and its process group is gone."""
    pgid_file = ctx.run_spec.task_dir / "run/harness.pgid"
    group: tuple[int, int] | None = None
    next_ms = clock.monotonic_ms()
    while True:
        # The status comes first: once the harness has exited, no file means no group either.
        running = harness.status(handle).state == "running"
        group = group or _read_pgid_file(pgid_file)
        now_ms = clock.monotonic_ms()
        if group is not None and now_ms >= next_ms:
            pgid, leader_started_at = group
            heartbeat = {
                "attempt_id": ctx.attempt_id,
                "auth": {"token": ctx.runner_token},
                "harness_pgid": pgid,
                "harness_started_at": leader_started_at,
            }
            client.call("worker.heartbeat", heartbeat)
            next_ms = now_ms + 1000 * ctx.heartbeat_s
        if not running and (group is None or _group_gone(*group)):
            return
        wait(_POLL_S)


def _group_gone(pgid: int, started_at: int) -> bool:
    """Whether the harness's process group is gone. ``started_at`` is its leader's start time."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass  # it exists
    try:
        # An ID isn't reused while its group exists, so another leader means another group.
        return process_start_time(pgid) != started_at
    except (OSError, ValueError, subprocess.SubprocessError):
        return False  # the leader has exited, but its children still run


def _finish(
    ctx: AttemptContext,
    client: RpcClient,
    clock: Clock,
    graders: GraderHook | None,
    *,
    started_at: int,
    usage: Usage,
    trajectory: Trajectory,
    scope: Mapping[str, object] | None,
    started: bool,
) -> None:
    """Stage and grade the evidence, then send the attempt's one ``worker.finish``.

    ``started`` is whether the harness was. If not, the outcome is ``error``.
    """
    outcome = TerminalReason.OK if started else TerminalReason.ERROR
    task_dir = ctx.run_spec.task_dir if started else None
    evidence_dir = ctx.run_spec.evidence_dir
    run = {
        "attempt_uid": ctx.attempt_uid,
        "n": ctx.n,
        "harness_version": usage.harness_version,
        "policy_hash": ctx.policy_hash,
        "started_at": started_at,
        "ended_at": clock.now(),
        "outcome": outcome,
    }
    scores: list[object] = []
    files = {
        "run.json": _to_json(run),
        "scores.json": _to_json(scores),
        "trajectory.jsonl": to_jsonl(trajectory),
    }
    if scope is not None:
        files["scope.json"] = _to_json(scope)
    # An unsafe class output isn't copied, so no gate lists it. Failing the attempt for it, with
    # ``artifact_unsafe``, isn't built yet.
    stage_evidence(task_dir, evidence_dir, files, ctx.class_outputs)

    grades: list[Mapping[str, object]] = []
    if graders is not None:
        grades = list(graders(evidence_dir, trajectory.summary))
        add_runner_file(task_dir, evidence_dir, "grades.json", _to_json(grades))
    evidence = seal_evidence(evidence_dir)

    params: dict[str, object] = {
        "attempt_id": ctx.attempt_id,
        "idempotency_key": str(uuid.uuid4()),
        "auth": {"token": ctx.runner_token},
        "outcome": outcome,
        # SPEC.md#workerfinish: what goes with a trajectory that isn't complete.
        "error_code": None if started else ErrorCode.TRAJECTORY_INCOMPLETE.name,
        "usage": asdict(usage),
        "evidence": [asdict(entry) for entry in evidence],
        "trajectory": dict(trajectory.summary),
        "scores": scores,
    }
    if ctx.fixture or graders is not None:
        params["grades"] = grades
    if started and not ctx.fixture:
        staged = {entry.path for entry in evidence}
        params["gate"] = {"artifacts": [name for name in ctx.class_outputs if name in staged]}
    client.call("worker.finish", params)


def _no_trajectory() -> Trajectory:
    """The trajectory of a harness that was never started."""
    # The store has no source for "none", and Claude Code's is the only adapter.
    return Trajectory((), summary=summarize([], [], source="claude_stream", complete=0))


def _to_json(value: object) -> bytes:
    return (json.dumps(value, indent=2) + "\n").encode()
