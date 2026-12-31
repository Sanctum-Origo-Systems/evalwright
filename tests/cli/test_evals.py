"""``evalwright eval`` (FR-18a): ``--replay`` once on the real daemon process with real workers.

The live runs with real workers have a daemon in this process, and a stand-in for the harness.

Every home is ``short_tmp``. A fake daemon stands in where the answers must be ones that the real
daemon doesn't give at once.
"""

import json
import os
import select
import shutil
import subprocess
import sys
import threading
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path

import loop_processes
import pytest
from daemon.test_evals import RECORDINGS, expected_grades, stored_grades
from fake_daemon import fake_daemon, saying, silent
from loop_processes import ReviewHarness, pass_self_test
from task_daemon import fixture_driver, serve

from evalwright.cli import tasks as tasks_module
from evalwright.cli.main import main
from evalwright.daemon import server
from evalwright.daemon.context import build_context
from evalwright.daemon.loop import SchedulerLoop, open_scheduler
from evalwright.daemon.spawner import ProcessSpawner
from evalwright.store import db

WAIT_SECONDS = 60
REPLAY = ["eval", "--replay"]
LIVE = ["eval", "--live", "--only", "mr-none-check"]
LIVE_STARTED = "eval run 5 started: 3 paid runs on the endpoint work, tasks 12 to 14\n"
STARTED = "eval run 4 started: 3 tasks, wait for the result\n"
BIN = Path(sys.executable).parent
# Without a claude. The start time of a process is read with ps on macOS, which is in /bin.
NO_CLAUDE = f"{BIN}{os.pathsep}/bin" if sys.platform == "darwin" else str(BIN)
GRADERS = [grade[0] for grade in expected_grades(RECORDINGS / "pass")]


@pytest.fixture
def run(capsys, short_tmp):
    """Run a command on ``short_tmp``. Returns its exit code, its output and its error output."""

    def run_main(*argv, **options):
        code = main(["--home", str(short_tmp), *argv], **options)
        return code, *capsys.readouterr()

    return run_main


