"""Runs one attempt in a harness and reports it to the daemon with one ``worker.finish``.

The order is the one of SPEC.md#finalize. Nothing starts until the daemon has accepted a first
heartbeat, and a run whose lease is lost is stopped and not reported. ``run.json`` holds the
outcome, which an unsafe class output can change, so it's written after those are staged.

If the class writes a ``review.json``, it's checked before that (SPEC.md#review-output-checks). The
harness can write ``work/``, so what the check needs from there is read before the harness starts.

The runner token stays in this process: it goes only to the daemon, never to a file or to the
harness.
"""

import json
import os
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Protocol

from evalwright.adapters.base import (
    Harness,
    RunHandle,
    RunSpec,
    Trajectory,
    Usage,
    open_run_file,
    to_jsonl,
)
from evalwright.adapters.sandbox_gate import SandboxGate, SandboxState
from evalwright.adapters.trajectory_counters import summarize
from evalwright.classes.checks import (
    CheckedReview,
    EarlierReview,
    OutputCheckError,
    check_review,
    read_earlier_review,
)
from evalwright.cli.client import ClientError
from evalwright.cli.launch import process_start_time
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.patch import FilePatch, PatchError, parse_patch
from evalwright.core.types import TerminalReason
from evalwright.daemon.leases import _read_pgid_file
from evalwright.mcp.worker_server import ATTEMPT_VARIABLE, TOKEN_VARIABLE
from evalwright.worker.folders import (
    UnsafeOutputError,
    add_runner_file,
    list_snapshot,
    prepare_harness_folders,
    read_class_output,
    read_work_file,
    remove_run_files,
    seal_evidence,
    snapshot_scope,
    stage_evidence,
    write_run_file,
)

_POLL_S = 1
_RETRY_S = 5  # the wait before a call to the daemon is made again
_GRACE_S = 10  # between SIGTERM and SIGKILL when the runner ends a run
_MAX_LINE = 1024 * 1024  # bytes of the stream's first line, without its line end

# The output check that an attempt fails when its class outputs can't be read or staged safely.
_ARTIFACT_UNSAFE = "artifact_unsafe"

