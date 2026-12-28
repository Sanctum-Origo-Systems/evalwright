"""Runs one attempt in a harness and reports it to the daemon with one ``worker.finish``.

The order is the one of SPEC.md#finalize. Nothing starts until the daemon has accepted a first
heartbeat, and a run whose lease is lost is stopped and not reported. ``run.json`` holds the
outcome, which an unsafe class output can change, so it's written after those are staged.

The runner token stays in this process: it goes only to the daemon, never to a file or to the
harness.
"""

import json
import os
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from enum import Enum, auto
from pathlib import Path
from typing import Protocol

from evalwright.adapters.base import Harness, RunHandle, RunSpec, Trajectory, Usage, to_jsonl
from evalwright.adapters.trajectory_counters import summarize
from evalwright.cli.client import ClientError
from evalwright.cli.launch import process_start_time
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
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
_RETRY_S = 5  # the wait before a call to the daemon is made again
_GRACE_S = 10  # between SIGTERM and SIGKILL at the wall-clock cap

# The output check that an attempt fails when its class outputs can't be staged safely.
_ARTIFACT_UNSAFE = "artifact_unsafe"

# Once the daemon has accepted a heartbeat, both mean that the attempt is no longer this runner's.
_LOST_CODES = frozenset({ErrorCode.LEASE_LOST, ErrorCode.BAD_TOKEN})

# What an earlier attempt leaves in run/. Its group file would name the wrong process to stop, and
# the hook log is appended to.
_LEFTOVERS = ("harness.pgid", "harness.jsonl", "hooks.jsonl")


