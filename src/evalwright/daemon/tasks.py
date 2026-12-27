"""Adding a task: what ``task.add`` checks, writes to the store and puts in the task folder.

SPEC.md#task-lifecycle and SPEC.md#labels-and-endpoints. The spec's text is only ever in
``spec.md``. The store holds that file's path and sha256.
"""

import hashlib
import shutil
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path

from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import LabelReason, TaskLabel
from evalwright.daemon.preflight import DRIVERS
from evalwright.daemon.rpc import InvalidParamsError
from evalwright.drivers.base import SourceDriver
from evalwright.store.repo import append_audit, insert_task_row, transaction

_CLASS = "mr_review"  # the only class and template so far
_TEMPLATE = "mr"
_ACTOR = "user"


def add_task(
    conn: sqlite3.Connection,
    clock: Clock,
    home: Path,
    params: Mapping[str, object],
    *,
    owner: str,
    drivers: Sequence[SourceDriver] = DRIVERS,
) -> dict[str, object]:
    """Queue a task and return its ``task_id`` and ``label``.

    ``spec.md`` is exactly the ``text`` in UTF-8, so it is empty without one. The rows and the
    task folder are made together: after any error, neither is left.

    Raises ``InvalidParamsError``, before writing anything, for params it can't use. Raises
    ``INVALID_STATE`` if the new task's folder already exists, which is then left as it is.
    """
    source, driver = _source(params, drivers)
    spec = _spec(params.get("text"))
    # Asked before the transaction, because a driver may take a while to answer.
    is_public = driver.visibility(source) == "public"
    label = TaskLabel.PUBLIC if is_public else TaskLabel.PRIVATE
    rule = "proof:public" if is_public else "unknown"
    made = None
    try:
        with transaction(conn):
            now = clock.now()  # read under the write lock, which may take a while to get
            task_id = insert_task_row(
                conn,
                at=now,
                owner=owner,
                class_=_CLASS,
                template=_TEMPLATE,
                spec_path="",  # it holds the task's ID, so it is set below
                spec_sha256=hashlib.sha256(spec).hexdigest(),
                label=label,
                source=source,
                source_key=source,
            )
            folder = home / "tasks" / str(task_id)
            _make_folder(folder)
            made = folder
            spec_path = folder / "spec.md"
            spec_path.write_bytes(spec)
            conn.execute("UPDATE tasks SET spec_path = ? WHERE id = ?", (str(spec_path), task_id))
            conn.execute(
                "INSERT INTO labels (task_id, to_label, reason, rule, at) VALUES (?, ?, ?, ?, ?)",
                (task_id, label, LabelReason.DERIVED, rule, now),
            )
            for action, meta in (("queued", {}), ("label_set", {"label": label, "rule": rule})):
                append_audit(conn, at=now, task_id=task_id, actor=_ACTOR, action=action, meta=meta)
    except BaseException:
        # Out here, so that a failed commit is covered too. If the folder stayed, the next task
        # would get the same ID and find it there.
        if made is not None:
            shutil.rmtree(made, ignore_errors=True)
        raise
    return {"task_id": task_id, "label": label}


def _source(
    params: Mapping[str, object], drivers: Sequence[SourceDriver]
) -> tuple[str, SourceDriver]:
    """The source and the first driver that handles it, once class and template are checked."""
    if params.get("class") != _CLASS:
        raise InvalidParamsError(f"class is not {_CLASS}")
    if params.get("template") != _TEMPLATE:
        raise InvalidParamsError(f"template is not {_TEMPLATE}")
    source = params.get("source")
    if not isinstance(source, str):
        raise InvalidParamsError("source is not a string")
    driver = next((driver for driver in drivers if driver.handles(source)), None)
    if driver is None:
        raise InvalidParamsError("no driver handles the source")
    return source, driver


def _spec(text: object) -> bytes:
    if text is None:
        return b""
    if not isinstance(text, str):
        raise InvalidParamsError("text is not a string")
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:  # a JSON string may hold a lone surrogate
        raise InvalidParamsError("text is not valid Unicode") from None


def _make_folder(folder: Path) -> None:
    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        raise EvalwrightError(
            ErrorCode.INVALID_STATE,
            f"the task folder tasks/{folder.name} already exists",
            {"hint": "move it out of the evalwright home, then add the task again"},
        ) from None
