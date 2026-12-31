"""``evalwright eval --replay`` (FR-18a): once on the real daemon process with real workers.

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
from contextlib import closing
from functools import partial
from pathlib import Path

import pytest
from daemon.test_evals import RECORDINGS, expected_grades, stored_grades
from fake_daemon import fake_daemon, silent
from task_daemon import serve

from evalwright.cli import tasks as tasks_module
from evalwright.cli.main import main
from evalwright.daemon import server
from evalwright.store import db

WAIT_SECONDS = 60
REPLAY = ["eval", "--replay"]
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
    return {"eval_run_id": 4, "mode": "replay", "k": 3, "passed": passed, "graders": entries}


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


def test_a_live_run_is_a_usage_error_and_calls_nothing(short_tmp, run):
    with fake_daemon(short_tmp / "evalwright.sock", silent) as daemon:
        code, out, err = run("eval")
    assert (code, out) == (2, "")
    hint = "use evalwright eval --replay"
    assert err == f"evalwright: live eval runs aren't available yet: {hint}\n"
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