class RpcClient(Protocol):
    """Calls the daemon."""

    def call(self, method: str, params: dict[str, object]) -> dict[str, object]:
        """Call a method and return its result.

        Every call has a time limit. Raises ``EvalwrightError`` with the daemon's error code if
        the daemon refuses, and ``ClientError`` if there is no reply, a timeout included.
        """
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
    wall_clock_s: int  # the cap on the run's time, counted from the start of the harness
    lease_ttl_s: int  # how long the lease lasts after a heartbeat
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

    Neither the harness nor the task folder is touched before the daemon has accepted a first
    heartbeat. If it accepts none, its error is raised.

    If the task has been cancelled by then, the harness isn't started and the outcome is
    ``cancelled``. If the task folder can't be made ready, the harness isn't started either and
    the outcome is ``error``. Otherwise ``_classify`` judges how the run ended. A run that isn't
    over at the wall-clock cap is stopped first. An ``ok`` run becomes an ``error`` if its class
    outputs can't be staged safely.

    If the lease is lost while the harness runs, the harness is stopped, and there is no evidence
    and no finish. An error or an interrupt while the harness runs stops the harness as well, and
    is then raised. Any other error from the daemon or the harness is raised, and so is one that
    leaves no valid evidence to send. Then the lease runs out.
    """
    started_at = clock.now()
    daemon = _Daemon(ctx, client, clock, wait)
    cancelled = _first_heartbeat(daemon, wait).get("cancelled") is True
    version = harness.version()

    def finish_unstarted(outcome: TerminalReason, error_code: str | None) -> None:
        # Nothing in the task folder is this attempt's, so none of it becomes evidence.
        _finish(
            ctx,
            daemon,
            clock,
            graders,
            started_at=started_at,
            usage=Usage(None, None, None, None, None, None, harness_version=version),
            trajectory=_no_trajectory(),
            scope=None,
            outcome=outcome,
            error_code=error_code,
            started=False,
        )

    if cancelled:
        finish_unstarted(TerminalReason.CANCELLED, None)
        return
    try:
        before = _prepare(ctx)
    except (OSError, RecursionError):  # RecursionError: folders nested too deeply
        finish_unstarted(TerminalReason.ERROR, ErrorCode.TRAJECTORY_INCOMPLETE.name)
        return

    cap_ms = clock.monotonic_ms() + 1000 * ctx.wall_clock_s
    handle = harness.start(ctx.run_spec)
    try:
        end = _watch(ctx, harness, handle, daemon, clock, wait, cap_ms)
        if end is _End.LEASE_LOST:
            harness.cancel(handle)
            return
    except BaseException:  # an interrupt too: nobody else would stop the harness
        harness.cancel(handle)
        raise
    scope = None
    if ctx.fixture:
        after = snapshot_scope(ctx.run_spec.task_dir)
        scope = {"schema": "scope.v1", "before": before, "after": after}
    result = harness.collect(handle)
    trajectory = _sendable(harness.trajectory(handle), timed_out=end is _End.TIMED_OUT)
    outcome, error_code = _classify(end, trajectory.summary, result.exit_code)
    _finish(
        ctx,
        daemon,
        clock,
        graders,
        started_at=started_at,
        usage=replace(result.usage, harness_version=version),
        trajectory=trajectory,
        scope=scope,
        outcome=outcome,
        error_code=error_code,
        started=True,
    )


class _End(Enum):
    """Why the runner stopped watching a run."""

    OVER = auto()  # it ended without being stopped
    TIMED_OUT = auto()  # it was stopped at the wall-clock cap, and is over
    LEASE_LOST = auto()  # it may still go on


def _sendable(trajectory: Trajectory, *, timed_out: bool) -> Trajectory:
    """The trajectory with the summary that ``worker.finish`` and the graders get."""
    # The daemon refuses a finish without a schema or a source, which a summary may not have.
    summary = {"schema": 1, "source": "claude_stream", "complete": 0, **trajectory.summary}
    if timed_out:
        summary["caps_hit"] = "wall_clock"
    return Trajectory(trajectory.events, summary=summary)


def _classify(
    end: _End, summary: Mapping[str, object], exit_code: int | None
) -> tuple[TerminalReason, str | None]:
    """The outcome and ``error_code`` of a run that is over, before its evidence is staged.

    A timed-out run stays ``timeout`` even if its trajectory is incomplete.
    """
    if end is _End.TIMED_OUT:
        return TerminalReason.TIMEOUT, None
    complete = summary["complete"]
    if type(complete) is not int or complete != 1:  # as the daemon reads it: True isn't 1
        return TerminalReason.ERROR, ErrorCode.TRAJECTORY_INCOMPLETE.name
    if summary.get("caps_hit") is not None or exit_code != 0:  # None: it was killed
        return TerminalReason.ERROR, None
    return TerminalReason.OK, None


class _Daemon:
    """The attempt's calls to the daemon, and how long ago it last accepted a heartbeat."""

    def __init__(
        self,
        ctx: AttemptContext,
        client: RpcClient,
        clock: Clock,
        wait: Callable[[float], object],
    ) -> None:
        self._attempt = {"attempt_id": ctx.attempt_id, "auth": {"token": ctx.runner_token}}
        self._ttl_ms = 1000 * ctx.lease_ttl_s
        self._client = client
        self._clock = clock
        self._wait = wait
        self._accepted_ms = clock.monotonic_ms()  # the start, until a heartbeat is accepted

    def lease_ran_out(self) -> bool:
        """Whether the last accepted heartbeat is longer ago than the lease lasts."""
        return self._clock.monotonic_ms() - self._accepted_ms > self._ttl_ms

    def heartbeat(self, **group: int) -> dict[str, object]:
        """Send one ``worker.heartbeat``, with the harness's process group once there is one."""
        # The daemon extends the lease before its reply arrives, so the time is the one before.
        sent_ms = self._clock.monotonic_ms()
        result = self._client.call("worker.heartbeat", {**self._attempt, **group})
        self._accepted_ms = sent_ms
        return result

    def finish(self, params: Mapping[str, object]) -> dict[str, object]:
        """Send one ``worker.finish``."""
        return self._client.call("worker.finish", {**self._attempt, **params})

    def until_reply(self, call: Callable[[], dict[str, object]]) -> dict[str, object]:
        """Make a call, and make it again while it gets no reply and the lease hasn't run out.

        Raises the last ``ClientError`` once it has. The first call is always made.
        """
        while True:
            try:
                return call()
            except ClientError:
                if not self.lease_ran_out():
                    self._wait(_RETRY_S)
                if self.lease_ran_out():
                    raise


