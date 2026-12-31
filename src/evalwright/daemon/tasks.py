"""What ``task.add``, ``task.cancel`` and ``task.pin`` check and write.

SPEC.md#task-lifecycle, SPEC.md#labels-and-endpoints and SPEC.md#retention. The spec's text is only
ever in ``spec.md`` in the task folder. The store holds that file's path and sha256.
``evals.py`` adds the tasks of an eval run with ``insert_task_in``.
"""

import hashlib
import os
import sqlite3
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit

from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import GateStatus, LabelReason, TaskState
from evalwright.daemon.rpc import InvalidParamsError
from evalwright.drivers.base import SourceDriver, Visibility
from evalwright.drivers.fixture import FixtureDriver
from evalwright.drivers.github import GitHubDriver
from evalwright.drivers.registry import DRIVERS, find
from evalwright.security.labels import Derived, derive, host_label
from evalwright.store.repo import append_audit, apply_transition, insert_task_row, transaction

_CLASS = "mr_review"  # the only class and template so far
_TEMPLATE = "mr"
_ACTOR = "user"
_PARAMS = frozenset({"class", "template", "source", "text", "auth"})
_CANCEL_PARAMS = frozenset({"task_id", "auth"})
_PIN_PARAMS = frozenset({"task_id", "pinned", "auth"})
_MAX_ID = 2**63 - 1  # SQLite's largest integer


def add_task(
    conn: sqlite3.Connection,
    clock: Clock,
    home: Path,
    params: Mapping[str, object],
    *,
    owner: str,
    rules: Sequence[Mapping[str, object]],
    drivers: Sequence[SourceDriver] = DRIVERS,
) -> dict[str, object]:
    """Queue a task and return its ``task_id`` and ``label``.

    ``rules`` are the config's ``labels.rules``. The driver is asked for the source's visibility
    only when no host rule decides the label.

    ``spec.md`` is exactly the ``text`` in UTF-8, so it is empty without one. After an error no
    row is left. The folder may be, for example after a failed commit or when the daemon was
    stopped. The next task gets the same ID and replaces it.

    Raises ``InvalidParamsError``, before writing anything, for params it can't use, for a fixture
    that can't be served and for a pull request on GitHub that can't be read. Raises
    ``INVALID_STATE`` if anything but such a leftover is where the new task's folder goes, which is
    then left as it is.
    """
    if params.keys() - _PARAMS:
        # The message doesn't name the key, which may be any text.
        raise InvalidParamsError("a param is not one of class, template, source, text and auth")
    source, driver = _source(params, drivers)
    spec = _spec(params.get("text"))
    # Only these two. The probe of another driver may take as long as the CLI waits for an answer.
    if isinstance(driver, FixtureDriver):
        _probe(driver, source, "the fixture can't be served")
    elif isinstance(driver, GitHubDriver):
        _probe(driver, source, "the pull request can't be read")
    # Before the transaction, because a driver may take a while to answer.
    derived = label_of(source, driver, rules=rules)
    with transaction(conn):
        now = clock.now()  # read under the write lock, which may take a while to get
        task_id = insert_task_in(
            conn, home, at=now, owner=owner, source=source, spec=spec, derived=derived
        )
    return {"task_id": task_id, "label": derived.label}


def label_of(
    source: str, driver: SourceDriver, *, rules: Sequence[Mapping[str, object]]
) -> Derived:
    """The label of a new task with this canonical source. It may ask the driver, so it may block.

    ``rules``, and when the driver is asked, are as for ``add_task``.
    """
    matched = host_label(_host(source), rules)
    return derive(matched, "unknown" if matched else _visibility(driver, source))


