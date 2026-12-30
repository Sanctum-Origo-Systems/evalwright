"""What a ``worker.finish`` does to its attempt and task, decided without side effects.

These are the rules of SPEC.md#task-lifecycle and step 4 of ``finalize()`` in SPEC.md#finalize.
The commit step writes what ``decide_finish`` returns.
"""

from collections.abc import Collection
from dataclasses import dataclass

from evalwright.core.errors import ErrorCode
from evalwright.core.types import (
    TERMINAL_TO_ATTEMPT_STATE,
    AttemptState,
    FailReason,
    TaskState,
    TerminalReason,
)

# The output check that a real ``ok`` finish without a valid gate request fails.
_GATE_REQUEST = "gate_request"

_HTTP_STATUSES = frozenset(map(str, range(100, 600)))

_NOT_RETRYABLE_OUTCOMES = frozenset({TerminalReason.TIMEOUT, TerminalReason.CANCELLED})
_NOT_RETRYABLE_CODES = frozenset(
    {
        ErrorCode.EVIDENCE_MISSING.name,
        ErrorCode.LABEL_BLOCKED.name,
        ErrorCode.PREFLIGHT_FAILED.name,
        ErrorCode.SANDBOX_OFF.name,
        ErrorCode.SELFTEST_REQUIRED.name,
    }
)


@dataclass(frozen=True)
class FinishDecision:
    """How an attempt ended and what happens to its task."""

    terminal_reason: TerminalReason
    attempt_state: AttemptState
    error_code: str | None
    task_state: TaskState
    not_before: int | None  # set only when the task is requeued
    open_gate: bool
    gate_ignored: bool  # for the note in the ``attempt_ended`` audit row
    void_grades: bool  # store every grade as failed: ``evidence failed verification``
    # The task's, both None unless it moves to ``failed``.
    fail_code: str | None  # the name of an ``ErrorCode``
    # A ``FailReason``. After ``output_check`` comes the name of the check, and after
    # ``provider_error`` the HTTP status, if there is one.
    fail_reason: str | None


def decide_finish(
    *,
    fixture: bool,
    task_state: TaskState,
    attempt: int,
    outcome: TerminalReason,
    error_code: str | None,
    caps_hit: str | None,
    gate_artifacts: Collection[str] | None,
    evidence_paths: Collection[str],
    evidence_verified: bool,
    retry_delays: tuple[int, ...],
    now: int,
) -> FinishDecision:
    """Decide how a finished attempt is recorded and which state its task moves to.

    ``task_state`` is ``running`` or ``cancelled``, and ``outcome`` is one a runner may send, so
    never ``worker_lost`` or ``lease_lost``. ``attempt`` counts from 1. ``gate_artifacts`` holds
    the paths of the gate request, or is None if the finish has none. The first of
    ``retry_delays`` is the delay in seconds after attempt 1, and so on; an attempt without one is
    the last.
    """
    reason, code = outcome, error_code
    if not evidence_verified:
        reason, code = TerminalReason.ERROR, ErrorCode.EVIDENCE_MISSING.name
    elif fixture:
        if gate_artifacts is not None:
            reason, code = TerminalReason.ERROR, ErrorCode.INVALID_STATE.name
    elif outcome is TerminalReason.OK and (
        gate_artifacts is None or not set(gate_artifacts) <= set(evidence_paths)
    ):
        reason, code = TerminalReason.ERROR, _GATE_REQUEST

    not_before = None
    if task_state is TaskState.CANCELLED:
        new = TaskState.CANCELLED
    elif fixture:
        # Only the user may cancel a task, so a running one whose runner says ``cancelled`` fails.
        # That still counts as a failed eval run.
        new = TaskState.FAILED if reason is TerminalReason.CANCELLED else TaskState.GRADED
    elif reason is TerminalReason.OK:
        new = TaskState.WAITING_GATE
    elif _retryable(reason, code, caps_hit) and attempt <= len(retry_delays):
        new = TaskState.QUEUED
        not_before = now + retry_delays[attempt - 1]
    else:
        new = TaskState.FAILED

    failed = new is TaskState.FAILED
    return FinishDecision(
        terminal_reason=reason,
        attempt_state=TERMINAL_TO_ATTEMPT_STATE[reason],
        error_code=code,
        task_state=new,
        not_before=not_before,
        open_gate=new is TaskState.WAITING_GATE,
        gate_ignored=(
            not fixture and outcome is not TerminalReason.OK and gate_artifacts is not None
        ),
        void_grades=not evidence_verified,
        fail_code=code if failed and code in ErrorCode.__members__ else None,
        fail_reason=_fail_reason(reason, code, caps_hit) if failed else None,
    )


def _fail_reason(reason: TerminalReason, code: str | None, caps_hit: str | None) -> str:
    """The ``fail_reason`` of a task whose last attempt ended like this.

    Missing evidence, a sandbox that was off and a missing self-test come before a cap. A cap comes
    before any other code, since it alone rules out a retry.
    """
    if code == ErrorCode.EVIDENCE_MISSING.name:
        return FailReason.EVIDENCE_MISSING
    if code == ErrorCode.SANDBOX_OFF.name:
        return FailReason.SANDBOX_OFF
    if code == ErrorCode.SELFTEST_REQUIRED.name:  # the runner refused the version or the policy
        return FailReason.PREFLIGHT_FAILED
    if reason is TerminalReason.CANCELLED:  # only the runner says so: the task isn't cancelled
        return FailReason.CANCELLED
    if reason is TerminalReason.TIMEOUT or caps_hit == "wall_clock":
        return FailReason.WALL_CLOCK_CAP
    if caps_hit == "turns":
        return FailReason.TURN_CAP
    if code == FailReason.PROVIDER_ERROR:
        return FailReason.PROVIDER_ERROR
    if code is not None and (status := _provider_status(code)):
        return f"{FailReason.PROVIDER_ERROR}: {status}"
    if code is not None and _names_a_check(code):
        return f"{FailReason.OUTPUT_CHECK}: {code}"
    return FailReason.HARNESS_EXIT


def _provider_status(code: str) -> str | None:
    """The HTTP status in a code like ``provider_error_400``, or None if it isn't such a code."""
    name, _, status = code.rpartition("_")
    return status if name == FailReason.PROVIDER_ERROR and status in _HTTP_STATUSES else None


def _names_a_check(code: str) -> bool:
    """Whether ``code`` is in snake_case, like the name of an output check.

    An ``ErrorCode``'s name isn't. Nor is free text, which has no place in a ``fail_reason``.
    """
    return code.isascii() and code.isidentifier() and code.islower()


def _retryable(reason: TerminalReason, code: str | None, caps_hit: str | None) -> bool:
    return (
        reason not in _NOT_RETRYABLE_OUTCOMES
        and code not in _NOT_RETRYABLE_CODES
        and caps_hit is None
    )
