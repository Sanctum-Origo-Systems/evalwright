"""What a sweep deletes, worked out from a snapshot alone: SPEC.md#retention.

Pure: no I/O, no clock and no store import. The sweep reads the snapshot and carries the plan out.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Literal

from evalwright.core.types import TERMINAL_STATES, TaskLabel, TaskState

GB = 2**30  # the unit of ``cache_cap_gb`` and ``total_cap_gb``, in bytes
HALF_DELETED = ".evalwright-deleted-"  # an entry of the cache has this name while it is removed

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
    """Every task and the cache, in any order. A task folder that no row names isn't in here."""

    tasks: tuple[TaskFolders, ...]
    cache: tuple[tuple[str, int, int], ...] = ()  # name, mtime and bytes of each entry of cache/
    leases: bool = False  # whether any lease row exists


@dataclass(frozen=True)
class Deletion:
    """What to delete of one task, in the order of ``paths``, or one entry of the cache."""

    kind: Literal["workspace", "purge", "cache"]
    task_id: int | None  # None for the cache
    paths: tuple[str, ...]  # relative to the home, such as "tasks/7/work"
    due_at: int  # for the cache, the mtime of the entry


def plan(snapshot: Snapshot, retention: Mapping[str, object], now: int) -> tuple[Deletion, ...]:
    """What is due at ``now``, by task ID, with at most one ``Deletion`` for a task.

    After the tasks comes one for each entry that the cache has to lose, the oldest first.
    Before them comes what an earlier sweep has left half deleted, also in a cache under its limit.

    ``retention`` is that section of the config.
    """
    tasks = sorted(snapshot.tasks, key=lambda task: task.id)
    deletions = (_deletion(task, retention, now) for task in tasks)
    of_tasks = (deletion for deletion in deletions if deletion is not None)
    return (*of_tasks, *_cache(snapshot, retention["cache_cap_gb"] * GB))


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


def _cache(snapshot: Snapshot, cap: int) -> Iterator[Deletion]:
    if snapshot.leases:  # the harness may be using it
        return
    over = sum(size for _, _, size in snapshot.cache) - cap
    for is_whole, mtime, name, size in sorted(
        (not name.startswith(HALF_DELETED), mtime, name, size)
        for name, mtime, size in snapshot.cache
    ):
        if is_whole and over <= 0:
            return
        yield Deletion("cache", None, (f"cache/{name}",), mtime)
        over -= size


def _in_workspace(name: str) -> bool:
    # The pattern is that of ``remove_source_folders`` in ``worker/folders.py``.
    return name in ("work", "run") or fnmatchcase(name, "source*.git")
