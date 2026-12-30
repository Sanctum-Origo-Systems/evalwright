"""The preflight check ``earlier_review``: the last accepted review of the same change.

SPEC.md#source-drivers. It writes ``work/earlier_review.json``, so it goes after ``fetch_source``,
which empties ``work/``.
"""

import hashlib
import json
import sqlite3
from pathlib import Path

from evalwright.classes.checks import (
    NO_EARLIER_REVIEW,
    EarlierReview,
    earlier_review_json,
    read_review,
)
from evalwright.core.types import Check, DecisionKind, GateStatus, Task, TaskLabel, TaskState
from evalwright.daemon.gates import decision_status
from evalwright.daemon.log import log
from evalwright.security.labels import rank
from evalwright.worker.folders import UnsafeOutputError, read_class_output

_CHECK = "earlier_review"  # data.check
_CLASS = "mr_review"
_REVIEW_JSON = "review.json"
_USED = (DecisionKind.ACCEPTED, DecisionKind.EDITED)


def earlier_review(
    task: Task, path: Path, *, conn: sqlite3.Connection, public_key: str, home: Path
) -> Check:
    """Write ``work/earlier_review.json`` in the task folder ``path``, also if there is no review.

    Decisions are checked with ``public_key``, in the config form. ``home`` is the evalwright home,
    which has the task folders. Nothing is written to the database, so no gate is reopened. The
    caller must have no transaction open on ``conn``.
    """
    try:
        data = earlier_review_json(_find(task, conn, public_key, home))
    except OSError:
        return Check(False, _CHECK, "the earlier reviews can't be checked")
    try:
        with open(path / "work" / "earlier_review.json", "xb") as file:  # x follows no link
            file.write(data)
    except OSError:
        return Check(False, _CHECK, "the earlier review can't be written to the work folder")
    return Check(True, _CHECK, "")


def _find(task: Task, conn: sqlite3.Connection, public_key: str, home: Path) -> EarlierReview:
    """The newest earlier review that may be used. Raises ``OSError`` if it can't tell."""
    # The runs of an eval must not know of each other.
    if task.class_ != _CLASS or task.source is None or task.eval_run_id is not None:
        return NO_EARLIER_REVIEW
    # All rows at once: decision_status() begins a transaction, which an open query would be in.
    rows = conn.execute(
        "SELECT id, label FROM tasks WHERE source_key = ? AND class = ? AND id < ? "
        "AND eval_run_id IS NULL AND state = ? AND purged_at IS NULL ORDER BY id DESC",
        (task.source_key, _CLASS, task.id, TaskState.DONE),
    ).fetchall()
    for task_id, label in rows:
        if decision_status(conn, public_key, task_id, home=home) != GateStatus.DECIDED:
            continue
        review = _signed_review(conn, task_id, task.source, home)
        if review is None:
            continue
        if rank(TaskLabel(label)) > rank(task.label):
            # The endpoint was chosen for the new task's label, so it must not see this one.
            log(
                f"task {task.id}: the earlier review of task {task_id} is not used: "
                "its label is higher"
            )
            continue
        return review
    return NO_EARLIER_REVIEW


def _signed_review(
    conn: sqlite3.Connection, task_id: int, source: str, home: Path
) -> EarlierReview | None:
    """The task's review if it was accepted, is as it was signed and is a review of ``source``.

    The task's decision must be intact. Raises ``OSError`` if the file can't be read.
    """
    row = conn.execute(
        "SELECT approvals.decision, approvals.payload FROM gates "
        "JOIN approvals ON approvals.id = gates.approval_id "
        "WHERE gates.task_id = ? ORDER BY gates.id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    decision, payload = row
    if decision not in _USED:
        return None
    try:
        raw = read_class_output(home / "tasks" / str(task_id), _REVIEW_JSON)
    except (UnsafeOutputError, FileNotFoundError):  # the latter: it was purged just now
        return None
    # The file may have changed since its decision was checked, so these bytes are hashed too.
    signed = json.loads(payload)["artifacts"].get(_REVIEW_JSON)
    if raw is None or hashlib.sha256(raw).hexdigest() != signed:
        return None
    return read_review(raw, source, task_id)