@pytest.fixture
def real_daemon(short_tmp):
    """The daemon as a process of its own, with no claude on its PATH."""
    for folder in ("tasks", "evidence", "logs"):  # as ``evalwright init`` does
        (short_tmp / folder).mkdir()
    # Only a call can wake its scheduler: no test lives to see the next tick.
    (short_tmp / "config.yaml").write_text("scheduler: { tick_seconds: 100000 }\n")
    assert shutil.which("claude", path=NO_CLAUDE) is None
    with subprocess.Popen(
        [sys.executable, "-m", "evalwright.cli.main", "daemon", "--foreground"]
        + ["--home", str(short_tmp)],
        env={**os.environ, "PATH": NO_CLAUDE},
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            readable, _, _ = select.select([process.stdout], [], [], WAIT_SECONDS)
            assert readable, "the daemon printed nothing"
            assert process.stdout.readline() == "evalwright daemon ready\n"
            yield process
        finally:
            process.terminate()


def _wait_a_little():
    """A ``wait`` for a real daemon, which gives up at last. ``seconds`` is what it was asked."""
    left = iter(range(WAIT_SECONDS * 10))

    def wait(seconds):
        assert seconds == 1
        assert next(left, None) is not None, "the eval run did not end"
        threading.Event().wait(0.1)

    return wait


def test_a_replay_passes_on_the_real_daemon_without_a_model_or_a_login(real_daemon, short_tmp, run):
    code, out, err = run(*REPLAY, wait=_wait_a_little())

    assert (code, err) == (0, "eval run 1 started: 3 tasks, wait for the result\n")
    assert len(GRADERS) == 7
    lines = [f"mr-none-check  {grader}: 3 of 3" for grader in GRADERS]
    assert out.splitlines() == ["eval run 1 passed: replay, k 3", *lines]
    with closing(db.connect(short_tmp / "evalwright.db")) as conn:
        for task_id in (1, 2, 3):
            assert stored_grades(conn, task_id) == expected_grades(RECORDINGS / "pass")
        assert conn.execute("SELECT state FROM tasks").fetchall() == [("graded",)] * 3
        for table in ("selftests", "gates"):
            assert conn.execute(f"SELECT * FROM {table}").fetchall() == []
    _, shown, _ = run("show", "1")
    assert "  endpoint: replay\n  harness: replay\n" in shown


def _response(result):
    return json.dumps({"rpc": "2.0", "api": 1, "id": 1, "result": result}).encode() + b"\n"


def _answers(*results):
    """Answer each request with the next of ``results``."""
    left = iter(results)
    return lambda daemon, conn: conn.sendall(_response(next(left)))


def _started():
    return {"eval_run_id": 4, "task_ids": [7, 8, 9]}


def _report(passed, *graders):
    entries = [
        {"fixture": "mr-none-check", "grader": name, "passed": count, "counted": 3}
        for name, count in graders
    ]
    state = "running" if passed is None else "graded"
    task = {"fixture": "mr-none-check", "state": state, "terminal_reason": None}
    return {
        "eval_run_id": 4,
        "mode": "replay",
        "k": 3,
        "endpoint": "replay",
        "passed": passed,
        "tasks": [task | {"task_id": task_id} for task_id in (7, 8, 9)],
        "graders": entries,
    }


def test_it_asks_each_second_until_there_is_a_result(short_tmp, run):
    waits = []
    failed = _report(False, ("planted_found", 0), ("schema", 3))
    answers = _answers(_started(), _report(None), _report(None, ("schema", 1)), failed)
    with fake_daemon(short_tmp / "evalwright.sock", answers) as daemon:
        code, out, err = run(*REPLAY, wait=waits.append)
    assert (code, err) == (1, STARTED)
    assert out == (
        "eval run 4 failed: replay, k 3\n"
        "mr-none-check  planted_found: 0 of 3\n"
        "mr-none-check  schema: 3 of 3\n"
    )
    assert waits == [1, 1]
    requests = [json.loads(line) for line in daemon.requests]
    report = ("eval.report", {"eval_run_id": 4})
    expected = [("eval.run", {"mode": "replay"}), report, report, report]
    assert [(request["method"], request["params"]) for request in requests] == expected


def test_with_json_stdout_is_the_report(short_tmp, run):
    result = _report(True, ("schema", 3))
    with fake_daemon(short_tmp / "evalwright.sock", _answers(_started(), result)):
        code, out, err = run(*REPLAY, "--json")
    assert (code, json.loads(out), err) == (0, result, STARTED)


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        ([], "name either --live or --replay: see evalwright eval --help"),
        (["--paid-runs", "3"], "name either --live or --replay: see evalwright eval --help"),
        (["--live", "--replay"], "name either --live or --replay: see evalwright eval --help"),
        (
            ["--replay", "--paid-runs", "0"],
            "--paid-runs, --only and --endpoint don't work with --replay: leave them out",
        ),
        (
            ["--replay", "--only", ""],
            "--paid-runs, --only and --endpoint don't work with --replay: leave them out",
        ),
        (
            ["--replay", "--endpoint", ""],
            "--paid-runs, --only and --endpoint don't work with --replay: leave them out",
        ),
    ],
    ids=["neither", "only-a-number", "both", "paid-runs", "only", "endpoint"],
)
def test_flags_that_do_not_go_together_are_a_usage_error_and_call_nothing(
    short_tmp, run, flags, message
):
    with fake_daemon(short_tmp / "evalwright.sock", silent) as daemon:
        code, out, err = run("eval", *flags)
    assert (code, out, err) == (2, "", f"evalwright: {message}\n")
    assert daemon.requests == []


def test_no_daemon_is_exit_3(run):
    code, out, err = run(*REPLAY)
    assert (code, out) == (3, "")
    assert "no daemon is running" in err