# The class output that is checked, and the one that is written from it.
_REVIEW_JSON = "review.json"
_REVIEW_MD = "review.md"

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
    endpoint: str  # its ID in the config
    auth_path: str  # the endpoint's ``auth``
    endpoint_sha256: str  # of its settings, as in the ``SelfTestKey`` that dispatch looked up
    policy_hash: str  # the daemon's; a harness that gives another one isn't started
    prompt_sha256: str  # of the class's prompt template, not of the prompt in ``run_spec``
    harness_version: str  # the one in the attempt's row; no other version is started
    runner_token: str = field(repr=False)
    bridge_token: str = field(repr=False)
    wall_clock_s: int  # the cap on the run's time, counted from the start of the harness
    lease_ttl_s: int  # how long the lease lasts after a heartbeat
    heartbeat_s: int
    # What a fixture task is graded with. The harness must never learn either path: the folder
    # holds the answer key.
    fixture_dir: Path | None = None
    graders_file: Path | None = None
    recording: Path | None = None  # the folder of the recorded run to replay, instead of a new one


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
    ``cancelled``. If the harness's version or policy hash isn't the context's, or the task folder
    can't be made ready, the harness isn't started either and the outcome is ``error``, for the
    version and the hash with ``SELFTEST_REQUIRED``. For a class with a review, the folder isn't
    ready either if the diff, ``meta.json`` or ``earlier_review.json`` in ``work/`` can't be read.
    Otherwise ``_classify`` judges how the run ended. A run is stopped first if the task is
    cancelled, if ``run_spec`` asks for the sandbox and it isn't confirmed, or if the run isn't over
    at the wall-clock cap. An ``ok`` run becomes an ``error`` if its review fails the check or its
    class outputs can't be staged safely.

    If the sandbox isn't confirmed, a heartbeat tells the daemon before the harness is stopped. Then
    the daemon knows it even if this process ends before the finish.

    If the lease is lost while the harness runs, the harness is stopped, and there is no evidence
    and no finish. An error or an interrupt while the harness runs stops the harness as well, even
    if more interrupts follow, and is then raised. If the sandbox wasn't confirmed and the
    harness's ``collect`` or ``trajectory`` fails, the finish has an empty usage and trajectory.
    Any other error from the daemon or the harness is raised, and so is one that leaves no valid
    evidence to send. The process then ends, and so the daemon ends the attempt.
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
            usage=_no_usage(version),
            trajectory=_no_trajectory(),
            scope=None,
            outcome=outcome,
            error_code=error_code,
            review=None,
            started=False,
        )

    if cancelled:
        finish_unstarted(TerminalReason.CANCELLED, None)
        return
    # The daemon keeps the code that it was started with, but this process has the installed code,
    # which may give another policy. An update between these readings and the start below still
    # goes unnoticed. That time is short.
    policy_hash = harness.policy_hash(ctx.run_spec.allowed_tools, ctx.run_spec.sandbox)
    if version != ctx.harness_version or policy_hash != ctx.policy_hash:
        finish_unstarted(TerminalReason.ERROR, ErrorCode.SELFTEST_REQUIRED.name)
        return
    try:
        before, source = _prepare(ctx)
    except (OSError, RecursionError, _SourceError):  # RecursionError: folders nested too deeply
        finish_unstarted(TerminalReason.ERROR, ErrorCode.TRAJECTORY_INCOMPLETE.name)
        return

    cap_ms = clock.monotonic_ms() + 1000 * ctx.wall_clock_s
    handle = harness.start(ctx.run_spec)
    try:
        end = _watch(ctx, harness, handle, daemon, clock, wait, cap_ms)
        if end.lease_lost:
            harness.cancel(handle)
            return
    except BaseException:  # an interrupt too: nobody else would stop the harness
        _stop(harness, handle)
        raise
    scope = None
    if ctx.fixture:
        after = snapshot_scope(ctx.run_spec.task_dir)
        scope = {"schema": "scope.v1", "before": before, "after": after}
    try:
        result = harness.collect(handle)
        exit_code, usage = result.exit_code, replace(result.usage, harness_version=version)
        trajectory = harness.trajectory(handle)
    except Exception:  # not logged: its text may quote the stream
        if not end.sandbox_off:
            raise
        # Without its sandbox, the harness can have replaced the files that these are read from.
        exit_code, usage, trajectory = None, _no_usage(version), _no_trajectory()
    provider_error = getattr(trajectory, "provider_error", None)  # not every adapter gives one
    trajectory = _sendable(trajectory, timed_out=end.timed_out)
    outcome, error_code = _classify(end, trajectory.summary, exit_code, provider_error)
    review = None
    if source is not None and outcome is TerminalReason.OK:
        try:
            review = _check_review(ctx, source)
        except OutputCheckError as error:
            outcome, error_code = TerminalReason.ERROR, error.check
    _finish(
        ctx,
        daemon,
        clock,
        graders,
        started_at=started_at,
        usage=usage,
        trajectory=trajectory,
        scope=scope,
        outcome=outcome,
        error_code=error_code,
        review=review,
        started=True,
    )


def _stop(harness: Harness, handle: RunHandle) -> None:
    """Stop the harness, even if that is interrupted.

    An interrupted ``cancel`` may not have sent SIGKILL yet, so it's called again without a grace
    period. If ``cancel`` fails by itself, the daemon stops what is left after this process ends.
    """
    grace: dict[str, int] = {}
    while True:
        try:
            harness.cancel(handle, **grace)
            return
        except Exception:
            return
        except BaseException:
            grace = {"grace_s": 0}


@dataclass
class _End:
    """Why the runner stopped watching a run. With nothing set, it ended without being stopped."""

    lease_lost: bool = False  # it may still go on; in every other case it's over
    cancelled: bool = False
    sandbox_off: bool = False
    timed_out: bool = False  # it was stopped at the wall-clock cap


class _Sandbox:
    """Whether the sandbox of a run is on, as the first line of the run's stream says.

    Only ``look`` calls the gate, so all calls come from the thread that watches the run.
    """

    def __init__(self, stream: Path, clock: Clock) -> None:
        self.off = False  # also set when it can't be found out
        self._stream = stream
        self._gate = SandboxGate(clock, self._turn_off)

    def look(self, *, running: bool) -> None:
        """Look at the stream, unless the answer is known. ``running`` was read before this."""
        try:
            if self.off or self._gate.state is SandboxState.PASSED:
                return
            line = self._first_line()
            if line is None:
                self._gate.poll()
            else:
                self._gate.feed(line)
            if not running:
                self._gate.close()
        except Exception:  # not logged: its text may quote the stream
            self.off = True

    def _turn_off(self) -> None:
        # Only a flag: an error while the harness is stopped must not come out of the gate.
        self.off = True

    def _first_line(self) -> bytes | None:
        """The first line of the stream, or None while it isn't whole.

        Raises ``ValueError`` if it's too long, and ``OSError`` if the stream isn't a regular
        file or can't be read.
        """
        try:
            with open_run_file(self._stream) as stream:
                line = stream.readline(_MAX_LINE + 1)
        except FileNotFoundError:
            return None
        if line.endswith(b"\n"):
            return line
        if len(line) > _MAX_LINE:
            raise ValueError("the first line of the stream is too long")
        return None


