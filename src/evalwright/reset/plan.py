"""What ``evalwright reset`` deletes, worked out from snapshots alone.

Pure: no I/O, no clock and no store import. The caller reads the snapshots and carries the plan out.
"""

import json
from collections.abc import Iterable
from dataclasses import dataclass

from evalwright.core.types import (
    ApprovalKind,
    Attempt,
    Decision,
    Gate,
    Identity,
    IdentityKind,
    Label,
    Lease,
    Task,
    TaskLabel,
)

DELETE_ORDER = (
    "identities",
    "leases",
    "attempt_results",
    "evidence_files",
    "quota_ledger",
    "trajectory_summaries",
    "grader_results",
    "scores",
    "gates",
    "labels",
    "artifacts",
    "attempts",
    "tasks",
    "approvals",
    "eval_runs",
)
"""The tables a reset deletes from. Each comes before every table its foreign keys point at."""

HOME_FILES = ("config.yaml", "config.local.yaml", "keys/user.key")
"""The files that only ``all`` deletes, after everything else: the config may name the database, and
a reset that stopped halfway has to find it again."""

_WORKER_KINDS = frozenset({IdentityKind.WORKER, IdentityKind.WORKER_BRIDGE})

type Key = tuple[int | str, ...]
"""A primary key: one value per key column, in the order the table declares them."""


class ResetRefused(Exception):
    """The reset needs another option to go ahead. The message is one line."""


@dataclass(frozen=True)
class OwnedRow:
    """A row of a table with no type in ``core/types.py``: its key and what it belongs to.

    ``task_id`` and ``attempt_id`` are the row's own columns, None if NULL or not in the table.
    """

    key: Key
    task_id: int | None = None
    attempt_id: int | None = None


@dataclass(frozen=True, kw_only=True)
class StoreSnapshot:
    """The store's rows, in any order, and the labels of the configured endpoints.

    No field has a default, so a reader can't leave out a table unnoticed. ``selftests`` and
    ``audit`` have no field: a reset never deletes from them.
    """

    identities: tuple[Identity, ...]
    leases: tuple[Lease, ...]
    attempt_results: tuple[OwnedRow, ...]
    evidence_files: tuple[OwnedRow, ...]
    quota_ledger: tuple[OwnedRow, ...]
    trajectory_summaries: tuple[OwnedRow, ...]
    grader_results: tuple[OwnedRow, ...]
    scores: tuple[OwnedRow, ...]
    gates: tuple[Gate, ...]
    labels: tuple[Label, ...]
    artifacts: tuple[OwnedRow, ...]
    attempts: tuple[Attempt, ...]
    tasks: tuple[Task, ...]
    approvals: tuple[Decision, ...]
    eval_runs: tuple[int, ...]  # their ids
    endpoint_labels: frozenset[TaskLabel]  # every label that a configured endpoint allows


@dataclass(frozen=True)
class FolderSnapshot:
    """What is in the home folder, in any order.

    A path below an entry of ``tasks/``, ``evidence/`` or ``evals/`` stands for that entry.
    """

    paths: tuple[str, ...]  # relative to the home folder


@dataclass(frozen=True, kw_only=True)
class ResetFlags:
    """The options of ``evalwright reset``."""

    keep_fixtures: bool = False  # keep fixture tasks, eval runs and baseline updates
    all: bool = False  # delete the user and personal_agent identities and HOME_FILES too
    force: bool = False  # delete pinned tasks too
    dry_run: bool = False
    yes_really: bool = False  # go ahead although an endpoint takes work_confidential tasks


@dataclass(frozen=True)
class RowDeletion:
    """One row to delete."""

    table: str
    key: Key


@dataclass(frozen=True)
class ResetPlan:
    """What to delete, in this order."""

    rows: tuple[RowDeletion, ...]
    paths: tuple[str, ...]  # relative to the home folder

    @property
    def empty(self) -> bool:
        """Whether there is nothing to delete."""
        return not self.rows and not self.paths


