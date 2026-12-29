"""``eval.run`` and ``eval.report`` on the daemon's socket (SPEC.md#replayed-eval-runs).

One test replays a recording with real workers. ``tests/cli/test_evals.py`` does it with the real
daemon process.
"""

import json
import shutil
import threading
from functools import partial
from pathlib import Path

import pytest
from task_daemon import FIXTURE_URL, NOW, fixture_driver, serve

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel
from evalwright.daemon import evals
from evalwright.daemon.context import build_context
from evalwright.daemon.identities import issue_tokens
from evalwright.daemon.loop import SchedulerLoop, open_scheduler
from evalwright.daemon.replays import REPLAY_DIR
from evalwright.daemon.spawner import ProcessSpawner
from evalwright.store.repo import transaction

FORBIDDEN_SCOPE = 1001
NOT_FOUND = 1006
INVALID_PARAMS = -32602
WAIT_S = 60  # far longer than anything here takes
MARKER = "marker-3e61"
VERSION = "2.1.358"
TABLES = ("eval_runs", "tasks", "labels", "audit")
RECORDINGS = REPLAY_DIR / "mr-none-check"
MR = {"class": "mr_review", "template": "mr", "source": FIXTURE_URL}


def expected_grades(recording: Path) -> list[tuple]:
    """The recording's ``expected_grades.json``, as ``stored_grades`` returns them."""
    grades = json.loads((recording / "expected_grades.json").read_text(encoding="utf-8"))
    names = ("grader", "version", "passed", "value", "detail")
    return [tuple(grade[name] for name in names) for grade in grades]


def stored_grades(conn, task_id: int) -> list[tuple]:
    """The grades of a task, in the order in which they were stored."""
    return conn.execute(
        "SELECT grader, grader_version, passed, value_num, detail FROM grader_results "
        "WHERE task_id = ? ORDER BY id",
        (task_id,),
    ).fetchall()


@pytest.fixture
def daemon(short_tmp):
    with serve(short_tmp) as running:
        yield running


def _rows(daemon, sql):
    return daemon.conn.execute(sql).fetchall()


def _assert_no_rows(daemon):
    for table in ("eval_runs", "tasks", "labels"):
        assert _rows(daemon, f"SELECT * FROM {table}") == []


# eval.run


def test_a_run_adds_its_row_and_three_public_tasks(daemon):
    result = daemon.call("eval.run", mode="replay")["result"]
    assert result == {"eval_run_id": 1, "task_ids": [1, 2, 3]}
    columns = "mode, suite, k, endpoint, harness_version, passed, started_at, ended_at"
    assert _rows(daemon, f"SELECT {columns} FROM eval_runs") == [
        ("replay", "mvp-v1", 3, "replay", VERSION, None, NOW, None)
    ]
    columns = "owner, class, template, source, source_key, label, state, eval_run_id, created_at"
    task = ("user", "mr_review", "mr", FIXTURE_URL, FIXTURE_URL, "public", "queued", 1, NOW)
    assert _rows(daemon, f"SELECT {columns} FROM tasks") == [task] * 3
    labels = _rows(daemon, "SELECT task_id, to_label, reason, rule FROM labels ORDER BY id")
    assert labels == [(task_id, "public", "derived", "proof:public") for task_id in (1, 2, 3)]
    for task_id in (1, 2, 3):
        spec = daemon.task_dir(task_id) / "spec.md"
        assert spec.read_bytes() == b""
        assert daemon.store.get_task(task_id).spec_path == str(spec)


def test_a_run_is_audited_before_its_tasks(daemon):
    daemon.call("eval.run", mode="replay")
    started, *rest = daemon.audit()
    meta = {"eval_run_id": 1, "mode": "replay", "suite": "mvp-v1", "k": 3}
    assert started == (NOW, None, "user", "eval_started", meta | {"fixtures": ["mr-none-check"]})
    label = {"label": "public", "rule": "proof:public"}
    assert [event[1:] for event in rest] == [
        event
        for task_id in (1, 2, 3)
        for event in ((task_id, "user", "queued", {}), (task_id, "user", "label_set", label))
    ]