def _sendable(trajectory: Trajectory, *, timed_out: bool) -> Trajectory:
    """The trajectory with the summary that ``worker.finish`` and the graders get."""
    # The daemon refuses a finish without a schema or a source, which a summary may not have.
    summary = {"schema": 1, "source": "claude_stream", "complete": 0, **trajectory.summary}
    if timed_out:
        summary["caps_hit"] = "wall_clock"
    return Trajectory(trajectory.events, summary=summary)


def _classify(
    end: _End,
    summary: Mapping[str, object],
    exit_code: int | None,
    provider_error: str | None,
) -> tuple[TerminalReason, str | None]:
    """The outcome and ``error_code`` of a run that is over, before its evidence is staged.

    A run that had no confirmed sandbox, was cancelled or timed out is judged by that alone, even
    if its trajectory is incomplete. ``SANDBOX_OFF`` comes first: it was found before the cancel,
    and the daemon has to record it. A cancelled task stays cancelled all the same.

    ``provider_error`` is the code of an error that has no other, unless the harness was killed.
    """
    if end.sandbox_off:
        return TerminalReason.ERROR, ErrorCode.SANDBOX_OFF.name
    if end.cancelled:
        return TerminalReason.CANCELLED, None
    if end.timed_out:
        return TerminalReason.TIMEOUT, None
    complete = summary["complete"]
    if type(complete) is not int or complete != 1:  # as the daemon reads it: True isn't 1
        return TerminalReason.ERROR, ErrorCode.TRAJECTORY_INCOMPLETE.name
    if summary.get("caps_hit") is not None or exit_code != 0:  # None: it was killed
        return TerminalReason.ERROR, None if exit_code is None else provider_error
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

    def heartbeat(self, **report: int) -> dict[str, object]:
        """Send one ``worker.heartbeat``, with what there is to report about the harness."""
        # The daemon extends the lease before its reply arrives, so the time is the one before.
        sent_ms = self._clock.monotonic_ms()
        result = self._client.call("worker.heartbeat", {**self._attempt, **report})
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


class _SourceError(Exception):
    """A file that preflight left for the check can't be parsed. It holds nothing of the file."""


@dataclass(frozen=True)
class _Source:
    """What a review is checked against and shown with, as it was before the harness started."""

    patch: tuple[FilePatch, ...]
    meta: Mapping[str, object]
    earlier: EarlierReview
    files: frozenset[str]  # the snapshot's


def _prepare(ctx: AttemptContext) -> tuple[dict[str, str] | None, _Source | None]:
    """Make the task folder ready for the harness.

    Returns a fixture task's ``before`` snapshot, and the source if the class writes a review.
    """
    task_dir = ctx.run_spec.task_dir
    remove_run_files(task_dir, _LEFTOVERS)
    prepare_harness_folders(task_dir)
    source = _read_source(task_dir) if _REVIEW_JSON in ctx.class_outputs else None
    write_run_file(task_dir, "mcp.json", _mcp_config(ctx))
    return snapshot_scope(task_dir) if ctx.fixture else None, source


def _read_source(task_dir: Path) -> _Source:
    """Read the diff, ``meta.json`` and ``earlier_review.json``, and list the snapshot's files.

    Raises ``OSError`` or ``_SourceError`` if it can't.
    """
    diff = read_work_file(task_dir, "diff.patch")
    raw_meta = read_work_file(task_dir, "meta.json")
    earlier = read_earlier_review(read_work_file(task_dir, "earlier_review.json"))
    try:
        patch, meta = parse_patch(diff), json.loads(raw_meta.decode("utf-8"))
    except (PatchError, ValueError, RecursionError):  # RecursionError: nested too deeply
        raise _SourceError from None
    # check_review() needs these, and without them it would fail only after the run.
    if not isinstance(meta, dict) or not all(
        isinstance(meta.get(key), str) for key in ("source", "base", "head")
    ):
        raise _SourceError
    if earlier is None:
        raise _SourceError
    return _Source(patch, meta, earlier, list_snapshot(task_dir))


