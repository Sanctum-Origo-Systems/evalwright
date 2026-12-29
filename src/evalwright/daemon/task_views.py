"""Reading tasks: what ``task.list`` and ``task.show`` return.

SPEC.md#task-lifecycle. Both return metadata only. Nothing here writes, and no file is opened: the
paths and sizes of a task's files are those in the store. The paths of its spec and of its evidence
folders are left out, and so is every hash. The server verifies the task's stored gate decisions
with ``gates.verify_decided`` before it calls ``show_task``.
"""

import re
import sqlite3
import unicodedata
from collections.abc import Iterable, Mapping

from evalwright.adapters.redact import redact_args
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import GateStatus, TaskState
from evalwright.daemon.gates import gate_status
from evalwright.daemon.identities import find_tokens
from evalwright.daemon.rpc import InvalidParamsError

_LIST_PARAMS = frozenset({"state", "limit", "auth"})
_SHOW_PARAMS = frozenset({"task_id", "auth"})
_MAX_INTEGER = 2**63 - 1  # SQLite's largest

_LIST_COLUMNS = (
    "id",
    "class",
    "template",
    "source",
    "label",
    "state",
    "pinned",
    "created_at",
    "finished_at",
    "purged_at",
)
_SHOW_COLUMNS = (*_LIST_COLUMNS, "not_before", "fail_code", "fail_reason")
_ATTEMPT_COLUMNS = (
    "id",
    "n",
    "state",
    "error_code",
    "terminal_reason",
    "endpoint",
    "harness",
    "harness_version",
    "model",
    "started_at",
    "ended_at",
    "duration_ms",
    "num_turns",
    "input_tokens",
    "output_tokens",
    "cost_usd",
)

# An unfinished sequence ends at the first character that can't be part of it.
_ANSI_ESCAPE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]?"  # CSI: colours and cursor moves
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?"  # OSC: titles and links
    r"|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?:\x1b\\|\x9c)?"  # DCS, SOS, PM and APC
    r"|\x1b[ -/]*[0-~]?"  # the short ones
)
_BREAK_OR_TAB = re.compile(r"\r\n|[\t\n\v\f\r\x85\u2028\u2029]")


def list_tasks(conn: sqlite3.Connection, params: Mapping[str, object]) -> dict[str, object]:
    """``{"tasks": [...]}``, the newest first, of one ``state`` and at most ``limit`` if given.

    ``attempts`` is the number of the task's attempts here, not the list that ``task.show`` has.

    Raises ``InvalidParamsError`` for params it can't use.
    """
    if params.keys() - _LIST_PARAMS:
        # The message doesn't name the key, which may be any text.
        raise InvalidParamsError("a param is not one of state, limit and auth")
    state, limit = params.get("state"), params.get("limit")
    if state is not None and state not in list(TaskState):  # a list: state may not be hashable
        raise InvalidParamsError("state is not a task state")
    if limit is None:
        limit = _MAX_INTEGER
    elif type(limit) is not int or not 0 <= limit <= _MAX_INTEGER:  # True is an int too
        raise InvalidParamsError("limit is not a whole number from 0")
    # The rows are counted because nothing writes the column tasks.attempts.
    rows = conn.execute(
        f"SELECT {', '.join(_LIST_COLUMNS)}, "
        "(SELECT count(*) FROM attempts WHERE attempts.task_id = tasks.id) "
        "FROM tasks WHERE ? IS NULL OR state = ? ORDER BY id DESC LIMIT ?",
        (state, state, limit),
    )
    return {"tasks": [_task((*_LIST_COLUMNS, "attempts"), row) for row in rows]}


def shown_task_id(params: Mapping[str, object]) -> int:
    """The ``task_id`` that the params of ``task.show`` name. There may be no such task.

    Raises ``InvalidParamsError`` for params it can't use.
    """
    if params.keys() - _SHOW_PARAMS:
        raise InvalidParamsError("a param is not one of task_id and auth")
    task_id = params.get("task_id")
    if type(task_id) is not int:  # True is an instance of int too
        raise InvalidParamsError("task_id is not a whole number")
    return task_id


