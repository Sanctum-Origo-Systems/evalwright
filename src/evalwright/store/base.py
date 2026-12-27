"""The store protocol of SPEC.md#core-types-and-protocols and its in-memory fake."""

import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Protocol

from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.states import check
from evalwright.core.types import AuditEvent, Identity, IdentityKind, TaskState


class Store(Protocol):
    """Where tasks, identities and the audit log live."""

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

    def add_worker_identities(
        self,
        *,
        owner: str,
        task_id: int,
        attempt_id: int,
        token_hashes: Mapping[IdentityKind, str],
        at: int,
    ) -> None:
        """Add one identity per kind in ``token_hashes``, created ``at``, all or none.

        An attempt gets its identities only once. Raises ``INVALID_STATE``, adding nothing, if it
        already has one, revoked or not.
        """
        ...

    def identity_by_token_hash(self, token_hash: str) -> Identity | None:
        """The identity with this token hash, revoked or not, or None if there is none."""
        ...

    def revoke_identities(self, attempt_id: int, *, at: int) -> None:
        """Set ``revoked_at`` on those of the attempt's identities that aren't revoked yet."""
        ...


class FakeStore:
    """A store for tests, in memory. ``seed``, ``state`` and ``events`` aren't in the protocol.

    It keeps no hash chain: ``prev_hash`` and ``hash`` are empty in every event.
    """

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._states: dict[int, TaskState] = {}
        self._events: list[AuditEvent] = []
        self._identities: list[Identity] = []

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

    def add_worker_identities(
        self,
        *,
        owner: str,
        task_id: int,
        attempt_id: int,
        token_hashes: Mapping[IdentityKind, str],
        at: int,
    ) -> None:
        if any(i.attempt_id == attempt_id for i in self._identities):
            message = f"attempt {attempt_id} already has its tokens"
            raise EvalwrightError(ErrorCode.INVALID_STATE, message)
        for kind, token_hash in token_hashes.items():
            identity = Identity(
                id=len(self._identities) + 1,
                kind=kind,
                owner=owner,
                task_id=task_id,
                attempt_id=attempt_id,
                token_hash=token_hash,
                public_key=None,
                key_id=None,
                created_at=at,
                revoked_at=None,
            )
            self._identities.append(identity)

    def identity_by_token_hash(self, token_hash: str) -> Identity | None:
        return next((i for i in self._identities if i.token_hash == token_hash), None)

    def revoke_identities(self, attempt_id: int, *, at: int) -> None:
        self._identities = [
            replace(i, revoked_at=at) if i.attempt_id == attempt_id and i.revoked_at is None else i
            for i in self._identities
        ]

    def seed(self, task_id: int, state: TaskState) -> None:
        """Put a task in ``state`` without a transition or an audit event."""
        self._states[task_id] = state

    def state(self, task_id: int) -> TaskState | None:
        """The task's state, or None if there is no such task."""
        return self._states.get(task_id)

    def events(self) -> list[AuditEvent]:
        """Every audit event, oldest first."""
        return list(self._events)