def test_without_a_recording_it_is_one_line_with_the_hint(short_tmp, tmp_path, monkeypatch, run):
    start = partial(server.start_eval_run, replay_dir=tmp_path)
    monkeypatch.setattr(server, "start_eval_run", start)
    with serve(short_tmp) as daemon:
        code, out, err = run(*REPLAY)
        for table in ("eval_runs", "tasks"):
            assert daemon.conn.execute(f"SELECT * FROM {table}").fetchall() == []
    assert (code, out) == (1, "")
    assert err == (
        "evalwright: the run can't be replayed: there is no usable recording of mr-none-check: "
        "run the daemon from a source checkout of evalwright\n"
    )


def test_a_daemon_that_never_answers_may_have_started_a_run(short_tmp, monkeypatch, run):
    monkeypatch.setattr(tasks_module, "CALL_SECONDS", 0.2)
    with fake_daemon(short_tmp / "evalwright.sock", silent):
        code, out, err = run(*REPLAY)
    assert (code, out) == (1, "")
    maybe = "the eval run may have started: look with evalwright status"
    assert err == f"evalwright: the daemon did not answer in time: {maybe}\n"


def test_ctrl_c_says_that_the_run_goes_on(short_tmp, run):
    def interrupted(seconds):
        raise KeyboardInterrupt

    with fake_daemon(short_tmp / "evalwright.sock", _answers(_started(), _report(None))):
        code, out, err = run(*REPLAY, wait=interrupted)
    assert (code, out) == (1, "")
    goes_on = "eval run 4 goes on: look with evalwright status"
    assert err == f"{STARTED}evalwright: interrupted: {goes_on}\n"


@pytest.mark.parametrize(
    "results",
    [[{}], [_started(), {}], [_started(), _report(True) | {"graders": [1]}]],
    ids=["run", "report", "graders"],
)
def test_an_answer_of_the_wrong_shape_is_exit_1(short_tmp, run, results):
    with fake_daemon(short_tmp / "evalwright.sock", _answers(*results)):
        code, out, err = run(*REPLAY)
    assert (code, out) == (1, "")
    assert "the daemon's answer has the wrong shape" in err.splitlines()[-1]


# --live


@contextmanager
def _live_daemon(home, worker):
    """A daemon whose real workers are ``loop_processes.py <worker>``.

    Each of its endpoints has a passing self-test, whose ID is the endpoint's place in the config.
    """
    runners = []

    def launch(argv, **options):
        runners.append(subprocess.Popen([argv[0], loop_processes.__file__, worker], **options))
        return runners[-1]

    harness = ReviewHarness()
    with serve(home, after_call=lambda method: loop.wake(), harness=harness) as daemon:
        (home / "evidence").mkdir()  # as ``evalwright init`` does
        config = daemon.config
        for index in range(len(config.data["endpoints"])):
            pass_self_test(daemon.store, config, index=index)
        build = partial(build_context, config=config, harness=harness)
        spawner = ProcessSpawner(build, config.socket_path(), popen=launch)
        parts = (config, daemon.clock, harness, spawner)
        opener = partial(open_scheduler, *parts, drivers=(fixture_driver(),))
        loop = SchedulerLoop(opener, 100_000, db_path=config.db_path())
        thread = threading.Thread(target=loop.run, daemon=True)
        thread.start()
        try:
            yield daemon
        finally:
            loop.stop()
            thread.join(WAIT_SECONDS)
            for runner in runners:
                runner.kill()
                runner.wait(WAIT_SECONDS)
        assert not thread.is_alive(), "the loop did not stop"