def show_task(
    conn: sqlite3.Connection,
    params: Mapping[str, object],
    statuses: Mapping[int, str],
    *,
    public_key: str,
) -> dict[str, object]:
    """One task with its attempts, latest status line, gate status, decision and files.

    ``statuses`` holds the latest status of each attempt by ID, as the harness sent it. The gate
    status is the one from ``gates.gate_status`` with ``public_key``, the owner's in the config: no
    signature is checked here. ``decision`` and ``decided_at`` are None unless that status is
    ``decided``. A value the task doesn't have is None.

    Raises ``InvalidParamsError`` for params it can't use and ``NOT_FOUND`` for an unknown task.
    """
    task_id = shown_task_id(params)
    conn.execute("BEGIN")  # so that every query sees the same moment, without the write lock
    try:
        return _show(conn, task_id, statuses, public_key)
    finally:
        conn.execute("ROLLBACK")


def clean_status(text: str) -> str:
    """The harness's ``text`` as one line without escape sequences or other control characters.

    Redact secrets after this, not before: an escape sequence in the middle of a token hides it
    from the scanner.
    """
    text = _BREAK_OR_TAB.sub(" ", _ANSI_ESCAPE.sub("", text))
    return "".join(char for char in text if not unicodedata.category(char).startswith("C"))


def _show(
    conn: sqlite3.Connection, task_id: int, statuses: Mapping[int, str], public_key: str
) -> dict[str, object]:
    row = None
    if 0 < task_id <= _MAX_INTEGER:  # Python can't pass SQLite a larger one
        row = conn.execute(
            f"SELECT {', '.join(_SHOW_COLUMNS)} FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
    if row is None:
        raise EvalwrightError(ErrorCode.NOT_FOUND, "there is no such task")
    attempts = [
        _attempt(conn, attempt)
        for attempt in conn.execute(
            f"SELECT {', '.join(_ATTEMPT_COLUMNS)} FROM attempts WHERE task_id = ? ORDER BY n",
            (task_id,),
        )
    ]
    artifacts = conn.execute(
        "SELECT path, bytes FROM artifacts WHERE task_id = ? ORDER BY path", (task_id,)
    )
    status = gate_status(conn, public_key, task_id)
    decision, decided_at = None, None
    if status == GateStatus.DECIDED:  # a tampered or unverified decision doesn't count
        decision, decided_at = _newest_decision(conn, task_id)
    return _task(_SHOW_COLUMNS, row) | {
        "attempts": attempts,
        "status_line": _status_line(conn, task_id, attempts, statuses),
        "gate_status": status,
        "decision": decision,
        "decided_at": decided_at,
        "files": _files(artifacts),
    }


def _newest_decision(conn: sqlite3.Connection, task_id: int) -> tuple[str | None, int | None]:
    """The decision that the task's newest gate names, and its time. Both None without one."""
    row = conn.execute(
        "SELECT approvals.decision, gates.decided_at FROM gates "
        "JOIN approvals ON approvals.id = gates.approval_id "
        "WHERE gates.id = (SELECT max(id) FROM gates WHERE task_id = ?)",
        (task_id,),
    ).fetchone()
    return row or (None, None)


def _task(columns: tuple[str, ...], row: tuple) -> dict[str, object]:
    task = dict(zip(columns, row, strict=True))
    return {"task_id": task.pop("id")} | task | {"pinned": bool(task["pinned"])}


def _attempt(conn: sqlite3.Connection, row: tuple) -> dict[str, object]:
    attempt = dict(zip(_ATTEMPT_COLUMNS, row, strict=True))
    attempt_id = attempt.pop("id")
    evidence = conn.execute(
        "SELECT path, bytes FROM evidence_files WHERE attempt_id = ? ORDER BY path", (attempt_id,)
    )
    return {"attempt_id": attempt_id} | attempt | {"files": _files(evidence)}


def _files(rows: Iterable[tuple[str, int]]) -> list[dict[str, object]]:
    return [{"path": path, "bytes": size} for path, size in rows]


def _status_line(
    conn: sqlite3.Connection,
    task_id: int,
    attempts: list[dict[str, object]],
    statuses: Mapping[int, str],
) -> str | None:
    """The latest attempt's status, cleaned and redacted, or None if it has none or has ended."""
    if not attempts or attempts[-1]["terminal_reason"] is not None:
        return None
    text = statuses.get(attempts[-1]["attempt_id"])
    if text is None:
        return None
    line = clean_status(text)
    # The harness can read its bridge token, which has none of the shapes the scanner knows.
    rows = conn.execute(
        "SELECT token_hash FROM identities WHERE task_id = ? AND token_hash IS NOT NULL",
        (task_id,),
    )
    hashes = {token_hash for (token_hash,) in rows}
    return redact_args(line, hashes | find_tokens(line, hashes))