def _first_heartbeat(daemon: _Daemon, wait: Callable[[float], object]) -> dict[str, object]:
    """Have the daemon accept a heartbeat before anything starts, and return its result.

    The daemon commits the token just after it starts the runner, so the first ``BAD_TOKEN`` may
    only mean that the runner was faster. A second one is raised.
    """
    try:
        return daemon.until_reply(daemon.heartbeat)
    except EvalwrightError as error:
        if error.code is not ErrorCode.BAD_TOKEN:
            raise
    wait(_RETRY_S)
    return daemon.until_reply(daemon.heartbeat)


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
    daemon: _Daemon,
    clock: Clock,
    wait: Callable[[float], object],
    cap_ms: int,
) -> _End:
    """Send heartbeats until the harness has exited and its process group is gone.

    If that isn't so at ``cap_ms``, on the monotonic clock, the harness is cancelled once and
    then waited for. Returns as soon as the lease is lost.
    """
    pgid_file = ctx.run_spec.task_dir / "run/harness.pgid"
    group: tuple[int, int] | None = None
    next_ms = clock.monotonic_ms()
    timed_out = False
    while True:
        # Read before the status: a harness that still runs then was running at this time.
        now_ms = clock.monotonic_ms()
        # The status comes before the file: once the harness has exited, no file means no group.
        running = harness.status(handle).state == "running"
        group = group or _read_pgid_file(pgid_file)
        if group is not None and now_ms >= next_ms and not daemon.lease_ran_out():
            pgid, leader_started_at = group
            try:
                daemon.heartbeat(harness_pgid=pgid, harness_started_at=leader_started_at)
            except ClientError:
                pass  # no reply: the run goes on until the lease has run out
            except EvalwrightError as error:
                if error.code in _LOST_CODES:
                    return _End.LEASE_LOST
                raise
            next_ms = now_ms + 1000 * ctx.heartbeat_s
        if daemon.lease_ran_out():
            return _End.LEASE_LOST
        if not running and (group is None or _group_gone(*group)):
            return _End.TIMED_OUT if timed_out else _End.OVER
        if now_ms >= cap_ms and not timed_out:
            timed_out = True
            harness.cancel(handle, grace_s=_GRACE_S)
        else:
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
    daemon: _Daemon,
    clock: Clock,
    graders: GraderHook | None,
    *,
    started_at: int,
    usage: Usage,
    trajectory: Trajectory,
    scope: Mapping[str, object] | None,
    outcome: TerminalReason,
    error_code: str | None,
    started: bool,
) -> None:
    """Stage and grade the evidence, then send the attempt's one ``worker.finish``.

    ``started`` is whether the harness was. An ``ok`` becomes an ``error`` if the class outputs
    can't be staged safely; any other ``outcome`` and its ``error_code`` are kept. Raises
    ``OSError``, and sends nothing, if the evidence folder isn't this attempt's or if the evidence
    in it isn't valid.

    Without a reply the same finish is sent again, which is safe: the daemon records an
    ``idempotency_key`` once. If the lease is lost, it's dropped.
    """
    task_dir = ctx.run_spec.task_dir if started else None
    evidence_dir = ctx.run_spec.evidence_dir
    ended_at = clock.now()
    scores: list[object] = []
    files = {
        "scores.json": _to_json(scores),
        "trajectory.jsonl": to_jsonl(trajectory),
    }
    if scope is not None:
        files["scope.json"] = _to_json(scope)
    try:
        safe = not stage_evidence(task_dir, evidence_dir, files, ctx.class_outputs).unsafe
    except OSError as error:
        if isinstance(error, FileExistsError) and str(error.filename) == str(evidence_dir):
            raise  # the folder isn't this attempt's, so nothing may be written there
        safe = False  # the harness can cause one, and it may leave a cut-off class output
    if outcome is TerminalReason.OK and not safe:
        outcome, error_code = TerminalReason.ERROR, _ARTIFACT_UNSAFE
    run = {
        "attempt_uid": ctx.attempt_uid,
        "n": ctx.n,
        "harness_version": usage.harness_version,
        "policy_hash": ctx.policy_hash,
        "started_at": started_at,
        "ended_at": ended_at,
        "outcome": outcome,
    }
    _add_file(task_dir, evidence_dir, "run.json", _to_json(run))

    grades: list[Mapping[str, object]] = []
    if graders is not None:
        grades = list(graders(evidence_dir, trajectory.summary))
        _add_file(task_dir, evidence_dir, "grades.json", _to_json(grades))
    evidence = seal_evidence(evidence_dir)

    params: dict[str, object] = {
        "idempotency_key": str(uuid.uuid4()),
        "outcome": outcome,
        "error_code": error_code,
        "usage": asdict(usage),
        "evidence": [asdict(entry) for entry in evidence],
        "trajectory": dict(trajectory.summary),
        "scores": scores,
    }
    if ctx.fixture or graders is not None:
        params["grades"] = grades
    if outcome is TerminalReason.OK and not ctx.fixture:
        staged = {entry.path for entry in evidence}
        params["gate"] = {"artifacts": [name for name in ctx.class_outputs if name in staged]}
    try:
        daemon.until_reply(lambda: daemon.finish(params))
    except EvalwrightError as error:
        if error.code not in _LOST_CODES:
            raise


def _add_file(task_dir: Path | None, evidence_dir: Path, name: str, data: bytes) -> None:
    """Add a runner file to the evidence. Raises ``OSError`` unless exactly ``data`` is there.

    The copy in ``artifacts/`` is only for reading, and the harness can make it fail.
    """
    try:
        add_runner_file(task_dir, evidence_dir, name, data)
    except OSError as error:
        try:
            written = (evidence_dir / name).read_bytes()
        except OSError:
            raise error from None
        if written != data:
            raise


def _no_trajectory() -> Trajectory:
    """The trajectory of a harness that was never started."""
    # The store has no source for "none", and Claude Code's is the only adapter.
    return Trajectory((), summary=summarize([], [], source="claude_stream", complete=0))


def _to_json(value: object) -> bytes:
    return (json.dumps(value, indent=2) + "\n").encode()