@pytest.mark.parametrize(("worker", "found"), [("finding-worker", 3), ("comment-worker", 0)])
def test_a_live_run_counts_the_finds_and_leaves_no_draft(short_tmp, run, worker, found):
    with _live_daemon(short_tmp, worker) as daemon:
        code, out, err = run(*LIVE, "--paid-runs", "3", wait=_wait_a_little())

        assert err == ("eval run 1 started: 3 paid runs on the endpoint claude-max, tasks 1 to 3\n")
        first, *lines = out.splitlines()
        assert first == "eval run 1 ended: live, k 3, endpoint claude-max"
        assert f"mr-none-check  planted_found: {found} of 3" in lines
        assert "mr-none-check  distractor_not_flagged: 3 of 3" in lines
        assert code == 0
        assert daemon.call("gate.list")["result"]["gates"] == []
        rows = daemon.conn.execute("SELECT state FROM tasks").fetchall()
        assert rows == [("graded",)] * 3
        columns = "passed, commit_sha, baseline_sha256"
        rows = daemon.conn.execute(f"SELECT {columns} FROM eval_runs").fetchall()
        assert rows == [(None, None, None)]
        rows = daemon.conn.execute("SELECT n, endpoint, state FROM attempts").fetchall()
        assert rows == [(1, "claude-max", "ok")] * 3


def _write_two_endpoints(home):
    """A config with ``one`` and ``two``, which both fit a live run."""
    same = {"harness": "claude_code", "auth": "subscription_login", "labels": ["public"]}
    endpoints = [{"id": id_} | same for id_ in ("one", "two")]
    (home / "config.yaml").write_text(json.dumps({"endpoints": endpoints}))  # JSON is YAML too


@pytest.mark.parametrize(
    ("flags", "endpoint", "selftest_id"),
    [([], "one", 1), (["--endpoint", "two"], "two", 2)],
    ids=["first", "named"],
)
def test_a_live_run_has_all_its_attempts_on_one_endpoint(
    short_tmp, run, flags, endpoint, selftest_id
):
    _write_two_endpoints(short_tmp)
    with _live_daemon(short_tmp, "finding-worker") as daemon:
        code, out, err = run(*LIVE, "--paid-runs", "3", *flags, wait=_wait_a_little())
        rows = daemon.conn.execute("SELECT endpoint, selftest_id, state FROM attempts").fetchall()
    assert err == f"eval run 1 started: 3 paid runs on the endpoint {endpoint}, tasks 1 to 3\n"
    assert out.startswith(f"eval run 1 ended: live, k 3, endpoint {endpoint}\n")
    assert code == 0
    assert rows == [(endpoint, selftest_id, "ok")] * 3


@pytest.mark.parametrize(
    ("endpoint", "message"),
    [
        ("three", "endpoint is not the ID of an endpoint in the config"),
        ("", "endpoint is not the ID of an endpoint in the config"),
        (
            "two",
            "no endpoint that allows the task has passed its self-test: "
            "run: evalwright doctor --live --endpoint two",
        ),
    ],
    ids=["unknown", "empty", "no-self-test"],
)
def test_an_endpoint_that_cannot_be_used_is_one_line_with_the_reason(
    short_tmp, run, endpoint, message
):
    _write_two_endpoints(short_tmp)
    with serve(short_tmp, harness=ReviewHarness()) as daemon:
        pass_self_test(daemon.store, daemon.config)  # only that of ``one``
        code, out, err = run(*LIVE, "--paid-runs", "3", "--endpoint", endpoint)
        for table in ("eval_runs", "tasks", "audit"):
            assert daemon.conn.execute(f"SELECT * FROM {table}").fetchall() == []
    assert (code, out, err) == (1, "", f"evalwright: {message}\n")


@pytest.mark.parametrize("number", [[], ["--paid-runs", "2"], ["--paid-runs", "0"]], ids=str)
def test_the_daemon_says_how_many_paid_runs_it_needs(short_tmp, run, number):
    with serve(short_tmp, harness=ReviewHarness()) as daemon:
        pass_self_test(daemon.store, daemon.config)
        code, out, err = run(*LIVE, *number)
        for table in ("eval_runs", "tasks", "audit"):
            assert daemon.conn.execute(f"SELECT * FROM {table}").fetchall() == []
    assert (code, out) == (1, "")
    start = "to start them, add --paid-runs 3"
    assert err == f"evalwright: 3 paid runs on the endpoint claude-max: {start}\n"