@pytest.mark.parametrize(
    "params",
    [
        {"mode": "live"},
        {},
        {"mode": None},
        {"mode": ["replay"]},
        {"mode": "replay", "fixture": "mr-none-check"},
        {"mode": "replay", "k": 1},
        {"mode": "replay", MARKER: 1},
    ],
    ids=["live", "none", "null", "list", "fixture", "k", "unknown"],
)
def test_other_params_of_a_run_are_refused(daemon, params):
    error = daemon.call("eval.run", **params)["error"]
    assert error["code"] == INVALID_PARAMS
    assert MARKER not in str(error)
    _assert_no_rows(daemon)
    assert daemon.audit() == []


@pytest.mark.parametrize("param", [{"eval_run_id": 1}, {"mode": "replay"}], ids=["run", "mode"])
def test_an_added_task_can_not_ask_for_a_replay(daemon, param):
    assert daemon.call("task.add", **MR, **param)["error"]["code"] == INVALID_PARAMS
    _assert_no_rows(daemon)


@pytest.mark.parametrize(
    ("method", "params"),
    [("eval.run", {"mode": "replay"}), ("eval.report", {"eval_run_id": 1})],
    ids=["run", "report"],
)
@pytest.mark.parametrize("which", [0, 1], ids=["runner", "bridge"])
def test_a_worker_token_is_refused(daemon, method, params, which):
    [task_id, *_] = daemon.call("eval.run", mode="replay")["result"]["task_ids"]
    attempt_id = _add_attempt(daemon, task_id)
    token = issue_tokens(daemon.store, task_id, attempt_id, daemon.clock)[which]
    before = _rows(daemon, "SELECT * FROM eval_runs"), _rows(daemon, "SELECT * FROM tasks")
    response = daemon.call(method, token, **params, attempt_id=attempt_id)
    assert response["error"]["code"] == FORBIDDEN_SCOPE
    after = _rows(daemon, "SELECT * FROM eval_runs"), _rows(daemon, "SELECT * FROM tasks")
    assert after == before


def _start(daemon, **options):
    home, params = daemon.config.home, {"mode": "replay"}
    return evals.start_eval_run(daemon.conn, daemon.clock, home, params, owner="user", **options)


def test_without_a_recording_nothing_is_written(daemon, tmp_path):
    with pytest.raises(EvalwrightError) as caught:
        _start(daemon, replay_dir=tmp_path)
    assert caught.value.code is ErrorCode.PREFLIGHT_FAILED
    assert caught.value.data["check"] == "recording"
    assert all(_rows(daemon, f"SELECT * FROM {table}") == [] for table in TABLES)
    assert list((daemon.config.home / "tasks").iterdir()) == []


def test_a_failure_at_the_third_task_leaves_no_row(daemon):
    foreign = daemon.task_dir(3)  # not a leftover of task.add, so it's in the way
    foreign.mkdir()
    (foreign / "notes.txt").write_text("kept")
    with pytest.raises(EvalwrightError) as caught:
        _start(daemon)
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert all(_rows(daemon, f"SELECT * FROM {table}") == [] for table in TABLES)

    foreign.rename(daemon.config.home / "elsewhere")
    assert _start(daemon) == {"eval_run_id": 1, "task_ids": [1, 2, 3]}


# eval.report


def _add_attempt(daemon, task_id, n=1, state="ok"):
    with transaction(daemon.conn):
        return daemon.conn.execute(
            "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) VALUES (?, ?, ?, 'replay', 'replay', '1', ?, 0, 'e')",
            (f"uid-{task_id}-{n}", task_id, n, state),
        ).lastrowid


