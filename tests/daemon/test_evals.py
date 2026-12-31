"""``eval.run`` and ``eval.report`` on the daemon's socket.

SPEC.md#replayed-eval-runs and SPEC.md#live-eval-runs. One test replays a recording with real
workers. ``tests/cli/test_evals.py`` does it with the real daemon process, and has the live runs
with real workers.
"""

import contextlib
import dataclasses
import hashlib
import json
import shutil
import threading
from functools import partial
from pathlib import Path

import pytest
from loop_processes import PASSING, ReviewHarness, pass_self_test
from task_daemon import FIXTURE_URL, FIXTURES, NOW, fixture_driver, serve

from evalwright.adapters.base import SelfTestReport
from evalwright.classes import loader
from evalwright.classes.loader import class_spec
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
        {"mode": MARKER},
        {},
        {"mode": None},
        {"mode": ["replay"]},
        {"mode": "replay", "fixture": "mr-none-check"},
        {"mode": "replay", "paid_runs": 3},
        {"mode": "replay", "endpoint": "claude-max"},
        {"mode": "replay", "k": 1},
        {"mode": "replay", MARKER: 1},
    ],
    ids=["other", "none", "null", "list", "fixture", "paid-runs", "endpoint", "k", "unknown"],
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
    [
        ("eval.run", {"mode": "replay"}),
        ("eval.run", {"mode": "live", "paid_runs": 3, "fixture": "mr-none-check"}),
        ("eval.report", {"eval_run_id": 1}),
    ],
    ids=["run", "live-run", "report"],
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
    entry = {"fixture": "mr-none-check", "passed": 3, "counted": 3, "failed_task_ids": []}
    task = {"fixture": "mr-none-check", "state": "graded", "terminal_reason": None}
    attempt = {"model": None, "harness_version": "1", "cost_usd": None, "duration_ms": None}
    assert run.call("eval.report", eval_run_id=1)["result"] == {
        "eval_run_id": 1,
        "mode": "replay",
        "k": 3,
        "endpoint": "replay",
        "prompt_sha256": None,
        "passed": True,
        "tasks": [{"task_id": task_id} | task for task_id in (1, 2, 3)],
        "attempts": [{"task_id": task_id} | attempt for task_id in (1, 2, 3)],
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


def _failed_task_ids(daemon):
    graders = daemon.call("eval.report", eval_run_id=1)["result"]["graders"]
    return {entry["grader"]: entry["failed_task_ids"] for entry in graders}


def test_a_grader_names_the_tasks_that_are_over_and_did_not_pass_it(run):
    run.conn.execute("UPDATE grader_results SET passed = 0 WHERE task_id = 3 AND grader = 'schema'")
    run.conn.execute("DELETE FROM grader_results WHERE task_id = 1 AND grader = 'schema'")
    run.conn.commit()
    assert _failed_task_ids(run) == {"schema": [1, 3], "scope": []}
    _set_state(run, 2, "failed")
    assert _failed_task_ids(run) == {"schema": [1, 2, 3], "scope": [2]}
    _set_state(run, 3, "running")
    assert _failed_task_ids(run) == {"schema": [1, 2], "scope": [2]}


def test_a_report_has_the_last_attempt_of_each_task_that_has_one(daemon):
    daemon.call("eval.run", mode="replay")
    for task_id, n, state in ((1, 1, "worker_lost"), (1, 2, "ok"), (3, 1, "running")):
        _add_attempt(daemon, task_id, n=n, state=state)
    with transaction(daemon.conn):
        daemon.conn.execute(
            "UPDATE attempts SET model = 'model-' || n, harness_version = '1.' || n, "
            "cost_usd = n / 4.0, duration_ms = 1000 * n WHERE task_id = 1"
        )
    names = ("task_id", "model", "harness_version", "cost_usd", "duration_ms")
    assert daemon.call("eval.report", eval_run_id=1)["result"]["attempts"] == [
        dict(zip(names, values, strict=True))
        for values in ((1, "model-2", "1.2", 0.5, 2000), (3, None, "1", None, None))
    ]


def test_a_report_writes_nothing(run):
    before = list(run.conn.iterdump())
    assert "result" in run.call("eval.report", eval_run_id=1)
    assert "error" in run.call("eval.report", eval_run_id=2)
    assert list(run.conn.iterdump()) == before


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


# Live runs

WORK = "{ id: work, harness: claude_code, auth: subscription_login, labels: [%s] }"
LIVE = {"mode": "live", "fixture": "mr-none-check"}
FAILING = SelfTestReport(False, '{"probes": []}', None)


@pytest.fixture
def make_live(short_tmp):
    """Serve with one endpoint, ``work``, and a self-test for each of ``reports``, in order."""
    with contextlib.ExitStack() as stack:

        def make(*reports, labels="public"):
            (short_tmp / "config.yaml").write_text(f"endpoints: [{WORK % labels}]\n")
            daemon = stack.enter_context(serve(short_tmp, harness=ReviewHarness()))
            for report in reports:
                pass_self_test(daemon.store, daemon.config, report=report)
            return daemon

        yield make


@pytest.fixture
def live(make_live):
    return make_live(PASSING)


def _assert_nothing_added(daemon):
    assert all(_rows(daemon, f"SELECT * FROM {table}") == [] for table in TABLES)
    assert list((daemon.config.home / "tasks").iterdir()) == []


def test_a_live_run_adds_its_row_and_three_public_tasks(live):
    result = live.call("eval.run", **LIVE, paid_runs=3)["result"]
    assert result == {"eval_run_id": 1, "task_ids": [1, 2, 3], "endpoint": "work"}
    columns = "mode, suite, k, endpoint, harness_version, started_at"
    assert _rows(live, f"SELECT {columns} FROM eval_runs") == [
        ("live", "mvp-v1", 3, "work", "1.2.3", NOW)
    ]
    columns = "passed, commit_sha, baseline_sha256, ended_at"
    assert _rows(live, f"SELECT {columns} FROM eval_runs") == [(None,) * 4]
    columns = "owner, source, label, state, eval_run_id"
    task = ("user", FIXTURE_URL, "public", "queued", 1)
    assert _rows(live, f"SELECT {columns} FROM tasks") == [task] * 3
    started, *rest = live.audit()
    prompt = hashlib.sha256(class_spec("mr_review").prompt_template.encode()).hexdigest()
    meta = {"eval_run_id": 1, "mode": "live", "suite": "mvp-v1", "k": 3, "endpoint": "work"}
    meta |= {"fixtures": ["mr-none-check"], "prompt_sha256": prompt}
    assert started == (NOW, None, "user", "eval_started", meta)
    assert [event[3] for event in rest] == ["queued", "label_set"] * 3


def test_a_report_has_the_prompt_of_its_own_run(live, monkeypatch):
    hashes = []
    for template in ("one", "two"):
        spec = dataclasses.replace(class_spec("mr_review"), prompt_template=template)
        monkeypatch.setitem(loader._BUILT_IN, "mr_review", spec)
        live.call("eval.run", **LIVE, paid_runs=3)
        hashes.append(hashlib.sha256(template.encode()).hexdigest())
    reports = [live.call("eval.report", eval_run_id=id_)["result"] for id_ in (1, 2)]
    assert [report["prompt_sha256"] for report in reports] == hashes


def test_a_cancelled_task_of_a_live_run_is_not_counted(live):
    for task_id in live.call("eval.run", **LIVE, paid_runs=3)["result"]["task_ids"]:
        _add_grades(live, task_id, _add_attempt(live, task_id), **PASSES)
        _set_state(live, task_id, "graded")
    _set_state(live, 2, "cancelled")
    assert _report(live) == (None, {"schema": (2, 2), "scope": (2, 2)})
    assert _failed_task_ids(live) == {"schema": [], "scope": []}


@pytest.mark.parametrize("paid_runs", [{}, *({"paid_runs": n} for n in (2, 4, 0, -3))], ids=str)
def test_another_number_of_paid_runs_is_refused_with_the_right_one(live, paid_runs):
    error = live.call("eval.run", **LIVE, **paid_runs)["error"]
    assert error["code"] == INVALID_PARAMS
    assert error["message"] == (
        "3 paid runs on the endpoint work: to start them, add --paid-runs 3"
    )
    _assert_nothing_added(live)


@pytest.mark.parametrize("paid_runs", [True, "3", 3.0, None, [3]], ids=repr)
def test_paid_runs_that_are_not_a_whole_number_are_refused(live, paid_runs):
    error = live.call("eval.run", **LIVE, paid_runs=paid_runs)["error"]
    assert error == {"code": INVALID_PARAMS, "message": "paid_runs is not a whole number"}
    _assert_nothing_added(live)


def test_without_a_fixture_it_is_every_folder(live):
    folders = sorted(path.name for path in FIXTURES.iterdir() if path.is_dir())
    needed = 3 * len(folders)
    error = live.call("eval.run", mode="live", paid_runs=3)["error"]
    assert error["code"] == INVALID_PARAMS
    assert error["message"].startswith(f"{needed} paid runs on the endpoint work: ")
    _assert_nothing_added(live)

    result = live.call("eval.run", mode="live", paid_runs=needed)["result"]
    assert result["task_ids"] == list(range(1, needed + 1))
    sources = _rows(live, "SELECT source, label FROM tasks ORDER BY id")
    assert sources == [(f"fixture://{name}", "public") for name in folders for _ in range(3)]
    assert live.audit()[0][4]["fixtures"] == folders


@pytest.mark.parametrize(
    "fixture",
    [
        "../mr-none-check",
        "mr-none-check/",
        "fixture://mr-none-check",
        "https://github.com/owner/repository/pull/1",
        "manifest.json",
        MARKER,
        ".",
        "",
        None,
        ["mr-none-check"],
    ],
    ids=repr,
)
def test_only_the_name_of_a_fixture_folder_is_taken(live, fixture):
    error = live.call("eval.run", mode="live", fixture=fixture, paid_runs=3)["error"]
    assert error["code"] == INVALID_PARAMS
    assert MARKER not in str(error)
    _assert_nothing_added(live)


@pytest.mark.parametrize("param", ["source", "text", "endpoints", "k", MARKER])
def test_a_live_run_takes_no_other_param(live, param):
    error = live.call("eval.run", **LIVE, paid_runs=3, **{param: "work"})["error"]
    assert error["code"] == INVALID_PARAMS
    assert MARKER not in str(error)
    _assert_nothing_added(live)


# With a wrong number too: the endpoint is checked first.
@pytest.mark.parametrize("paid_runs", [3, 4])
@pytest.mark.parametrize(
    ("reports", "labels", "code"),
    [
        ([PASSING], "work_confidential", ErrorCode.LABEL_BLOCKED),
        ([], "public", ErrorCode.SELFTEST_REQUIRED),
        ([PASSING, FAILING], "public", ErrorCode.SELFTEST_REQUIRED),
    ],
    ids=["label", "no-self-test", "newer-failure"],
)
def test_an_endpoint_that_may_not_run_it_is_refused(make_live, reports, labels, code, paid_runs):
    daemon = make_live(*reports, labels=labels)
    error = daemon.call("eval.run", **LIVE, paid_runs=paid_runs)["error"]
    assert error["code"] == code
    _assert_nothing_added(daemon)


@pytest.fixture
def serve_two(short_tmp):
    """Serve with ``one``, which fits a live run, and ``two``, which has these ``changes``.

    Both have a passing self-test, ``two`` only if it ``passed``.
    """
    with contextlib.ExitStack() as stack:

        def make(passed=True, **changes):
            same = {"harness": "claude_code", "auth": "subscription_login", "labels": ["public"]}
            endpoints = [{"id": "one"} | same, {"id": "two"} | same | changes]
            (short_tmp / "config.yaml").write_text(json.dumps({"endpoints": endpoints}))
            daemon = stack.enter_context(serve(short_tmp, harness=ReviewHarness()))
            for index in range(2 if passed else 1):
                pass_self_test(daemon.store, daemon.config, index=index)
            return daemon

        yield make


@pytest.mark.parametrize(
    ("params", "endpoint"),
    [({}, "one"), ({"endpoint": "one"}, "one"), ({"endpoint": "two"}, "two")],
    ids=["none", "first", "second"],
)
def test_a_live_run_is_on_the_endpoint_that_it_names(serve_two, params, endpoint):
    daemon = serve_two()
    error = daemon.call("eval.run", **LIVE, **params)["error"]
    assert error["message"].startswith(f"3 paid runs on the endpoint {endpoint}: ")
    _assert_nothing_added(daemon)
    result = daemon.call("eval.run", **LIVE, **params, paid_runs=3)["result"]
    assert result == {"eval_run_id": 1, "task_ids": [1, 2, 3], "endpoint": endpoint}
    assert _rows(daemon, "SELECT endpoint, harness_version FROM eval_runs") == [(endpoint, "1.2.3")]
    assert daemon.audit()[0][4]["endpoint"] == endpoint


# Without the right number too: the endpoint is checked first.
@pytest.mark.parametrize("paid_runs", [{"paid_runs": 3}, {"paid_runs": 4}, {}], ids=str)
@pytest.mark.parametrize("endpoint", [MARKER, "", "TWO", None, 1, ["two"], {"id": "two"}], ids=repr)
def test_an_endpoint_that_is_not_in_the_config_is_refused(serve_two, endpoint, paid_runs):
    daemon = serve_two()
    error = daemon.call("eval.run", **LIVE, **paid_runs, endpoint=endpoint)["error"]
    message = "endpoint is not the ID of an endpoint in the config"
    assert error == {"code": INVALID_PARAMS, "message": message}
    _assert_nothing_added(daemon)


@pytest.mark.parametrize("paid_runs", [3, 4])
@pytest.mark.parametrize(
    ("options", "code", "hint"),
    [
        (
            {"labels": ["work_confidential"]},
            ErrorCode.LABEL_BLOCKED,
            "the endpoint two doesn't allow public for mr_review",
        ),
        (
            {"classes": ["research"]},
            ErrorCode.LABEL_BLOCKED,
            "the endpoint two doesn't allow public for mr_review",
        ),
        (
            {"passed": False},
            ErrorCode.SELFTEST_REQUIRED,
            "run: evalwright doctor --live --endpoint two",
        ),
    ],
    ids=["label", "class", "no-self-test"],
)
def test_a_named_endpoint_that_may_not_run_it_is_refused_though_another_may(
    serve_two, options, code, hint, paid_runs
):
    daemon = serve_two(**options)
    error = daemon.call("eval.run", **LIVE, paid_runs=paid_runs, endpoint="two")["error"]
    assert (error["code"], error["data"]["hint"]) == (code, hint)
    _assert_nothing_added(daemon)
    assert daemon.call("eval.run", **LIVE, paid_runs=3)["result"]["endpoint"] == "one"


def _start_live(daemon, evals_dir, choose, **params):
    return evals.start_eval_run(
        *(daemon.conn, daemon.clock, daemon.config.home, {"mode": "live"} | params),
        owner="user",
        evals_dir=evals_dir,
        choose=choose,
        harness_version=lambda: "1.2.3",
    )


def _choose_nothing(label, class_):
    raise AssertionError("an endpoint was chosen")


def test_without_the_fixtures_it_is_refused_before_an_endpoint_is_chosen(daemon, tmp_path):
    with pytest.raises(EvalwrightError) as caught:
        _start_live(daemon, tmp_path / MARKER, _choose_nothing, fixture="mr-none-check")
    error = caught.value
    assert error.code is ErrorCode.PREFLIGHT_FAILED
    assert error.data["check"] == "eval_files"
    text = f"{error.message} {error.data}"
    assert MARKER not in text
    assert str(tmp_path) not in text
    _assert_nothing_added(daemon)


def test_only_folders_with_the_name_of_a_fixture_count(daemon, tmp_path):
    fixtures = tmp_path / "fixtures"
    for name in ("mr-two", "mr-one", "__pycache__"):
        (fixtures / name).mkdir(parents=True)
    (fixtures / "mr-file").write_text("")
    (fixtures / "mr-link").symlink_to(fixtures / "mr-one")
    asked = []

    def choose(label, class_):
        asked.append((label, class_))
        return "work"

    result = _start_live(daemon, tmp_path, choose, paid_runs=6)
    assert result["endpoint"] == "work"
    assert asked == [(TaskLabel.PUBLIC, "mr_review")]
    sources = _rows(daemon, "SELECT source FROM tasks ORDER BY id")
    assert sources == [("fixture://mr-one",)] * 3 + [("fixture://mr-two",)] * 3


def test_a_report_of_a_live_run_has_its_tasks_and_no_verdict(live):
    live.call("eval.run", **LIVE, paid_runs=3)
    for task_id, reason in ((1, "ok"), (2, "error")):
        attempt_id = _add_attempt(live, task_id, state=reason)
        _add_grades(live, task_id, attempt_id, **PASSES)
        _set_state(live, task_id, "graded")
        with transaction(live.conn):
            live.conn.execute(
                "UPDATE attempts SET terminal_reason = ? WHERE id = ?", (reason, attempt_id)
            )
    for state in ("queued", "cancelled"):
        _set_state(live, 3, state)
        result = live.call("eval.report", eval_run_id=1)["result"]
        assert (result["mode"], result["endpoint"], result["passed"]) == ("live", "work", None)
        same = {"fixture": "mr-none-check"}
        assert result["tasks"] == [
            same | {"task_id": 1, "state": "graded", "terminal_reason": "ok"},
            same | {"task_id": 2, "state": "graded", "terminal_reason": "error"},
            same | {"task_id": 3, "state": state, "terminal_reason": None},
        ]
        assert [grader["passed"] for grader in result["graders"]] == [1, 1]


def test_a_live_run_in_which_every_grader_passed_has_no_verdict_either(live):
    for task_id in live.call("eval.run", **LIVE, paid_runs=3)["result"]["task_ids"]:
        _add_grades(live, task_id, _add_attempt(live, task_id), **PASSES)
        _set_state(live, task_id, "graded")
    assert _report(live) == (None, {"schema": (3, 3), "scope": (3, 3)})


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