def insert_task_in(
    conn: sqlite3.Connection,
    home: Path,
    *,
    at: int,
    owner: str,
    source: str,
    spec: bytes,
    derived: Derived,
    eval_run_id: int | None = None,
) -> int:
    """Add a queued task with its folder, label and audit rows, and return its ID.

    It is part of the caller's transaction on ``conn``, and committing is up to the caller. If it
    raises, the caller must roll back. Raises ``INVALID_STATE`` as ``add_task`` does, and
    ``RuntimeError`` if no transaction is open.
    """
    label, rule = derived.label, derived.rule
    task_id = insert_task_row(
        conn,
        at=at,
        owner=owner,
        class_=_CLASS,
        template=_TEMPLATE,
        spec_path="",  # it holds the task's ID, so it is set below
        spec_sha256=hashlib.sha256(spec).hexdigest(),
        label=label,
        source=source,
        source_key=source,
        eval_run_id=eval_run_id,
    )
    folder = home / "tasks" / str(task_id)
    _remove_leftover(folder)
    _make_folder(folder)
    try:
        spec_path = folder / "spec.md"
        _write_synced(spec_path, spec)
        conn.execute("UPDATE tasks SET spec_path = ? WHERE id = ?", (str(spec_path), task_id))
        conn.execute(
            "INSERT INTO labels (task_id, to_label, reason, rule, at) VALUES (?, ?, ?, ?, ?)",
            (task_id, label, LabelReason.DERIVED, rule, at),
        )
        for action, meta in (("queued", {}), ("label_set", {"label": label, "rule": rule})):
            append_audit(conn, at=at, task_id=task_id, actor=_ACTOR, action=action, meta=meta)
    except BaseException:
        # Only under the write lock: without it, another call may have got the same ID and
        # made its own folder here. Some errors make SQLite roll back, and so unlock, by itself.
        if conn.in_transaction:
            _remove_leftover(folder)
        raise
    return task_id


def cancel_task(
    conn: sqlite3.Connection, clock: Clock, params: Mapping[str, object]
) -> dict[str, object]:
    """Cancel a task, close its gate if it waits at one, and return its ``task_id`` and ``state``.

    A running attempt keeps its lease and both tokens: its runner learns of the cancel at its next
    heartbeat, and needs them to finish the attempt.

    Raises, writing nothing, ``InvalidParamsError`` for params it can't use, ``NOT_FOUND`` for an
    unknown task and ``INVALID_STATE`` for one in a terminal state.
    """
    if params.keys() - _CANCEL_PARAMS:
        raise InvalidParamsError("a param is not one of task_id and auth")
    task_id = _task_id(params)
    with transaction(conn):
        now = clock.now()  # read under the write lock, which may take a while to get
        state = TaskState(_read(conn, task_id, "state")[0])
        apply_transition(
            conn,
            at=now,
            task_id=task_id,
            expected=state,
            new=TaskState.CANCELLED,
            actor=_ACTOR,
            action="cancelled",
            meta={},
        )
        if state is TaskState.WAITING_GATE:
            _close_gate(conn, task_id, now)
    return {"task_id": task_id, "state": TaskState.CANCELLED}


def pin_task(
    conn: sqlite3.Connection, clock: Clock, params: Mapping[str, object]
) -> dict[str, object]:
    """Pin or unpin a task, whatever its state, and return its ``task_id`` and ``pinned``.

    A pinned task is kept until it is unpinned. One that already is what was asked for gets the
    same answer, and nothing is written. Unpinning deletes nothing: the next sweep decides that.

    Raises, writing nothing, ``InvalidParamsError`` for params it can't use, ``NOT_FOUND`` for an
    unknown task and ``INVALID_STATE`` for pinning one that was purged.
    """
    if params.keys() - _PIN_PARAMS:
        raise InvalidParamsError("a param is not one of task_id, pinned and auth")
    task_id = _task_id(params)
    pinned = params.get("pinned")
    if not isinstance(pinned, bool):
        raise InvalidParamsError("pinned is not true or false")
    with transaction(conn):
        now = clock.now()  # read under the write lock, which may take a while to get
        was_pinned, purged_at = _read(conn, task_id, "pinned, purged_at")
        if pinned and purged_at is not None:
            raise EvalwrightError(ErrorCode.INVALID_STATE, "its files were deleted")
        if pinned != bool(was_pinned):
            conn.execute("UPDATE tasks SET pinned = ? WHERE id = ?", (int(pinned), task_id))
            action = "pinned" if pinned else "unpinned"
            append_audit(conn, at=now, task_id=task_id, actor=_ACTOR, action=action, meta={})
    return {"task_id": task_id, "pinned": pinned}


def _task_id(params: Mapping[str, object]) -> int:
    task_id = params.get("task_id")
    if type(task_id) is not int:  # True is an instance of int too
        raise InvalidParamsError("task_id is not a whole number")
    return task_id


