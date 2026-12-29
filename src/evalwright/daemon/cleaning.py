"""What ``clean.plan`` and ``clean.run`` return. SPEC.md#retention.

What is due, and the deletion itself, is up to the ``Sweep`` in ``retention/sweep.py``.
"""

import sqlite3
from collections.abc import Mapping

from evalwright.daemon.rpc import InvalidParamsError
from evalwright.retention.sweep import Sweep, SweepResult

_PARAMS = frozenset({"auth"})


def plan_clean(
    conn: sqlite3.Connection, sweep: Sweep, params: Mapping[str, object]
) -> dict[str, object]:
    """What a sweep would delete now: one entry per path, and the sum of their ``bytes``.

    Changes nothing. Raises ``InvalidParamsError`` for any param but ``auth``.
    """
    _check(params)
    result = sweep.planned(conn)
    deletions = [entry for entry, _ in _entries(result)]
    return _answer(result, deletions, sum(entry["bytes"] for entry in deletions))


def run_clean(
    conn: sqlite3.Connection, sweep: Sweep, params: Mapping[str, object]
) -> dict[str, object]:
    """Sweep now. The entries are as in ``plan_clean``, each with whether it ``failed``.

    The sum leaves out those that failed. Raises ``InvalidParamsError``, deleting nothing, for any
    param but ``auth``.
    """
    _check(params)
    result = sweep.run(conn)
    deletions = [entry | {"failed": failed} for entry, failed in _entries(result)]
    deleted = sum(entry["bytes"] for entry in deletions if not entry["failed"])
    return _answer(result, deletions, deleted)


def _check(params: Mapping[str, object]) -> None:
    if params.keys() - _PARAMS:
        raise InvalidParamsError("a param is not auth")


def _entries(result: SweepResult) -> list[tuple[dict[str, object], bool]]:
    """An entry for each path, in the order of the plan, and whether its deletion failed."""
    return [
        (
            {
                "kind": swept.deletion.kind,
                "task_id": swept.deletion.task_id,
                "path": path,
                "bytes": size,
            },
            failed,
        )
        for swept in result.swept
        for path, size, failed in zip(swept.deletion.paths, swept.sizes, swept.failed, strict=True)
    ]


def _answer(
    result: SweepResult, deletions: list[dict[str, object]], size: int
) -> dict[str, object]:
    return {
        "deletions": deletions,
        "bytes": size,
        "held_until": result.held_until,
        "kept": [{"task_id": task_id, "decision": status} for task_id, status in result.kept],
    }
