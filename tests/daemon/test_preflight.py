"""The preflight pipeline (SPEC.md#task-lifecycle), run with fake checks only."""

from pathlib import Path

import pytest

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Check, Task, TaskLabel, TaskState
from evalwright.daemon.preflight import Preflight

TASK = Task(
    id=1,
    owner="user",
    class_="mr_review",
    template="mr_review",
    source=None,
    source_key=None,
    spec_path="tasks/1/spec.yaml",
    spec_sha256="0" * 64,
    label=TaskLabel.PRIVATE,
    state=TaskState.PREFLIGHT,
    eval_run_id=None,
    not_before=0,
    attempts=0,
    pinned=0,
    fail_code=None,
    fail_reason=None,
    created_at=0,
    finished_at=None,
    purged_at=None,
)
PATH = Path("tasks/1")  # the pipeline hands it on without touching the disk


class Calls:
    """Makes fake checks that record their calls, in one list, as (name, task, path)."""

    def __init__(self):
        self.made = []

    def check(self, name, ok=True):
        def run(task, path):
            self.made.append((name, task, path))
            return Check(ok, name, "" if ok else f"fix {name}")

        return run

    @property
    def names(self):
        return [name for name, _task, _path in self.made]


@pytest.fixture
def calls():
    return Calls()


def _failure(preflight: Preflight) -> EvalwrightError:
    with pytest.raises(EvalwrightError) as caught:
        preflight.run(TASK, PATH)
    return caught.value


def test_passing_checks_each_run_once_in_order_with_the_task_and_path(calls):
    # Not in alphabetical order, so sorting them would show.
    Preflight([calls.check("second"), calls.check("first"), calls.check("third")]).run(TASK, PATH)
    assert calls.names == ["second", "first", "third"]
    assert all(task is TASK and path is PATH for _name, task, path in calls.made)


def test_a_failing_check_is_named_and_stops_the_pipeline(calls):
    error = _failure(
        Preflight([calls.check("one"), calls.check("two", ok=False), calls.check("three")])
    )
    assert error.code is ErrorCode.PREFLIGHT_FAILED
    assert error.data == {"check": "two", "hint": "fix two"}
    assert calls.names == ["one", "two"]


def test_only_the_first_of_two_failing_checks_is_named(calls):
    error = _failure(
        Preflight(
            [calls.check("one"), calls.check("two", ok=False), calls.check("three", ok=False)]
        )
    )
    assert error.code is ErrorCode.PREFLIGHT_FAILED
    assert error.data["check"] == "two"
    assert calls.names == ["one", "two"]


def test_no_checks_pass():
    Preflight([]).run(TASK, PATH)


def test_a_check_that_raises_is_not_a_pass(calls):
    def broken(task, path):
        raise OSError("the check could not run")

    with pytest.raises(OSError, match="could not run"):
        Preflight([broken, calls.check("later")]).run(TASK, PATH)
    assert calls.names == []
