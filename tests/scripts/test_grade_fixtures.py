"""scripts/grade_fixtures.py: reviews of fixture tasks as a table of what was found."""

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest
from task_daemon import serve

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("grade_fixtures", ROOT / "scripts/grade_fixtures.py")
script = importlib.util.module_from_spec(_spec)
sys.modules["grade_fixtures"] = script
_spec.loader.exec_module(script)

URL = "fixture://mr-none-check"
CASES = ROOT / "tests/evals/cases/mr-none-check"


class Tasks:
    """Tasks of a made-up home, and what the daemon would say about them."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.shown: dict[int, dict] = {}

    def add(self, task_id, case="known-pass", *, state="waiting_gate", prompt="a" * 64, **changes):
        artifacts = self.home / "tasks" / str(task_id) / "artifacts"
        artifacts.mkdir(parents=True)
        if case is not None:
            shutil.copy(CASES / case / "review.json", artifacts)
        (artifacts / "run.json").write_text(json.dumps({"prompt_sha256": prompt}))
        attempt = {
            "endpoint": "my-login",
            "model": "example-model",
            "harness_version": "1.2.3",
            "cost_usd": 0.08,
            "duration_ms": 18_000,
        }
        self.shown[task_id] = {"source": URL, "state": state, "attempts": [attempt | changes]}

    def run(self, *argv: str) -> int:
        return script.main([*argv, "--home", str(self.home)], show=self.shown.__getitem__)


@pytest.fixture
def tasks(tmp_path):
    return Tasks(tmp_path)


def test_a_table_says_how_often_the_bug_was_found(tasks, capsys):
    tasks.add(1)
    tasks.add(2, "fail-planted-missed")
    tasks.add(3, "fail-distractor-flagged")
    assert tasks.run("1-3") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "endpoint my-login, prompt aaaaaaaa, model example-model, Claude Code 1.2.3"
    assert lines[1] == "3 reviews, $0.24, median 18 s"
    assert lines[3].split()[:7] == ["mr-none-check", "2", "of", "3", "2", "of", "3"]
    assert "  task 1 mr-none-check planted_found: pass, 1 of 1 found" in lines
    missed = "  task 2 mr-none-check planted_found: FAIL, 0 of 1 found; missed missing-none-check"
    assert missed in lines


def test_another_prompt_or_endpoint_has_a_table_of_its_own(tasks, capsys):
    tasks.add(1)
    tasks.add(2, prompt="b" * 64)
    tasks.add(3, endpoint="my-login-high")
    assert tasks.run("1", "2", "3") == 0
    out = capsys.readouterr().out
    assert out.count("1 reviews, $0.08, median 18 s") == 3
    assert "endpoint my-login, prompt bbbbbbbb" in out
    assert "endpoint my-login-high, prompt aaaaaaaa" in out


def test_a_failed_task_counts_as_a_miss(tasks, capsys):
    tasks.add(1)
    tasks.add(2, None, state="failed", model=None, cost_usd=None, duration_ms=None)
    assert tasks.run("1-2") == 0
    out = capsys.readouterr().out
    assert out.count("endpoint ") == 1  # in the table of its setting, although it has no model
    assert "1 of 2" in out
    assert "task 2 mr-none-check planted_found: FAIL, the task failed" in out


@pytest.mark.parametrize("state", ["queued", "running", "done", "cancelled"])
def test_a_task_in_another_state_is_refused(tasks, capsys, state):
    tasks.add(1)
    tasks.add(2, state=state)
    assert tasks.run("1-2") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"task 2 is {state}" in captured.err


@pytest.mark.parametrize("source", ["https://example.test/pull/1", "fixture://no-such", None])
def test_a_task_without_an_answer_key_is_refused(tasks, capsys, source):
    tasks.add(1)
    tasks.shown[1]["source"] = source
    assert tasks.run("1") == 1
    assert "task 1" in capsys.readouterr().err


@pytest.mark.parametrize("text", ["x", "3-1", "-", "1-"])
def test_something_that_names_no_task_is_a_usage_error(tasks, text):
    with pytest.raises(SystemExit) as error:
        tasks.run("--", text) if text == "-" else tasks.run(text)
    assert error.value.code == 2


def test_it_asks_the_daemon_of_the_home(short_tmp, capsys):
    with serve(short_tmp) as daemon:
        for _ in range(2):
            daemon.call("task.add", **{"class": "mr_review", "template": "mr", "source": URL})
        with daemon.conn:
            daemon.conn.execute("UPDATE tasks SET state = 'failed' WHERE id = 1")
        assert script.main(["1", "--home", str(short_tmp)]) == 0
        assert "planted_found: FAIL, the task failed" in capsys.readouterr().out
        assert script.main(["1-2", "--home", str(short_tmp)]) == 1
        assert "task 2 is queued" in capsys.readouterr().err
        assert script.main(["9", "--home", str(short_tmp)]) == 1
    assert script.main(["1", "--home", str(short_tmp)]) == 1  # no daemon