def plan(rows: StoreSnapshot, folders: FolderSnapshot, flags: ResetFlags) -> ResetPlan:
    """The rows to delete, in ``DELETE_ORDER`` and by primary key within a table, and the paths.

    Deleting the rows one at a time in that order breaks no foreign key. ``dry_run`` changes nothing
    here: it is for whoever carries the plan out. Raises ``ResetRefused`` if ``force`` or
    ``yes_really`` is needed and not set.
    """
    kept_tasks = {
        task.id for task in rows.tasks if flags.keep_fixtures and task.eval_run_id is not None
    }
    tasks = {task.id for task in rows.tasks} - kept_tasks
    attempts = {attempt.id for attempt in rows.attempts if attempt.task_id in tasks}

    pinned = sorted(task.id for task in rows.tasks if task.pinned and task.id in tasks)
    if pinned and not flags.force:
        listed = ", ".join(map(str, pinned))
        raise ResetRefused(f"the reset would delete pinned tasks ({listed}): use --force")
    if TaskLabel.WORK_CONFIDENTIAL in rows.endpoint_labels and not flags.yes_really:
        raise ResetRefused("a configured endpoint takes work_confidential tasks: use --yes-really")

    def goes(row: OwnedRow | Identity | Lease | Gate) -> bool:
        return row.task_id in tasks or row.attempt_id in attempts

    def owned(table: Iterable[OwnedRow]) -> list[Key]:
        return [row.key for row in table if goes(row)]

    kept_approvals = _approvals_to_keep(rows, kept_tasks) if flags.keep_fixtures else set()
    eval_runs = () if flags.keep_fixtures else rows.eval_runs

    keys: dict[str, list[Key]] = {
        "identities": [
            (identity.id,)
            for identity in rows.identities
            if (goes(identity) if identity.kind in _WORKER_KINDS else flags.all)
        ],
        "leases": [(lease.attempt_id,) for lease in rows.leases if goes(lease)],
        "attempt_results": owned(rows.attempt_results),
        "evidence_files": owned(rows.evidence_files),
        "quota_ledger": owned(rows.quota_ledger),
        "trajectory_summaries": owned(rows.trajectory_summaries),
        "grader_results": owned(rows.grader_results),
        "scores": owned(rows.scores),
        "gates": [(gate.id,) for gate in rows.gates if goes(gate)],
        "labels": [(label.id,) for label in rows.labels if label.task_id in tasks],
        "artifacts": owned(rows.artifacts),
        "attempts": [(attempt_id,) for attempt_id in attempts],
        "tasks": [(task_id,) for task_id in tasks],
        "approvals": [
            (approval.id,) for approval in rows.approvals if approval.id not in kept_approvals
        ],
        "eval_runs": [(eval_run_id,) for eval_run_id in eval_runs],
    }
    return ResetPlan(
        rows=tuple(
            RowDeletion(table, key) for table in DELETE_ORDER for key in sorted(keys[table])
        ),
        paths=_paths(
            folders,
            flags,
            kept_tasks={str(task_id) for task_id in kept_tasks},
            kept_evidence={attempt.uid for attempt in rows.attempts if attempt.id not in attempts},
        ),
    )


def _paths(
    folders: FolderSnapshot, flags: ResetFlags, *, kept_tasks: set[str], kept_evidence: set[str]
) -> tuple[str, ...]:
    """The paths to delete, in order. An entry that no row names goes too, whatever it is."""
    tasks = sorted(_entries(folders, "tasks") - kept_tasks, key=_task_order)
    evidence = sorted(_entries(folders, "evidence") - kept_evidence)
    evals = () if flags.keep_fixtures else sorted(_entries(folders, "evals"))
    home_files = HOME_FILES if flags.all else ()
    return (
        *(f"tasks/{name}" for name in tasks),
        *(f"evidence/{name}" for name in evidence),
        *(f"evals/{name}" for name in evals),
        *(path for path in home_files if path in folders.paths),
    )


def _entries(folders: FolderSnapshot, folder: str) -> set[str]:
    """The names directly in this folder of the home."""
    parts = [path.split("/") for path in folders.paths]
    # An empty name would plan the folder itself, with what is kept in it.
    return {names[1] for names in parts if names[0] == folder and len(names) > 1 and names[1]}


def _task_order(name: str) -> tuple[bool, int, str]:
    """Names written as a task ID come first, by number, then all others by name."""
    is_id = name.isascii() and name.isdecimal() and name[0] != "0"
    return (not is_id, int(name) if is_id else 0, name)


def _approvals_to_keep(rows: StoreSnapshot, kept_tasks: set[int]) -> set[int]:
    """With ``keep_fixtures``: the baseline updates and every approval tied to a kept task."""
    linked = {
        row.approval_id
        for row in (*rows.labels, *rows.gates)
        if row.approval_id is not None and row.task_id in kept_tasks
    }
    return linked | {
        approval.id
        for approval in rows.approvals
        if approval.kind == ApprovalKind.BASELINE_UPDATE
        or _payload_task_id(approval.payload) in kept_tasks
    }


def _payload_task_id(payload: str) -> int | None:
    """The payload's ``task_id``, or None if it has none. ``label_at_add``, for one, doesn't."""
    try:
        fields = json.loads(payload)
    except (ValueError, RecursionError):  # RecursionError: nested too deeply
        return None
    task_id = fields.get("task_id") if isinstance(fields, dict) else None
    return task_id if type(task_id) is int else None  # True and 1.0 equal 1 too
