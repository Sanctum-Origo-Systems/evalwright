"""What a sweep deletes, worked out from a snapshot alone: SPEC.md#retention.

Pure: no I/O, no clock and no store import. The sweep reads the snapshot and carries the plan out.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Literal

from evalwright.core.types import TERMINAL_STATES, TaskLabel, TaskState

_DAY_S = 86_400


@dataclass(frozen=True)
class TaskFolders:
    """A task, and what is left of its folders."""

    id: int
    label: TaskLabel
    state: TaskState
    pinned: bool
    has_lease: bool
    finished_at: int | None
    purged_at: int | None
    entries: frozenset[str]  # the names in tasks/<id>/; empty if there is no such folder
    folder: bool  # whether anything is at tasks/<id>, a link or a file too
    evidence: tuple[str, ...]  # the uids of its attempts that have an entry in evidence/
    review_kept: bool = False  # its decision isn't intact, so no purge may begin


@dataclass(frozen=True)
class Snapshot:
    """Every task, in any order. An entry that belongs to no task isn't in here."""

    tasks: tuple[TaskFolders, ...]


@dataclass(frozen=True)
class Deletion:
    """What to delete of one task, in the order of ``paths``."""

    kind: Literal["workspace", "purge"]
    task_id: int
    paths: tuple[str, ...]  # relative to the home, such as "tasks/7/work"
    due_at: int


def plan(snapshot: Snapshot, retention: Mapping[str, object], now: int) -> tuple[Deletion, ...]:
    """What is due at ``now``, by task ID, with at most one ``Deletion`` for a task.

    ``retention`` is that section of the config.
    """
    tasks = sorted(snapshot.tasks, key=lambda task: task.id)
    deletions = (_deletion(task, retention, now) for task in tasks)
    return tuple(deletion for deletion in deletions if deletion is not None)


def _deletion(task: TaskFolders, retention: Mapping[str, object], now: int) -> Deletion | None:
    if task.state not in TERMINAL_STATES or task.has_lease or task.pinned:
        return None
    # A purge that has begun needs no intact decision. It is due at once, also if ``purged_at`` lies
    # in the future: then the clock was ahead when it began.
    if task.purged_at is not None:
        return _purge(task, task.purged_at)
    if task.finished_at is None:  # its age isn't known
        return None

    purge_at = task.finished_at + retention["artifacts_days"][task.label] * _DAY_S
    if now >= purge_at and not task.review_kept:
        return _purge(task, purge_at)

    workspace_at = task.finished_at
    if task.state != TaskState.DONE:
        workspace_at += retention["work_on_failure_days"] * _DAY_S
    return _workspace(task, workspace_at) if now >= workspace_at else None


def _purge(task: TaskFolders, due_at: int) -> Deletion | None:
    paths = [f"evidence/{uid}" for uid in sorted(task.evidence)]
    if task.folder:
        paths.append(f"tasks/{task.id}")
    return Deletion("purge", task.id, tuple(paths), due_at) if paths else None


def _workspace(task: TaskFolders, due_at: int) -> Deletion | None:
    paths = [f"tasks/{task.id}/{name}" for name in sorted(task.entries) if _in_workspace(name)]
    return Deletion("workspace", task.id, tuple(paths), due_at) if paths else None


def _in_workspace(name: str) -> bool:
    # The pattern is that of ``remove_source_folders`` in ``worker/folders.py``.
    return name in ("work", "run") or fnmatchcase(name, "source*.git")
