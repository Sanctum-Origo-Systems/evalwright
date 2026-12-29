"""The store's rows as frozen dataclasses, enums for their ``CHECK`` lists, and driver results.

Each row has one field per column of its table in SPEC.md#store-schema, in column order.
Times are integer Unix seconds. ``Check`` and ``FetchResult`` are what a source driver returns.
"""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class TaskState(StrEnum):
    QUEUED = "queued"
    PREFLIGHT = "preflight"
    RUNNING = "running"
    WAITING_GATE = "waiting_gate"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    GRADED = "graded"


class TaskLabel(StrEnum):
    PUBLIC = "public"
    WORK_CONFIDENTIAL = "work_confidential"
    PRIVATE = "private"


class AttemptState(StrEnum):
    RUNNING = "running"
    OK = "ok"
    ERROR = "error"
    WORKER_LOST = "worker_lost"
    KILLED = "killed"
    CANCELLED = "cancelled"


class TerminalReason(StrEnum):
    OK = "ok"
    ERROR = "error"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    WORKER_LOST = "worker_lost"
    LEASE_LOST = "lease_lost"


class FailReason(StrEnum):
    """Why an attempt, or the preflight before it, failed."""

    HARNESS_EXIT = "harness_exit"  # a non-zero exit
    WORKER_LOST = "worker_lost"
    LEASE_LOST = "lease_lost"
    PROVIDER_ERROR = "provider_error"  # a transient one
    OUTPUT_CHECK = "output_check"
    PREFLIGHT_FAILED = "preflight_failed"
    LABEL_BLOCKED = "label_blocked"
    INVALID_SPEC = "invalid_spec"
    WALL_CLOCK_CAP = "wall_clock_cap"
    TURN_CAP = "turn_cap"
    CANCELLED = "cancelled"
    EVIDENCE_MISSING = "evidence_missing"
    SANDBOX_OFF = "sandbox_off"


class GateStatus(StrEnum):
    OPEN = "open"
    DECIDED = "decided"
    TAMPERED = "tampered"
    CLOSED = "closed"


class DecisionKind(StrEnum):
    """What a gate decision says: ``approvals.decision``."""

    ACCEPTED = "accepted"
    EDITED = "edited"
    REJECTED = "rejected"


class ApprovalKind(StrEnum):
    """What a signed row approves: ``approvals.kind``."""

    GATE_DECISION = "gate_decision"
    LABEL_CHANGE = "label_change"
    LABEL_AT_ADD = "label_at_add"
    BASELINE_UPDATE = "baseline_update"


class IdentityKind(StrEnum):
    USER = "user"
    PERSONAL_AGENT = "personal_agent"
    WORKER = "worker"
    WORKER_BRIDGE = "worker_bridge"


class LabelReason(StrEnum):
    DERIVED = "derived"
    RAISED = "raised"
    LOWERED_SIGNED = "lowered_signed"
    VOIDED = "voided"


TERMINAL_STATES: frozenset[TaskState] = frozenset(
    {TaskState.DONE, TaskState.FAILED, TaskState.CANCELLED, TaskState.GRADED}
)

# SPEC.md#leases-retries-and-caps: the state an attempt ends in for each terminal reason.
TERMINAL_TO_ATTEMPT_STATE: dict[TerminalReason, AttemptState] = {
    TerminalReason.OK: AttemptState.OK,
    TerminalReason.ERROR: AttemptState.ERROR,
    TerminalReason.TIMEOUT: AttemptState.KILLED,
    TerminalReason.CANCELLED: AttemptState.CANCELLED,
    TerminalReason.WORKER_LOST: AttemptState.WORKER_LOST,
    TerminalReason.LEASE_LOST: AttemptState.WORKER_LOST,
}


@dataclass(frozen=True)
class Task:
    """A row of ``tasks``."""

    id: int
    owner: str
    class_: str  # the ``class`` column, which is a Python keyword
    template: str
    source: str | None
    source_key: str | None
    spec_path: str
    spec_sha256: str
    label: TaskLabel
    state: TaskState
    eval_run_id: int | None
    not_before: int
    attempts: int
    pinned: int
    fail_code: str | None
    fail_reason: str | None
    created_at: int
    finished_at: int | None
    purged_at: int | None


@dataclass(frozen=True)
class Attempt:
    """A row of ``attempts``."""

    id: int
    uid: str
    task_id: int
    n: int
    endpoint: str
    harness: str
    harness_version: str
    model: str | None
    state: AttemptState
    error_code: str | None
    started_at: int
    ended_at: int | None
    duration_ms: int | None
    num_turns: int | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None
    terminal_reason: TerminalReason | None
    evidence_dir: str
    worker_kind: str | None
    credential_mode: str | None
    quota_pool: str | None
    quota_used: float | None
    selftest_id: int | None  # the passing self-test that dispatch found for it


@dataclass(frozen=True)
class Lease:
    """A row of ``leases``."""

    attempt_id: int
    task_id: int
    source_key: str | None
    holder_pid: int
    holder_started_at: int
    harness_pgid: int | None
    harness_started_at: int | None
    harness_gone_at: int | None
    stop_started_at: int | None
    expires_at: int
    heartbeat_at: int


@dataclass(frozen=True)
class Gate:
    """A row of ``gates``."""

    id: int
    task_id: int
    attempt_id: int
    kind: str
    status: GateStatus
    opened_at: int
    decided_at: int | None
    approval_id: int | None


@dataclass(frozen=True)
class Decision:
    """A row of ``approvals``."""

    id: int
    kind: ApprovalKind
    key_id: str
    payload: str
    signature: str
    nonce: str
    decision: DecisionKind | None
    note_sha256: str | None
    at: int


@dataclass(frozen=True)
class Label:
    """A row of ``labels``."""

    id: int
    task_id: int
    from_label: TaskLabel | None
    to_label: TaskLabel
    reason: LabelReason
    rule: str | None
    approval_id: int | None
    at: int


@dataclass(frozen=True)
class Identity:
    """A row of ``identities``."""

    id: int
    kind: IdentityKind
    owner: str
    task_id: int | None
    attempt_id: int | None
    token_hash: str | None
    public_key: str | None
    key_id: str | None
    created_at: int
    revoked_at: int | None


@dataclass(frozen=True)
class AuditEvent:
    """A row of ``audit``."""

    seq: int
    at: int
    task_id: int | None
    actor: str
    action: str
    meta: str
    prev_hash: str
    hash: str


@dataclass(frozen=True)
class Check:
    """The result of one check."""

    ok: bool
    name: str
    hint: str  # what to do about a failure


@dataclass(frozen=True)
class FetchResult:
    """Where a source driver wrote what it fetched."""

    meta: Path  # meta.json, in the meta.v1 shape
    diff: Path  # diff.patch
    files: Path  # files/, the head revision's tree
