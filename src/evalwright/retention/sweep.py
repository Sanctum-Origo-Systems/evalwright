"""The sweep: reads the store and the home, and carries out the retention plan of ``plan.py``.

SPEC.md#retention. A path is deleted only after the commit of the transaction that has looked at its
task again. If the process dies in between, the next sweep deletes the rest.
"""

import errno
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from evalwright.config.load import Config
from evalwright.core.clock import Clock
from evalwright.core.types import TaskLabel, TaskState
from evalwright.daemon.log import log
from evalwright.retention.plan import Deletion, Snapshot, TaskFolders, plan
from evalwright.retention.remove import remove_entry, size_of
from evalwright.store.repo import append_audit, transaction

# What the plan needs of a task's rows. ``_status`` names the columns.
_STATUS = (
    "SELECT id, label, state, pinned, "
    "EXISTS (SELECT 1 FROM leases WHERE leases.task_id = tasks.id), finished_at, purged_at "
    "FROM tasks"
)


@dataclass(frozen=True)
class Swept:
    """A deletion that was carried out, or that ``run`` would carry out."""

    deletion: Deletion
    sizes: tuple[int, ...]  # the bytes of each path, measured right before
    failed: tuple[bool, ...]  # for each path, whether something of it is still there


@dataclass(frozen=True)
class SweepResult:
    """What one sweep did, or would do."""

    swept: tuple[Swept, ...]  # in the order of the plan


def read_snapshot(conn: sqlite3.Connection, home: Path) -> Snapshot:
    """Every task, and what is left of its folders under ``home``.

    A missing ``tasks/`` or ``evidence/`` is empty. Raises ``OSError`` if one isn't a real folder or
    can't be read. A task folder that can't be read has no entries. Fails if a transaction is
    already open on ``conn``.
    """
    with _open_home(home) as folder:
        return _snapshot(conn, folder)


def _snapshot(conn: sqlite3.Connection, home: int | None) -> Snapshot:
    """``read_snapshot`` of a home that ``_open_home`` has opened."""
    with _reading(conn):
        statuses = [_status(row) for row in conn.execute(_STATUS)]
        attempts = conn.execute("SELECT task_id, uid FROM attempts").fetchall()

    uids = _names(home, "evidence")
    evidence: dict[int, list[str]] = {}
    for task_id, uid in attempts:
        if uid in uids:
            evidence.setdefault(task_id, []).append(uid)

    folders = _names(home, "tasks")
    return Snapshot(
        tasks=tuple(
            TaskFolders(
                **status,
                entries=_task_entries(home, name) if name in folders else frozenset(),
                folder=name in folders,
                evidence=tuple(evidence.get(status["id"], ())),
            )
            for status in statuses
            for name in [str(status["id"])]
        )
    )