def _check_review(ctx: AttemptContext, source: _Source) -> CheckedReview:
    """Check the review that the harness left. Raises ``OutputCheckError`` if it fails."""
    task_dir = ctx.run_spec.task_dir
    try:
        raw = read_class_output(task_dir, _REVIEW_JSON)
    except (UnsafeOutputError, OSError):  # OSError: a lease on the file causes one, for example
        raise OutputCheckError(_ARTIFACT_UNSAFE) from None
    # Not Path.home(): it raises if the user has no home, and the review would be lost.
    homes = (os.path.expanduser("~"), str(ctx.home))
    return check_review(
        raw,
        source.patch,
        source.meta,
        files=source.files,
        # The harness sees the real path of its folder, which a symlink makes differ from ours.
        # Not that of work/files itself: the harness may have replaced it.
        snapshot=f"{os.path.realpath(task_dir)}/work/files/",
        private=(*homes, *map(os.path.realpath, homes)),
        earlier=source.earlier,
    )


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

    The harness is cancelled once, and then waited for, if a heartbeat says that the task is
    cancelled, if the sandbox isn't confirmed, or if the run isn't over at ``cap_ms``, on the
    monotonic clock. No heartbeat follows the one that says the task is cancelled. Returns as
    soon as the lease is lost.

    If the sandbox isn't confirmed, one more heartbeat says so before the cancel. It isn't sent
    again if it gets no reply, because the harness mustn't run on until there is one.
    """
    run_dir = ctx.run_spec.task_dir / "run"
    sandbox = _Sandbox(run_dir / "harness.jsonl", clock) if ctx.run_spec.sandbox else None
    group: tuple[int, int] | None = None
    named: dict[str, int] = {}  # the group, as a heartbeat names it
    next_ms = clock.monotonic_ms()
    end = _End()
    stopped = False
    while True:
        # Read before the status: a harness that still runs then was running at this time.
        now_ms = clock.monotonic_ms()
        # The status comes before the files: once the harness has exited, no group file means no
        # group, and the stream gets no more lines.
        running = harness.status(handle).state == "running"
        group = group or _read_pgid_file(run_dir / "harness.pgid")
        if group is not None:
            named = {"harness_pgid": group[0], "harness_started_at": group[1]}
        due = now_ms >= next_ms and not end.cancelled
        if named and due and not daemon.lease_ran_out():
            try:
                result = daemon.heartbeat(**named)
                end.cancelled = result.get("cancelled") is True
            except ClientError:
                pass  # no reply: the run goes on until the lease has run out
            except EvalwrightError as error:
                if error.code in _LOST_CODES:
                    return _End(lease_lost=True)
                raise
            next_ms = now_ms + 1000 * ctx.heartbeat_s
        if daemon.lease_ran_out():
            return _End(lease_lost=True)
        # A cancelled run may have no first line.
        if sandbox is not None and not end.cancelled and not end.sandbox_off:
            sandbox.look(running=running)
            if sandbox.off:
                end.sandbox_off = True
                try:
                    result = daemon.heartbeat(**named, sandbox_off=True)
                    end.cancelled = result.get("cancelled") is True
                except ClientError:
                    pass  # no reply: the finish says it too
                except EvalwrightError as error:
                    if error.code in _LOST_CODES:
                        return _End(lease_lost=True)
                    # Not raised: without a finish, this would count as a lost worker.
        over = not running and (group is None or _group_gone(*group))
        if not stopped:
            stopped = end.cancelled or end.sandbox_off
            if not stopped and not over and now_ms >= cap_ms:
                stopped = end.timed_out = True
            if stopped:
                harness.cancel(handle, grace_s=_GRACE_S)
                continue
        if over:
            return end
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
    review: CheckedReview | None,
    started: bool,
) -> None:
    """Stage and grade the evidence, then send the attempt's one ``worker.finish``.

    The files of a checked ``review`` are staged as the runner's own, in place of the harness's.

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
    checked: dict[str, bytes] = {}
    if review is not None:
        scores = [
            {"name": "comments", "value": review.comments},
            {"name": "anchors_dropped", "value": review.anchors_dropped},
        ]
        checked = {_REVIEW_JSON: review.review_json, _REVIEW_MD: review.review_md}
    files = {
        "scores.json": _to_json(scores),
        "trajectory.jsonl": to_jsonl(trajectory),
        **checked,
    }
    if scope is not None:
        files["scope.json"] = _to_json(scope)
    outputs = [name for name in ctx.class_outputs if name not in checked]
    try:
        safe = not stage_evidence(task_dir, evidence_dir, files, outputs).unsafe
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
        "prompt_sha256": ctx.prompt_sha256,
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


def _no_usage(harness_version: str) -> Usage:
    """The usage of a run that reported none."""
    return Usage(None, None, None, None, None, None, harness_version=harness_version)


def _no_trajectory() -> Trajectory:
    """The trajectory of a harness that was never started, or whose stream can't be read."""
    # The store has no source for "none", and Claude Code's is the only adapter.
    return Trajectory((), summary=summarize([], [], source="claude_stream", complete=0))


def _to_json(value: object) -> bytes:
    return (json.dumps(value, indent=2) + "\n").encode()
