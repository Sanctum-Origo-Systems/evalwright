"""The sweep: reads the store and the home, and carries out the retention plan of ``plan.py``.

SPEC.md#retention. A path is deleted only after the commit of the transaction that has looked at its
task again. If the process dies in between, the next sweep deletes the rest.

A ``done`` task is purged only while its decision is intact: afterwards nobody could notice that a
file had been changed. That is checked before the transaction, without the write lock. The
transaction only compares what the check depended on.

The cache has a size limit. All folders together have one too, but over it there is only a line in
the log: no task goes before its time because of its size.
"""

import errno
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path

from evalwright.config.load import Config
from evalwright.core.clock import Clock
from evalwright.core.types import GateStatus, TaskLabel, TaskState
from evalwright.daemon.gates import (
    UNVERIFIED,
    decision_mark,
    decision_status,
    verify_decided,
    would_reopen,
)
from evalwright.daemon.log import log
from evalwright.retention.plan import GB, HALF_DELETED, Deletion, Snapshot, TaskFolders, plan
from evalwright.retention.remove import remove_entry, size_of
from evalwright.store.repo import SqliteStore, append_audit, transaction

# What the plan needs of a task's rows. ``_status`` names the columns.
_STATUS = (
    "SELECT id, label, state, pinned, "
    "EXISTS (SELECT 1 FROM leases WHERE leases.task_id = tasks.id), finished_at, purged_at "
    "FROM tasks"
)
_ANY_LEASE = "SELECT EXISTS (SELECT 1 FROM leases)"

# The rule "Clock" of SPEC.md#retention, in seconds.
_STEP_S = 14 * 86_400  # more than this from one audit row to the next is a step of the clock
_HOLD_S = 20 * 3_600  # nothing is deleted for this long after a step
_AHEAD_S = 86_400  # a newest row further ahead than this shows that the clock was set back

# The newest step: when it was, and its size. Rows later than now are left out before the others are
# compared, or the row that a sweep writes once the clock was put partly right would show no step.
_NEWEST_STEP = (
    "SELECT at, at - before FROM "
    "(SELECT seq, at, lag(at) OVER (ORDER BY seq) AS before FROM audit WHERE at <= ?) "
    "WHERE at - before > ? ORDER BY seq DESC LIMIT 1"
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
    held_until: int | None = None  # in Unix seconds: until then a step of the clock holds it all
    # The ID and the gate status of each task whose purge was due, but not with its decision.
    kept: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class _Hold:
    """Nothing is deleted before ``until``, because the clock went ahead by ``step`` seconds."""

    until: int
    step: int


@dataclass(frozen=True)
class _Due:
    """What is due at ``now``, and what the audit log says about the clock."""

    now: int
    deletions: tuple[Deletion, ...]
    hold: _Hold | None  # None too if nothing is due
    unrecorded: bool  # the clock was set, and the audit log needs a row that shows it


@dataclass(frozen=True)
class _Checked:
    """What may go of a task, now that its decision was checked if that was needed.

    An entry of the cache has no task and needs no check.
    """

    task: TaskFolders | None
    deletion: Deletion | None
    mark: object = None  # the ``decision_mark`` of an intact decision, from before its check
    kept: str | None = None  # the gate status that forbids the purge


def read_snapshot(conn: sqlite3.Connection, home: Path) -> Snapshot:
    """Every task, what is left of its folders under ``home``, and the entries of ``cache/``.

    A missing ``tasks/``, ``evidence/`` or ``cache/`` is empty. Raises ``OSError`` if one isn't a
    real folder or can't be read. A task folder that can't be read has no entries. Fails if a
    transaction is already open on ``conn``.
    """
    with _open_home(home) as folder:
        return _snapshot(conn, folder)


def _snapshot(conn: sqlite3.Connection, home: int | None) -> Snapshot:
    """``read_snapshot`` of a home that ``_open_home`` has opened."""
    with _reading(conn):
        statuses = [_status(row) for row in conn.execute(_STATUS)]
        attempts = conn.execute("SELECT task_id, uid FROM attempts").fetchall()
        (leases,) = conn.execute(_ANY_LEASE).fetchone()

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
        ),
        cache=_cache_entries(home),
        leases=bool(leases),
    )


