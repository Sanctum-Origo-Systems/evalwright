"""What ``eval.run`` adds and ``eval.report`` returns (SPEC.md#replayed-eval-runs)."""

import sqlite3
from collections.abc import Mapping
from pathlib import Path

from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TERMINAL_STATES, AttemptState, TaskState
from evalwright.daemon.replays import REPLAY, REPLAY_DIR, fixture_name, recorded_version
from evalwright.daemon.rpc import InvalidParamsError
from evalwright.daemon.tasks import insert_task_in, label_of
from evalwright.drivers.registry import DRIVERS, find
from evalwright.store.repo import append_audit, transaction

_RUN_PARAMS = frozenset({"mode", "auth"})
_REPORT_PARAMS = frozenset({"eval_run_id", "auth"})
_MAX_ID = 2**63 - 1  # SQLite's largest integer

_SUITE = "mvp-v1"
_K = 3  # how often each fixture runs
_SOURCE = "fixture://mr-none-check"  # the only fixture with a recording so far


def start_eval_run(
    conn: sqlite3.Connection,
    clock: Clock,
    home: Path,
    params: Mapping[str, object],
    *,
    owner: str,
    replay_dir: Path = REPLAY_DIR,
) -> dict[str, object]:
    """Add an eval run that replays, with its tasks, and return ``eval_run_id`` and ``task_ids``.

    All of it is one transaction. After an error no row is left, but the folder of a task may be,
    as after a ``task.add`` that failed.

    Raises, writing nothing, ``InvalidParamsError`` for params it can't use, and
    ``PREFLIGHT_FAILED`` if there is no recording.
    """
    if params.keys() - _RUN_PARAMS:
        # The message doesn't name the key, which may be any text.
        raise InvalidParamsError("a param is not one of mode and auth")
    if params.get("mode") != REPLAY:
        raise InvalidParamsError(f"mode is not {REPLAY}")
    version = recorded_version(_SOURCE, replay_dir)
    derived = label_of(_SOURCE, find(DRIVERS, _SOURCE), rules=())
    with transaction(conn):
        now = clock.now()  # read under the write lock, which may take a while to get
        eval_run_id = conn.execute(
            "INSERT INTO eval_runs (mode, suite, k, endpoint, harness_version, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (REPLAY, _SUITE, _K, REPLAY, version, now),
        ).lastrowid
        meta = {
            "eval_run_id": eval_run_id,
            "mode": REPLAY,
            "suite": _SUITE,
            "k": _K,
            "fixtures": [fixture_name(_SOURCE)],
        }
        append_audit(conn, at=now, task_id=None, actor="user", action="eval_started", meta=meta)
        task_ids = [
            insert_task_in(
                conn,
                home,
                at=now,
                owner=owner,
                source=_SOURCE,
                spec=b"",
                derived=derived,
                eval_run_id=eval_run_id,
            )
            for _ in range(_K)
        ]
    return {"eval_run_id": eval_run_id, "task_ids": task_ids}


def eval_report(conn: sqlite3.Connection, params: Mapping[str, object]) -> dict[str, object]:
    """The eval run so far: ``eval_run_id``, ``mode``, ``k``, ``passed`` and ``graders``.

    ``passed`` is None until every task is in a terminal state. It is strict: a task that failed or
    was cancelled fails the run. So does a grader without a passing row for each task, from a last
    attempt that ended ``ok``, and a run without any grade.

    Each entry of ``graders`` is a grader's name with its ``fixture``, how many tasks it ``passed``
    and how many are ``counted``: those that are over.

    Raises ``InvalidParamsError`` for params it can't use and ``NOT_FOUND`` for an unknown run.
    """
    if params.keys() - _REPORT_PARAMS:
        raise InvalidParamsError("a param is not one of eval_run_id and auth")
    eval_run_id = params.get("eval_run_id")
    if type(eval_run_id) is not int:  # True is an instance of int too
        raise InvalidParamsError("eval_run_id is not a whole number")
    run = None
    if 0 < eval_run_id <= _MAX_ID:  # Python can't pass SQLite a larger one
        run = conn.execute("SELECT mode, k FROM eval_runs WHERE id = ?", (eval_run_id,)).fetchone()
    if run is None:
        raise EvalwrightError(ErrorCode.NOT_FOUND, "there is no such eval run")
    # One query, so that the states and the grades are those of the same moment.
    rows = conn.execute(
        "SELECT tasks.id, tasks.source, tasks.state, attempts.state, "
        "grader_results.grader, grader_results.passed FROM tasks "
        "LEFT JOIN attempts ON attempts.task_id = tasks.id "
        "AND attempts.n = (SELECT max(n) FROM attempts WHERE task_id = tasks.id) "
        "LEFT JOIN grader_results ON grader_results.attempt_id = attempts.id "
        "WHERE tasks.eval_run_id = ? ORDER BY tasks.id, grader_results.id",
        (eval_run_id,),
    ).fetchall()
    ended: dict[str, set[int]] = {}  # the tasks that are over, by fixture
    passes: dict[tuple[str, str], int] = {}  # by fixture and grader, in the order they ran
    for task_id, source, state, attempt_state, grader, grade in rows:
        fixture = fixture_name(source)
        over = ended.setdefault(fixture, set())
        if state in TERMINAL_STATES:
            over.add(task_id)
        if grader is not None:
            valid = state == TaskState.GRADED and attempt_state == AttemptState.OK
            passes.setdefault((fixture, grader), 0)
            passes[fixture, grader] += valid and grade == 1
    graders = [
        {"fixture": fixture, "grader": grader, "passed": count, "counted": len(ended[fixture])}
        for (fixture, grader), count in passes.items()
    ]
    passed = None
    if all(state in TERMINAL_STATES for _, _, state, *_ in rows):
        passed = bool(graders) and all(entry["passed"] == entry["counted"] for entry in graders)
    mode, k = run
    return {
        "eval_run_id": eval_run_id,
        "mode": mode,
        "k": k,
        "passed": passed,
        "graders": graders,
    }