class Sweep:
    """Deletes what is due in the home of ``config``.

    ``stopping`` is asked before each task whether to end the sweep early.

    Each call opens the home once and reads, measures and deletes from there. If the home is moved
    meanwhile, that one is still swept, and not what has taken its place.
    """

    def __init__(
        self, config: Config, clock: Clock, *, stopping: Callable[[], bool] = lambda: False
    ) -> None:
        self._home = config.home
        self._retention = config.data["retention"]
        self._clock = clock
        self._stopping = stopping
        self._turn = threading.Lock()

    def planned(self, conn: sqlite3.Connection) -> SweepResult:
        """What ``run`` would do now. Changes nothing, and doesn't wait for a ``run``."""
        now = self._clock.now()
        with _open_home(self._home) as home:
            deletions = plan(_snapshot(conn, home), self._retention, now)
            return SweepResult(
                swept=tuple(
                    Swept(deletion, self._sizes(home, deletion), (False,) * len(deletion.paths))
                    for deletion in deletions
                )
            )

    def run(self, conn: sqlite3.Connection) -> SweepResult:
        """Delete what is due now. A task that is no longer due when its turn comes is left out.

        A second call from another thread waits for the first. What can't be deleted is logged, and
        the sweep goes on. Raises ``sqlite3.Error``, which ends the sweep: nothing is deleted
        without its audit row. Raises ``OSError`` as ``read_snapshot`` does, deleting nothing.
        """
        with self._turn, _open_home(self._home) as home:
            # The only reading, so that a clock that is set meanwhile makes nothing else due.
            now = self._clock.now()
            snapshot = _snapshot(conn, home)
            tasks = {task.id: task for task in snapshot.tasks}
            swept = []
            for deletion in plan(snapshot, self._retention, now):
                if self._stopping():
                    break
                sizes = self._sizes(home, deletion)
                if self._record(conn, tasks[deletion.task_id], deletion.kind, sum(sizes), now):
                    failed = tuple(
                        not self._remove(home, deletion, path) for path in deletion.paths
                    )
                    swept.append(Swept(deletion, sizes, failed))
            return SweepResult(swept=tuple(swept))

    def _record(
        self, conn: sqlite3.Connection, task: TaskFolders, kind: str, size: int, now: int
    ) -> bool:
        """Write down the deletion before it happens. False if the task's rows no longer allow it.

        A purge that has begun already has its audit row and its ``purged_at``.
        """
        with transaction(conn):
            row = conn.execute(f"{_STATUS} WHERE id = ?", (task.id,)).fetchone()
            if row is None:
                return False
            task = replace(task, **_status(row))
            again = plan(Snapshot(tasks=(task,)), self._retention, now)
            if [deletion.kind for deletion in again] != [kind]:
                return False
            if task.purged_at is not None:
                return True
            if kind == "purge":
                conn.execute("UPDATE tasks SET purged_at = ? WHERE id = ?", (now, task.id))
            append_audit(
                conn,
                at=now,
                task_id=task.id,
                actor="sweep",
                action="deleted",
                meta={"kind": kind, "bytes": size},
            )
        return True

    def _sizes(self, home: int | None, deletion: Deletion) -> tuple[int, ...]:
        return tuple(self._size(home, path) for path in deletion.paths)

    def _size(self, home: int | None, path: str) -> int:
        folder, name = os.path.split(path)
        try:
            with _open_inside(home, folder) as parent:
                return size_of(parent, name)
        except OSError:  # its folder has just gone or been replaced
            return 0

    def _remove(self, home: int | None, deletion: Deletion, path: str) -> bool:
        """Remove one path. If that fails, log it and return False."""
        folder, name = os.path.split(path)
        try:
            with _open_inside(home, folder) as parent:
                remove_entry(parent, name)
        except FileNotFoundError:  # its folder has gone, and the path with it
            return True
        except OSError as error:
            # Only the errno: the message and the path may hold a name from the task.
            reason = errno.errorcode.get(error.errno, type(error).__name__)
            log(f"{deletion.kind} of task {deletion.task_id} failed: {reason}: will try again")
            return False
        return True


@contextmanager
def _reading(conn: sqlite3.Connection) -> Iterator[None]:
    """Let every query in the block see the same moment, without the write lock."""
    conn.execute("BEGIN")
    try:
        yield
    finally:
        if conn.in_transaction:  # some errors make SQLite roll back by itself
            conn.execute("ROLLBACK")


def _status(row: tuple) -> dict[str, object]:
    """A row of ``_STATUS`` as fields of ``TaskFolders``."""
    task_id, label, state, pinned, has_lease, finished_at, purged_at = row
    return {
        "id": task_id,
        "label": TaskLabel(label),
        "state": TaskState(state),
        "pinned": bool(pinned),
        "has_lease": bool(has_lease),
        "finished_at": finished_at,
        "purged_at": purged_at,
    }


@contextmanager
def _open_home(path: Path) -> Iterator[int | None]:
    """The open home, None if it's missing. The path itself may be a symlink."""
    try:
        home = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        home = None
    try:
        yield home
    finally:
        if home is not None:
            os.close(home)


@contextmanager
def _open_inside(home: int | None, path: str) -> Iterator[int]:
    """The open folder at ``path``, such as "tasks/7", under the open ``home``.

    Opens one folder after the other, so a symlink anywhere below the home is an ``OSError``. In a
    missing home, every path is missing.
    """
    if home is None:  # as a ``dir_fd`` it would mean the working directory
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT))
    folder = os.dup(home)
    try:
        for name in path.split("/"):
            inner = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = inner
        yield folder
    finally:
        os.close(folder)


def _names(home: int | None, path: str) -> frozenset[str]:
    """The names in a folder, none if it's missing. ``OSError`` if it isn't a real folder."""
    try:
        with _open_inside(home, path) as folder:
            return frozenset(os.listdir(folder))
    except FileNotFoundError:
        return frozenset()


def _task_entries(home: int | None, name: str) -> frozenset[str]:
    try:
        return _names(home, f"tasks/{name}")
    except OSError:  # a link, a file or a folder without permissions
        return frozenset()
