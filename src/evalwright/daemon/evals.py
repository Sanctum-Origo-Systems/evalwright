"""What ``eval.run`` adds and ``eval.report`` returns.

SPEC.md#replayed-eval-runs and SPEC.md#live-eval-runs.
"""

import json
import os
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

from evalwright.classes.loader import class_spec, prompt_sha256
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TERMINAL_STATES, AttemptState, TaskLabel, TaskState
from evalwright.daemon.replays import REPLAY, REPLAY_DIR, fixture_name, recorded_version
from evalwright.daemon.rpc import InvalidParamsError
from evalwright.daemon.tasks import insert_task_in, label_of
from evalwright.drivers.registry import DRIVERS, EVALS_DIR, find
from evalwright.security import endpoints
from evalwright.store.repo import append_audit, transaction

LIVE = "live"
"""The mode of an eval run in which the real harness reviews. Each attempt is paid for."""

_REPLAY_PARAMS = frozenset({"mode", "auth"})
_LIVE_PARAMS = frozenset({"mode", "paid_runs", "fixture", "endpoint", "auth"})
_REPORT_PARAMS = frozenset({"eval_run_id", "auth"})
_MAX_ID = 2**63 - 1  # SQLite's largest integer
_EVAL_FILES = "eval_files"  # data.check if there are no fixtures in evals/

_SUITE = "mvp-v1"
_K = 3  # how often each fixture runs
_CLASS = "mr_review"  # of every task that ``insert_task_in`` adds
_SOURCE = "fixture://mr-none-check"  # the only fixture with a recording so far


class _Plan(NamedTuple):
    """What an eval run is to add, once nothing speaks against it."""

    mode: str
    sources: Sequence[str]  # the fixtures, each of which runs ``_K`` times
    endpoint: str
    harness_version: str


def _no_endpoint(label: TaskLabel, class_: str) -> str:
    return endpoints.choose((), label, class_, lambda endpoint: False).id


def _no_named_endpoint(endpoint_id: str, label: TaskLabel, class_: str) -> str:
    return _no_endpoint(label, class_)


def start_eval_run(
    conn: sqlite3.Connection,
    clock: Clock,
    home: Path,
    params: Mapping[str, object],
    *,
    owner: str,
    replay_dir: Path = REPLAY_DIR,
    evals_dir: Path = EVALS_DIR,
    endpoint_ids: Sequence[str] = (),
    choose: Callable[[TaskLabel, str], str] = _no_endpoint,
    choose_named: Callable[[str, TaskLabel, str], str] = _no_named_endpoint,
    harness_version: Callable[[], str | None] = lambda: None,
) -> dict[str, object]:
    """Add an eval run with its tasks, and return ``eval_run_id`` and ``task_ids``.

    For a live run, the answer has its ``endpoint`` too. ``choose(label, class)`` returns the ID of
    that, or raises what ``security.endpoints.choose`` raises. If the param ``endpoint`` names one
    of ``endpoint_ids``, the IDs in the config, ``choose_named(ID, label, class)`` does so instead.
    By default there is none. After either, ``harness_version()`` is the version whose self-test it
    went by. A replay calls none of them.

    All of it is one transaction. After an error no row is left, but the folder of a task may be,
    as after a ``task.add`` that failed.

    Raises, writing nothing, ``InvalidParamsError`` for params it can't use, a wrong number of paid
    runs and an unknown endpoint included, ``PREFLIGHT_FAILED`` if there is no recording or no
    fixture, and what ``choose`` or ``choose_named`` raises.
    """
    mode = params.get("mode")
    if mode == REPLAY:
        _refuse_unknown(params, _REPLAY_PARAMS, "a param is not one of mode and auth")
        plan = _Plan(REPLAY, [_SOURCE], REPLAY, recorded_version(_SOURCE, replay_dir))
    elif mode == LIVE:
        plan = _live_plan(params, evals_dir, endpoint_ids, choose, choose_named, harness_version)
    else:
        raise InvalidParamsError(f"mode is not {LIVE} or {REPLAY}")
    labelled = [
        (source, label_of(source, find(DRIVERS, source), rules=())) for source in plan.sources
    ]
    with transaction(conn):
        now = clock.now()  # read under the write lock, which may take a while to get
        eval_run_id = conn.execute(
            "INSERT INTO eval_runs (mode, suite, k, endpoint, harness_version, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (plan.mode, _SUITE, _K, plan.endpoint, plan.harness_version, now),
        ).lastrowid
        meta = {
            "eval_run_id": eval_run_id,
            "mode": plan.mode,
            "suite": _SUITE,
            "k": _K,
            "fixtures": [fixture_name(source) for source in plan.sources],
        }
        if plan.mode == LIVE:
            meta["endpoint"] = plan.endpoint
            meta["prompt_sha256"] = prompt_sha256(class_spec(_CLASS))
        append_audit(conn, at=now, task_id=None, actor="user", action="eval_started", meta=meta)
        task_ids = [
            insert_task_in(
                conn,
                home,
                at=now,
                owner=owner,
                source=source,
                spec=b"",
                derived=derived,
                eval_run_id=eval_run_id,
            )
            for source, derived in labelled
            for _ in range(_K)
        ]
    result = {"eval_run_id": eval_run_id, "task_ids": task_ids}
    return result | {"endpoint": plan.endpoint} if plan.mode == LIVE else result