def _add_grades(daemon, task_id, attempt_id, **grades):
    with transaction(daemon.conn):
        daemon.conn.executemany(
            "INSERT INTO grader_results (eval_run_id, task_id, attempt_id, grader, "
            "grader_version, passed, at) VALUES (1, ?, ?, ?, 1, ?, 0)",
            [(task_id, attempt_id, name, int(passed)) for name, passed in grades.items()],
        )


def _set_state(daemon, task_id, state):
    with transaction(daemon.conn):
        daemon.conn.execute("UPDATE tasks SET state = ? WHERE id = ?", (state, task_id))


PASSES = {"schema": True, "scope": True}


@pytest.fixture
def run(daemon):
    """A run whose three tasks are graded and passed both graders. Its attempts are 1, 2 and 3."""
    for task_id in daemon.call("eval.run", mode="replay")["result"]["task_ids"]:
        _add_grades(daemon, task_id, _add_attempt(daemon, task_id), **PASSES)
        _set_state(daemon, task_id, "graded")
    return daemon


def _report(daemon):
    """Whether the run passed, and the counts of its graders."""
    result = daemon.call("eval.report", eval_run_id=1)["result"]
    return result["passed"], {
        grader["grader"]: (grader["passed"], grader["counted"]) for grader in result["graders"]
    }


def test_a_run_passes_if_every_task_passed_every_grader(run):
    entry = {"fixture": "mr-none-check", "passed": 3, "counted": 3}
    assert run.call("eval.report", eval_run_id=1)["result"] == {
        "eval_run_id": 1,
        "mode": "replay",
        "k": 3,
        "passed": True,
        "graders": [entry | {"grader": "schema"}, entry | {"grader": "scope"}],
    }
    # The end of a run isn't stored yet.
    assert _rows(run, "SELECT passed, ended_at FROM eval_runs") == [(None, None)]


@pytest.mark.parametrize("state", ["queued", "preflight", "running"])
def test_a_run_has_no_result_while_a_task_is_not_over(run, state):
    _set_state(run, 2, state)
    run.conn.execute("DELETE FROM grader_results WHERE task_id = 2")
    run.conn.commit()
    assert _report(run) == (None, {"schema": (2, 2), "scope": (2, 2)})


def test_a_run_that_has_just_started_has_no_result_and_no_graders(daemon):
    daemon.call("eval.run", mode="replay")
    assert _report(daemon) == (None, {})


@pytest.mark.parametrize("state", ["failed", "cancelled"])
@pytest.mark.parametrize("graded", [False, True], ids=["no-grades", "grades"])
def test_a_task_that_failed_or_was_cancelled_fails_the_run(run, state, graded):
    _set_state(run, 2, state)
    if not graded:
        run.conn.execute("DELETE FROM grader_results WHERE task_id = 2")
        run.conn.commit()
    assert _report(run) == (False, {"schema": (2, 3), "scope": (2, 3)})


def test_one_missing_row_fails_the_run(run):
    run.conn.execute("DELETE FROM grader_results WHERE task_id = 3 AND grader = 'scope'")
    run.conn.commit()
    assert _report(run) == (False, {"schema": (3, 3), "scope": (2, 3)})


def test_one_failed_grade_fails_the_run(run):
    run.conn.execute("UPDATE grader_results SET passed = 0 WHERE task_id = 1 AND grader = 'schema'")
    run.conn.commit()
    assert _report(run) == (False, {"schema": (2, 3), "scope": (3, 3)})


def test_a_run_without_any_grade_fails(run):
    run.conn.execute("DELETE FROM grader_results")
    run.conn.commit()
    assert _report(run) == (False, {})


def test_grades_of_an_attempt_that_did_not_end_ok_do_not_count(run):
    run.conn.execute("UPDATE attempts SET state = 'error' WHERE task_id = 1")
    run.conn.commit()
    assert _report(run) == (False, {"schema": (2, 3), "scope": (2, 3)})