def _live_report(*tasks):
    """A report of eval run 5, whose tasks have these states and terminal reasons."""
    return {
        "eval_run_id": 5,
        "mode": "live",
        "k": 3,
        "endpoint": "work",
        "passed": None,
        "tasks": [
            {"task_id": n, "fixture": "mr-none-check", "state": state, "terminal_reason": reason}
            for n, (state, reason) in enumerate(tasks, start=12)
        ],
        "graders": [
            {"fixture": "mr-none-check", "grader": "planted_found", "passed": 2, "counted": 3}
        ],
    }


LIVE_RUN = {"eval_run_id": 5, "task_ids": [12, 13, 14], "endpoint": "work"}
OK = ("graded", "ok")


def test_a_live_run_is_over_once_every_task_is(short_tmp, run):
    waits = []
    reports = [
        _live_report(("running", None), ("queued", None), ("queued", None)),
        _live_report(OK, OK, ("running", None)),
        _live_report(OK, OK, OK),
    ]
    with fake_daemon(short_tmp / "evalwright.sock", _answers(LIVE_RUN, *reports)) as daemon:
        code, out, err = run(*LIVE, "--paid-runs", "3", wait=waits.append)
    assert (code, err) == (0, LIVE_STARTED)
    assert out == (
        "eval run 5 ended: live, k 3, endpoint work\nmr-none-check  planted_found: 2 of 3\n"
    )
    assert waits == [1, 1]
    first = json.loads(daemon.requests[0])
    params = {"mode": "live", "paid_runs": 3, "fixture": "mr-none-check"}
    assert (first["method"], first["params"]) == ("eval.run", params)


@pytest.mark.parametrize(
    "task",
    [
        ("failed", None),
        ("failed", "worker_lost"),
        ("cancelled", None),
        ("cancelled", "ok"),
        ("graded", "error"),
        ("graded", "timeout"),
    ],
    ids=str,
)
def test_one_attempt_that_did_not_end_ok_is_exit_1(short_tmp, run, task):
    report = _live_report(OK, task, OK)
    with fake_daemon(short_tmp / "evalwright.sock", _answers(LIVE_RUN, report)):
        code, out, err = run(*LIVE, "--paid-runs", "3")
    assert (code, err) == (1, LIVE_STARTED)
    assert out.startswith("eval run 5 ended: live, k 3, endpoint work\n")


def test_a_live_run_with_json_prints_the_report(short_tmp, run):
    report = _live_report(OK, OK, OK)
    with fake_daemon(short_tmp / "evalwright.sock", _answers(LIVE_RUN, report)):
        code, out, err = run(*LIVE, "--paid-runs", "3", "--json")
    assert (code, json.loads(out), err) == (0, report, LIVE_STARTED)


def test_ctrl_c_does_not_end_a_live_run(short_tmp, run):
    def interrupted(seconds):
        raise KeyboardInterrupt

    report = _live_report(OK, ("running", None), ("queued", None))
    with fake_daemon(short_tmp / "evalwright.sock", _answers(LIVE_RUN, report)) as daemon:
        code, out, err = run(*LIVE, "--paid-runs", "3", wait=interrupted)
    assert (code, out) == (1, "")
    goes_on = "eval run 5 goes on: look with evalwright status"
    assert err == f"{LIVE_STARTED}evalwright: interrupted: {goes_on}\n"
    assert len(daemon.requests) == 2


@pytest.mark.parametrize("message", ["", " "], ids=["empty", "blank"])
def test_a_refusal_without_a_reason_is_not_an_empty_line(short_tmp, run, message):
    error = {"code": -32602, "message": message}
    answer = json.dumps({"rpc": "2.0", "api": 1, "id": 1, "error": error}).encode() + b"\n"
    with fake_daemon(short_tmp / "evalwright.sock", saying(answer)):
        code, out, err = run(*LIVE)
    assert (code, out) == (1, "")
    assert "the daemon refused the call" in err