def _refuse_unknown(params: Mapping[str, object], known: frozenset[str], message: str) -> None:
    if params.keys() - known:
        raise InvalidParamsError(message)  # it doesn't name the key, which may be any text


def _live_plan(
    params: Mapping[str, object],
    evals_dir: Path,
    endpoint_ids: Sequence[str],
    choose: Callable[[TaskLabel, str], str],
    choose_named: Callable[[str, TaskLabel, str], str],
    harness_version: Callable[[], str | None],
) -> _Plan:
    """The checks of a live run. If more than one fails, the first one's error is raised."""
    message = "a param is not one of mode, paid_runs, fixture, endpoint and auth"
    _refuse_unknown(params, _LIVE_PARAMS, message)
    paid_runs = params.get("paid_runs")
    if "paid_runs" in params and type(paid_runs) is not int:  # True is an instance of int too
        raise InvalidParamsError("paid_runs is not a whole number")
    fixtures = _fixtures(evals_dir)
    if "fixture" in params:
        # Only a name from the list is used from here on, so no path and no URL gets any further.
        fixtures = [name for name in fixtures if name == params["fixture"]]
        if not fixtures:
            raise InvalidParamsError("fixture is not the name of a folder in evals/fixtures/")
    if "endpoint" in params:
        if params["endpoint"] not in endpoint_ids:
            raise InvalidParamsError("endpoint is not the ID of an endpoint in the config")
        endpoint = choose_named(params["endpoint"], TaskLabel.PUBLIC, _CLASS)
    else:
        endpoint = choose(TaskLabel.PUBLIC, _CLASS)
    needed = _K * len(fixtures)
    if paid_runs != needed:
        raise InvalidParamsError(
            f"{needed} paid runs on the endpoint {endpoint}: "
            f"to start them, add --paid-runs {needed}"
        )
    return _Plan(LIVE, [_source(name) for name in fixtures], endpoint, harness_version())


def _source(fixture: str) -> str:
    return f"fixture://{fixture}"


def _fixtures(evals_dir: Path) -> list[str]:
    """The names of the fixtures in ``evals_dir``, sorted. Raises ``PREFLIGHT_FAILED`` if none.

    A folder whose name can't be a fixture's, such as ``__pycache__``, doesn't count.
    """
    try:
        with os.scandir(evals_dir / "fixtures") as entries:
            folders = [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]
    except OSError:  # its text is dropped, as it holds a path
        folders = []
    fixtures = sorted(name for name in folders if find(DRIVERS, _source(name)) is not None)
    if not fixtures:
        raise EvalwrightError(
            ErrorCode.PREFLIGHT_FAILED,
            "there are no fixtures to review",
            {"check": _EVAL_FILES, "hint": "run the daemon from a source checkout of evalwright"},
        )
    return fixtures