def test_only_the_last_attempt_of_a_task_counts(run):
    _add_grades(run, 1, _add_attempt(run, 1, n=2), schema=False, scope=True)
    assert _report(run) == (False, {"schema": (2, 3), "scope": (3, 3)})
    _add_grades(run, 1, _add_attempt(run, 1, n=3), **PASSES)
    assert _report(run) == (True, {"schema": (3, 3), "scope": (3, 3)})
    _add_attempt(run, 1, n=4)  # it has no grades, and the older ones don't stand in for it
    assert _report(run) == (False, {"schema": (2, 3), "scope": (2, 3)})


def test_other_tasks_do_not_count(run):
    run.call("eval.run", mode="replay")
    run.call("task.add", **MR)
    assert _report(run) == (True, {"schema": (3, 3), "scope": (3, 3)})


@pytest.mark.parametrize("eval_run_id", [0, -1, 2, 2**63, 10**30])
def test_an_unknown_run_is_not_found(run, eval_run_id):
    assert run.call("eval.report", eval_run_id=eval_run_id)["error"]["code"] == NOT_FOUND


@pytest.mark.parametrize(
    "params",
    [{}, {"eval_run_id": "1"}, {"eval_run_id": True}, {"eval_run_id": 1, MARKER: 1}],
    ids=["none", "text", "true", "unknown"],
)
def test_other_params_of_a_report_are_refused(run, params):
    error = run.call("eval.report", **params)["error"]
    assert error["code"] == INVALID_PARAMS
    assert MARKER not in str(error)


# With real workers


class NoHarness:
    """A harness that must not be asked anything: every method raises."""

    name = "claude_code"

    def _refuse(self, *args, **options):
        raise AssertionError("a replay asked the harness")

    start = status = collect = trajectory = cancel = self_test = version = policy_hash = _refuse


def test_the_failing_recording_gives_its_grades_and_fails_the_run(short_tmp, tmp_path):
    replay_dir = tmp_path / "replay"
    shutil.copytree(RECORDINGS / "fail", replay_dir / "mr-none-check/pass")
    finishes = threading.Semaphore(0)

    def after_call(method):
        loop.wake()
        if method == "worker.finish":
            finishes.release()

    with serve(short_tmp, after_call=after_call) as daemon:
        (short_tmp / "evidence").mkdir()  # as ``evalwright init`` does
        config, harness = daemon.config, NoHarness()
        build = partial(build_context, config=config, harness=harness, replay_dir=replay_dir)
        spawner = ProcessSpawner(build, config.socket_path())
        opener = partial(
            open_scheduler,
            *(config, daemon.clock, harness, spawner),
            drivers=(fixture_driver(),),
            replay_dir=replay_dir,
        )
        loop = SchedulerLoop(opener, 100_000, db_path=config.db_path())
        thread = threading.Thread(target=loop.run, daemon=True)
        thread.start()
        try:
            task_ids = daemon.call("eval.run", mode="replay")["result"]["task_ids"]
            for _ in task_ids:
                assert finishes.acquire(timeout=WAIT_S), "a worker did not finish"
        finally:
            loop.stop()
            thread.join(WAIT_S)
        assert not thread.is_alive(), "the loop did not stop"

        expected = expected_grades(RECORDINGS / "fail")
        for task_id in task_ids:
            assert stored_grades(daemon.conn, task_id) == expected
        passed, counts = _report(daemon)
        assert passed is False
        assert counts == {grade[0]: (3 if grade[2] else 0, 3) for grade in expected}
        assert counts["planted_found"] == (0, 3)
        columns = "endpoint, harness, harness_version, selftest_id, state"
        attempts = _rows(daemon, f"SELECT {columns} FROM attempts")
        assert attempts == [("replay", "replay", VERSION, None, "ok")] * 3
        states = [daemon.store.get_task(task_id).state for task_id in task_ids]
        assert states == ["graded"] * 3
        assert daemon.store.get_task(1).label is TaskLabel.PUBLIC
        assert _rows(daemon, "SELECT * FROM gates") == []
