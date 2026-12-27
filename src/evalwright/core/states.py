"""The task state machine of SPEC.md#task-lifecycle, as data."""

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskState

_USER = frozenset({"user"})
_CORE = frozenset({"core"})

# (from, to) -> the actors who may make the transition. From None means the task is new.
TRANSITIONS: dict[tuple[TaskState | None, TaskState], frozenset[str]] = {
    (None, TaskState.QUEUED): _USER,
    (TaskState.QUEUED, TaskState.PREFLIGHT): _CORE,
    (TaskState.PREFLIGHT, TaskState.QUEUED): _CORE,
    (TaskState.PREFLIGHT, TaskState.RUNNING): _CORE,
    (TaskState.PREFLIGHT, TaskState.FAILED): _CORE,
    (TaskState.RUNNING, TaskState.WAITING_GATE): _CORE,
    (TaskState.RUNNING, TaskState.GRADED): _CORE,
    (TaskState.RUNNING, TaskState.QUEUED): _CORE,
    (TaskState.RUNNING, TaskState.FAILED): _CORE,
    (TaskState.QUEUED, TaskState.CANCELLED): _USER,
    (TaskState.PREFLIGHT, TaskState.CANCELLED): _USER,
    (TaskState.RUNNING, TaskState.CANCELLED): _USER,
    (TaskState.WAITING_GATE, TaskState.CANCELLED): _USER,
    (TaskState.WAITING_GATE, TaskState.DONE): _USER,
    # The one way out of a terminal state: a stored decision failed verification.
    (TaskState.DONE, TaskState.WAITING_GATE): _CORE,
}


def allowed(frm: TaskState | None, to: TaskState, actor: str) -> bool:
    """Whether ``actor`` may move a task from ``frm`` to ``to``."""
    return actor in TRANSITIONS.get((frm, to), frozenset())


def check(frm: TaskState | None, to: TaskState, actor: str) -> None:
    """Raise ``INVALID_STATE`` unless the transition is allowed."""
    if not allowed(frm, to, actor):
        raise EvalwrightError(
            ErrorCode.INVALID_STATE, f"{actor} may not move a task from {frm or '(new)'} to {to}"
        )