def eval_report(conn: sqlite3.Connection, params: Mapping[str, object]) -> dict[str, object]:
    """The eval run so far: its ID, ``mode``, ``k``, ``endpoint``, ``passed``, tasks and graders.

    ``passed`` is always None for a live run, which has no verdict. For a replay it is None until
    every task is in a terminal state. It is strict: a task that failed or was cancelled fails the
    run. So does a grader without a passing row for each task, from a last attempt that ended
    ``ok``, and a run without any grade.

    Each entry of ``tasks`` has the ``task_id``, the ``fixture``, the ``state`` and the
    ``terminal_reason`` of the last attempt, None if there is no attempt or it hasn't ended.

    Each entry of ``graders`` is a grader's name with its ``fixture``, how many tasks it ``passed``,
    how many are ``counted``, and the ``failed_task_ids``: the counted ones that it didn't pass. The
    tasks that are over are counted, but in a live run not the cancelled ones.

    ``attempts`` has the last attempt of each task that has one: its ``model``, ``harness_version``,
    ``cost_usd`` and ``duration_ms``, None for what isn't known. ``prompt_sha256`` is that of the
    ``eval_started`` audit row, None for a replay and for a run from before the row had it.

    All of it comes from the database, so it stays the same when the tasks' files are deleted.

    Raises ``InvalidParamsError`` for params it can't use and ``NOT_FOUND`` for an unknown run.
    """
    if params.keys() - _REPORT_PARAMS:
        raise InvalidParamsError("a param is not one of eval_run_id and auth")
    eval_run_id = params.get("eval_run_id")
    if type(eval_run_id) is not int:  # True is an instance of int too
        raise InvalidParamsError("eval_run_id is not a whole number")
    run = None
    if 0 < eval_run_id <= _MAX_ID:  # Python can't pass SQLite a larger one
        run = conn.execute(
            "SELECT mode, k, endpoint FROM eval_runs WHERE id = ?", (eval_run_id,)
        ).fetchone()
    if run is None:
        raise EvalwrightError(ErrorCode.NOT_FOUND, "there is no such eval run")
    mode, k, endpoint = run
    # One query, so that the states and the grades are those of the same moment.
    rows = conn.execute(
        "SELECT tasks.id, tasks.source, tasks.state, attempts.state, attempts.terminal_reason, "
        "attempts.model, attempts.harness_version, attempts.cost_usd, attempts.duration_ms, "
        "grader_results.grader, grader_results.passed FROM tasks "
        "LEFT JOIN attempts ON attempts.task_id = tasks.id "
        "AND attempts.n = (SELECT max(n) FROM attempts WHERE task_id = tasks.id) "
        "LEFT JOIN grader_results ON grader_results.attempt_id = attempts.id "
        "WHERE tasks.eval_run_id = ? ORDER BY tasks.id, grader_results.id",
        (eval_run_id,),
    ).fetchall()
    tasks: dict[int, dict[str, object]] = {}  # by ID: a task has a row for each of its grades
    attempts: dict[int, dict[str, object]] = {}  # by the task's ID
    counted: dict[str, set[int]] = {}  # tasks, by fixture
    passes: dict[tuple[str, str], set[int]] = {}  # by fixture and grader, in the order they ran
    for task_id, source, state, attempt_state, terminal_reason, *measured, grader, grade in rows:
        fixture = fixture_name(source)
        tasks[task_id] = {
            "task_id": task_id,
            "fixture": fixture,
            "state": state,
            "terminal_reason": terminal_reason,
        }
        if attempt_state is not None:
            names = ("model", "harness_version", "cost_usd", "duration_ms")
            values = dict(zip(names, measured, strict=True))
            attempts[task_id] = {"task_id": task_id} | values
        of_fixture = counted.setdefault(fixture, set())
        # A replay is strict: there, a cancelled task counts as one that didn't pass.
        if state in TERMINAL_STATES and (mode == REPLAY or state != TaskState.CANCELLED):
            of_fixture.add(task_id)
        if grader is not None:
            valid = state == TaskState.GRADED and attempt_state == AttemptState.OK
            passed_ids = passes.setdefault((fixture, grader), set())
            if valid and grade == 1:
                passed_ids.add(task_id)
    graders = [
        {
            "fixture": fixture,
            "grader": grader,
            "passed": len(passed_ids),
            "counted": len(counted[fixture]),
            "failed_task_ids": sorted(counted[fixture] - passed_ids),
        }
        for (fixture, grader), passed_ids in passes.items()
    ]
    passed = None
    if mode == REPLAY and all(task["state"] in TERMINAL_STATES for task in tasks.values()):
        passed = bool(graders) and all(entry["passed"] == entry["counted"] for entry in graders)
    return {
        "eval_run_id": eval_run_id,
        "mode": mode,
        "k": k,
        "endpoint": endpoint,
        "prompt_sha256": _prompt_sha256_of(conn, eval_run_id),
        "passed": passed,
        "tasks": list(tasks.values()),
        "attempts": list(attempts.values()),
        "graders": graders,
    }


def _prompt_sha256_of(conn: sqlite3.Connection, eval_run_id: int) -> str | None:
    """The hash in the ``eval_started`` audit row of the run, or None if there is none."""
    row = conn.execute(
        "SELECT meta FROM audit WHERE action = 'eval_started' "
        "AND json_extract(meta, '$.eval_run_id') = ? ORDER BY seq DESC LIMIT 1",
        (eval_run_id,),
    ).fetchone()
    return None if row is None else json.loads(row[0]).get("prompt_sha256")