def _read(conn: sqlite3.Connection, task_id: int, columns: str) -> tuple:
    """These columns of the task's row. Raises ``NOT_FOUND`` for an unknown task."""
    row = None
    if 0 < task_id <= _MAX_ID:  # Python can't pass SQLite a larger one
        row = conn.execute(f"SELECT {columns} FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise EvalwrightError(ErrorCode.NOT_FOUND, "there is no such task")
    return row


def _close_gate(conn: sqlite3.Connection, task_id: int, now: int) -> None:
    """Close the gate that the task waits at, whether it is ``open`` or ``tampered``."""
    closed = conn.execute(
        "UPDATE gates SET status = ? WHERE task_id = ? AND status IN (?, ?) RETURNING id",
        (GateStatus.CLOSED, task_id, GateStatus.OPEN, GateStatus.TAMPERED),
    ).fetchall()
    for (gate_id,) in closed:
        append_audit(
            conn,
            at=now,
            task_id=task_id,
            actor=_ACTOR,
            action="gate_closed",
            meta={"gate_id": gate_id},
        )


def _source(
    params: Mapping[str, object], drivers: Sequence[SourceDriver]
) -> tuple[str, SourceDriver]:
    """The canonical source and the first driver that handles it.

    Class and template are checked first.
    """
    if params.get("class") != _CLASS:
        raise InvalidParamsError(f"class is not {_CLASS}")
    if params.get("template") != _TEMPLATE:
        raise InvalidParamsError(f"template is not {_TEMPLATE}")
    source = params.get("source")
    if not isinstance(source, str):
        raise InvalidParamsError("source is not a string")
    driver = find(drivers, source)
    if driver is None:
        # The message doesn't repeat the source, which may be any text.
        raise InvalidParamsError(
            "no driver handles the source: use fixture://<name>, "
            "the URL of a pull request on github.com, "
            "or of a merge request on a host in drivers.gitlab.hosts"
        )
    return driver.canonical(source), driver


def _probe(driver: SourceDriver, source: str, problem: str) -> None:
    """Raise ``InvalidParamsError`` with ``problem`` and the driver's hint if the probe fails."""
    check = driver.probe(source)
    if not check.ok:
        raise InvalidParamsError(f"{problem}: {check.hint}")


def _host(source: str) -> str | None:
    """The host of a canonical source, or None if it isn't on one, like a fixture."""
    url = urlsplit(source)
    return url.hostname if url.scheme == "https" else None


def _visibility(driver: SourceDriver, source: str) -> Visibility:
    """What the driver says, or ``unknown`` if it raises. The error may name the source, so it's
    dropped."""
    try:
        return driver.visibility(source)
    except Exception:
        return "unknown"


def _spec(text: object) -> bytes:
    if text is None:
        return b""
    if not isinstance(text, str):
        raise InvalidParamsError("text is not a string")
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:  # a JSON string may hold a lone surrogate
        raise InvalidParamsError("text is not valid Unicode") from None


def _remove_leftover(folder: Path) -> None:
    """Remove what a ``task.add`` that didn't commit left: a folder with at most a ``spec.md``.

    Call it under the write lock, with the folder of an ID that no committed row has. Anything
    else there stays, and so does a folder that can't be read or changed: ``_make_folder`` then
    refuses it.

    It works through open folder descriptors, so nothing in a symlink's target is deleted, even
    if the symlink takes the folder's place meanwhile.
    """
    with suppress(OSError), _open_folder(folder.parent) as parent:
        with _open_folder(folder.name, parent, os.O_NOFOLLOW) as opened:
            entries = os.listdir(opened)
            if entries == ["spec.md"]:
                status = os.stat("spec.md", dir_fd=opened, follow_symlinks=False)
                if not stat.S_ISREG(status.st_mode):
                    return
                os.unlink("spec.md", dir_fd=opened)
            elif entries:
                return
        os.rmdir(folder.name, dir_fd=parent)


@contextmanager
def _open_folder(path: Path | str, parent: int | None = None, flags: int = 0) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _make_folder(folder: Path) -> None:
    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        raise EvalwrightError(
            ErrorCode.INVALID_STATE,
            f"the task folder tasks/{folder.name} already exists",
            {"hint": "move it out of the evalwright home, then add the task again"},
        ) from None


def _write_synced(path: Path, data: bytes) -> None:
    """Make a file only the owner can read, and sync it, its folder and the folder above to disk.

    SQLite syncs its commit, so without this a power cut could leave a queued task with an empty
    ``spec.md``, or none.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with open(os.open(path, flags, 0o600), "wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    for folder in (path.parent, path.parent.parent):
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