class Sweep:
    """Deletes what is due in the home of ``config``.

    ``stopping`` is asked before each deletion whether to end the sweep early.

    Each call opens the home once and reads, measures and deletes from there. If the home is moved
    meanwhile, that one is still swept, and not what has taken its place. But decisions are checked
    by path, so then no purge begins that needs an intact one.
    """

    def __init__(
        self, config: Config, clock: Clock, *, stopping: Callable[[], bool] = lambda: False
    ) -> None:
        self._home = config.home
        self._retention = config.data["retention"]
        self._public_key = config.data["signing"]["public_key"]
        self._clock = clock
        self._stopping = stopping
        self._turn = threading.Lock()

    def planned(self, conn: sqlite3.Connection) -> SweepResult:
        """What ``run`` would do now. Changes nothing, and doesn't wait for a ``run``.

        With a ``held_until``, ``swept`` is what is due and has to wait, and no decision is checked.
        """
        with _open_home(self._home) as home:
            snapshot = _snapshot(conn, home)
            with _reading(conn):
                due = self._due(conn, snapshot)
            tasks = {task.id: task for task in snapshot.tasks}
            swept, kept = [], []
            for deletion in due.deletions:
                if due.hold is None:
                    task = tasks.get(deletion.task_id)
                    check = self._checked(conn, home, task, deletion, due.now, reopen=False)
                    if check.kept is not None:
                        kept.append((task.id, check.kept))
                    if check.deletion is None:
                        continue
                    deletion = check.deletion
                sizes = self._sizes(home, deletion)
                swept.append(Swept(deletion, sizes, (False,) * len(sizes)))
            return SweepResult(
                swept=tuple(swept),
                held_until=due.hold.until if due.hold else None,
                kept=tuple(kept),
            )

    def run(self, conn: sqlite3.Connection) -> SweepResult:
        """Delete what is due now. A task that is no longer due when its turn comes is left out.

        So is an entry of the cache if there is a lease by then.

        For 20 hours after a step of the clock it deletes nothing, gives their end as
        ``held_until`` and logs it.

        If ``tasks/``, ``evidence/`` and ``cache/`` together are over ``total_cap_gb`` at the end,
        it logs that. A sweep that was ended early doesn't measure them.

        A ``done`` task whose decision isn't intact isn't purged, but logged and in ``kept``. If the
        decision fails, the task is reopened. If it is still ``done``, its workspace goes.

        A second call from another thread waits for the first. What can't be deleted is logged, and
        the sweep goes on. Raises ``sqlite3.Error``, which ends the sweep: nothing is deleted
        without its audit row. Raises ``OSError`` as ``read_snapshot`` does, deleting nothing.
        """
        with self._turn, _open_home(self._home) as home:
            snapshot = _snapshot(conn, home)
            with transaction(conn):
                due = self._due(conn, snapshot)
                if due.unrecorded:
                    append_audit(
                        conn,
                        at=due.now,
                        task_id=None,
                        actor="sweep",
                        action="refused",
                        meta={"reason": "clock_step"},
                    )
            if due.hold is not None:
                until = time.strftime("%Y-%m-%d %H:%M", time.localtime(due.hold.until))
                days = due.hold.step // 86_400
                log(
                    f"nothing is deleted before {until}: "
                    f"the clock went ahead by {days} days, check it"
                )
                self._warn_if_too_large(home)
                return SweepResult(swept=(), held_until=due.hold.until)

            tasks = {task.id: task for task in snapshot.tasks}
            swept, kept = [], []
            for deletion in due.deletions:
                if self._stopping():
                    break
                task = tasks.get(deletion.task_id)
                check = self._checked(conn, home, task, deletion, due.now, reopen=True)
                if check.kept is not None:
                    kept.append((task.id, check.kept))
                    log(_why_kept(task.id, check.kept))
                if check.deletion is None:
                    continue
                deletion = check.deletion
                sizes = self._sizes(home, deletion)
                if self._record(conn, check, deletion.kind, sum(sizes), due.now):
                    failed = tuple(
                        not self._remove(home, deletion, path) for path in deletion.paths
                    )
                    swept.append(Swept(deletion, sizes, failed))
            else:  # not ended early
                self._warn_if_too_large(home)
            return SweepResult(swept=tuple(swept), kept=tuple(kept))

    def _due(self, conn: sqlite3.Connection, snapshot: Snapshot) -> _Due:
        """Read the clock and the audit log, in the transaction that the caller has opened."""
        newest = conn.execute("SELECT at FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        # The only reading of a sweep, so that a clock that is set meanwhile makes nothing else due.
        # It comes after the first query, which fixes the rows that are seen. The other way round, a
        # row written in between would look like one of the future, and a step there holds nothing.
        now = self._clock.now()
        deletions = plan(snapshot, self._retention, now)
        if newest is None:
            return _Due(now, deletions, hold=None, unrecorded=False)

        (newest_at,) = newest
        was_set_back = newest_at - now > _AHEAD_S
        if not deletions:
            return _Due(now, deletions, hold=None, unrecorded=was_set_back)
        # If the clock was put only partly right, the newest row of all may still lie in the future.
        last = conn.execute(
            "SELECT at FROM audit WHERE at <= ? ORDER BY seq DESC LIMIT 1", (now,)
        ).fetchone()
        if last is not None and now - last[0] > _STEP_S:
            hold = _Hold(until=now + _HOLD_S, step=now - last[0])
            return _Due(now, deletions, hold, unrecorded=True)
        hold = None
        step = conn.execute(_NEWEST_STEP, (now, _STEP_S)).fetchone()
        if step is not None:
            at, size = step
            if now < at + _HOLD_S:
                hold = _Hold(until=at + _HOLD_S, step=size)
        return _Due(now, deletions, hold, unrecorded=was_set_back)

    def _checked(
        self,
        conn: sqlite3.Connection,
        home: int | None,
        task: TaskFolders | None,
        deletion: Deletion,
        now: int,
        *,
        reopen: bool,
    ) -> _Checked:
        """Check the task's decision, if this is a purge that needs an intact one.

        If it isn't intact, only the workspace may go. ``reopen`` says whether a decision that fails
        reopens the task, or whether to write nothing. The answer is the same.
        """
        if deletion.kind != "purge" or not _needs_decision(task):
            return _Checked(task, deletion)
        nothing = _Checked(task, None)
        key, path = self._public_key, self._home
        reopens = False
        try:
            mark = decision_mark(conn, task.id, home=path)
            status = decision_status(conn, key, task.id, home=path)
            if not _is_at(home, path):  # so these weren't the files that would go
                return nothing
            if status == GateStatus.DECIDED:
                return _Checked(task, deletion, mark)
            if status == GateStatus.TAMPERED:
                if reopen:
                    store = SqliteStore(conn, self._clock)
                    verify_decided(store, self._clock, key, home=path, task_id=task.id)
                else:
                    reopens = would_reopen(conn, key, task.id, home=path)
        except OSError as error:
            _log_unchecked(task.id, error)
            return nothing

        # The check may have changed the task, and so may another connection.
        row = conn.execute(f"{_STATUS} WHERE id = ?", (task.id,)).fetchone()
        if row is None:
            return nothing
        task = replace(task, **_status(row), review_kept=True)
        if task.purged_at is not None:  # another sweep was first
            return nothing
        if task.state is not TaskState.DONE and status != GateStatus.TAMPERED:
            return nothing
        again = () if reopens else plan(Snapshot(tasks=(task,)), self._retention, now)
        return _Checked(task, again[0] if again else None, kept=status)

    def _record(
        self, conn: sqlite3.Connection, check: _Checked, kind: str, size: int, now: int
    ) -> bool:
        """Write down the deletion before it happens. False if the task no longer allows it.

        A purge that has begun already has its audit row and its ``purged_at``.
        """
        task = check.task
        if task is None:
            return self._record_cache(conn, size, now)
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
                if _needs_decision(task) and not self._is_unchanged(conn, check):
                    return False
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

    def _record_cache(self, conn: sqlite3.Connection, size: int, now: int) -> bool:
        """``_record`` for an entry of the cache. Only the leases are looked at again."""
        with transaction(conn):
            (leases,) = conn.execute(_ANY_LEASE).fetchone()
            if leases:
                return False
            append_audit(
                conn,
                at=now,
                task_id=None,
                actor="sweep",
                action="deleted",
                meta={"kind": "cache", "bytes": size},
            )
        return True

    def _is_unchanged(self, conn: sqlite3.Connection, check: _Checked) -> bool:
        """Whether the decision was found intact and nothing of it has changed since."""
        try:
            return decision_mark(conn, check.task.id, home=self._home) == check.mark
        except OSError as error:
            _log_unchecked(check.task.id, error)
            return False

    def _warn_if_too_large(self, home: int | None) -> None:
        total = sum(self._size(home, name) for name in ("tasks", "evidence", "cache"))
        if total > self._retention["total_cap_gb"] * GB:
            log("over total_cap_gb: nothing is deleted for that: unpin, decide or cancel tasks")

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
                if deletion.kind == "cache" and not name.startswith(HALF_DELETED):
                    # What is half deleted has a new mtime. By this name, the next sweep ends it.
                    aside = HALF_DELETED + secrets.token_hex(8)
                    os.rename(name, aside, src_dir_fd=parent, dst_dir_fd=parent)
                    name = aside
                remove_entry(parent, name)
        except FileNotFoundError:  # its folder has gone, and the path with it
            return True
        except OSError as error:
            reason = _reason(error)
            of_task = "" if deletion.task_id is None else f" of task {deletion.task_id}"
            log(f"{deletion.kind}{of_task} failed: {reason}: will try again")
            return False
        return True


def _needs_decision(task: TaskFolders) -> bool:
    """Whether a purge of the task may only begin with an intact decision."""
    return task.state is TaskState.DONE and task.purged_at is None


def _why_kept(task_id: int, status: str) -> str:
    """The log's line for a task that isn't purged because of its gate status."""
    if status == UNVERIFIED:
        decide = f"evalwright approve {task_id} or reject {task_id}"
        advice = f"put the right key back, or decide again with {decide}"
    else:
        advice = f"look with evalwright show {task_id}"
    return f"task {task_id} is kept: its decision is {status.upper()}: {advice}"


def _log_unchecked(task_id: int, error: OSError) -> None:
    reason = _reason(error)
    log(f"task {task_id} is kept: its decision can't be checked: {reason}: will try again")


def _reason(error: OSError) -> str:
    """Only the name of the errno: the message and the path may hold a name from the task."""
    return errno.errorcode.get(error.errno, type(error).__name__)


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


def _is_at(home: int | None, path: Path) -> bool:
    """Whether the open ``home`` is still the folder at ``path``."""
    try:
        return home is not None and os.path.samestat(os.fstat(home), os.stat(path))
    except FileNotFoundError:
        return False


@contextmanager
def _open_inside(home: int | None, path: str) -> Iterator[int]:
    """The open folder at ``path``, such as "tasks/7", under the open ``home``. "" is the home.

    Opens one folder after the other, so a symlink anywhere below the home is an ``OSError``. In a
    missing home, every path is missing.
    """
    if home is None:  # as a ``dir_fd`` it would mean the working directory
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT))
    folder = os.dup(home)
    try:
        for name in path.split("/") if path else ():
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


def _cache_entries(home: int | None) -> tuple[tuple[str, int, int], ...]:
    """The name, mtime and bytes of each entry of ``cache/``, which is opened as in ``_names``."""
    entries = []
    with suppress(FileNotFoundError), _open_inside(home, "cache") as folder:
        for name in os.listdir(folder):
            with suppress(FileNotFoundError):  # it has vanished meanwhile
                size = size_of(folder, name)
                status = os.stat(name, dir_fd=folder, follow_symlinks=False)
                entries.append((name, status.st_mtime_ns // 10**9, size))
    return tuple(entries)


def _task_entries(home: int | None, name: str) -> frozenset[str]:
    try:
        return _names(home, f"tasks/{name}")
    except OSError:  # a link, a file or a folder without permissions
        return frozenset()
