"""The store protocol of SPEC.md#core-types-and-protocols and its in-memory fake."""

import json
from typing import Protocol

from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.states import check
from evalwright.core.types import AuditEvent, TaskState


class Store(Protocol):
    """Where tasks and the audit log live."""

    def transition(
        self,
        task_id: int,
        expected: TaskState,
        new: TaskState,
        *,
        actor: str,
        action: str,
        meta: dict,
    ) -> None:
        """Move a task from ``expected`` to ``new`` and add its audit event, both or neither.

        Raises ``INVALID_STATE`` if the task isn't in ``expected``, doesn't exist, or
        ``core.states.check`` refuses the move.
        """
        ...


class FakeStore:
    """A store for tests, in memory. ``seed``, ``state`` and ``events`` aren't in the protocol.

    It keeps no hash chain: ``prev_hash`` and ``hash`` are empty in every event.
    """

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._states: dict[int, TaskState] = {}
        self._events: list[AuditEvent] = []

    def transition(
        self,
        task_id: int,
        expected: TaskState,
        new: TaskState,
        *,
        actor: str,
        action: str,
        meta: dict,
    ) -> None:
        check(expected, new, actor)
        if task_id not in self._states or self._states[task_id] != expected:
            raise EvalwrightError(ErrorCode.INVALID_STATE, f"task {task_id} is not in {expected}")
        # Built before anything changes, so a meta that isn't JSON leaves the store as it was.
        event = AuditEvent(
            seq=len(self._events) + 1,
            at=self._clock.now(),
            task_id=task_id,
            actor=actor,
            action=action,
            meta=json.dumps(meta, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            prev_hash="",
            hash="",
        )
        self._states[task_id] = new
        self._events.append(event)

    def seed(self, task_id: int, state: TaskState) -> None:
        """Put a task in ``state`` without a transition or an audit event."""
        self._states[task_id] = state

    def state(self, task_id: int) -> TaskState | None:
        """The task's state, or None if there is no such task."""
        return self._states.get(task_id)

    def events(self) -> list[AuditEvent]:
        """Every audit event, oldest first."""
        return list(self._events)
