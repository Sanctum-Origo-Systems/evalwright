"""The runner's own grading: fake graders, the process rules and the repo's graders module.

What a whole attempt does with the grades is in ``test_runner.py``.
"""

import json
import math
import signal
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from evalwright.worker.__main__ import _stop
from evalwright.worker.grading import grade_attempt, grading_hook, load_graders

ROOT = Path(__file__).resolve().parents[2]
GRADERS_PY = ROOT / "evals/graders.py"
FIXTURE = ROOT / "evals/fixtures/mr-none-check"
CASES = ROOT / "tests/evals/cases/mr-none-check"
RULES = ["no_refusals", "no_caps_hit", "no_loops"]
CLEAN = {
    "schema": 1,
    "source": "claude_stream",
    "complete": 1,
    "refusals": 0,
    "caps_hit": None,
    "loops": 0,
}


@pytest.fixture
def worker_signals():
    """The worker's own handlers, put back at the end."""
    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    before = {signum: signal.signal(signum, _stop) for signum in signals}
    yield
    for signum, handler in before.items():
        signal.signal(signum, handler)


def result(name="fake", version=3, passed=True, value=1.0, detail="fine") -> SimpleNamespace:
    """A result that is only known by its fields."""
    return SimpleNamespace(name=name, version=version, passed=passed, value=value, detail=detail)


def returns(what):
    return lambda evidence_dir, trajectory, fixture: what


def raises(error: BaseException):
    def grade(evidence_dir, trajectory, fixture):
        raise error

    return grade


def grade_all(graders, trajectory=CLEAN) -> list[dict]:
    return grade_attempt(Path("evidence"), trajectory, Path("fixture"), graders)


def process_rules(trajectory: dict) -> dict[str, bool]:
    grades = grade_all({}, trajectory)
    assert [grade["grader"] for grade in grades] == RULES
    for grade in grades:
        assert grade["version"] == 1
        assert type(grade["passed"]) is bool
        assert grade["value"] == (1.0 if grade["passed"] else 0.0)
        assert type(grade["value"]) is float
        assert grade["detail"]
    return {grade["grader"]: grade["passed"] for grade in grades}


def test_load_graders_returns_the_graders_of_a_file(tmp_path):
    path = tmp_path / "graders.py"
    path.write_text(
        # With postponed annotations, a dataclass needs its module in sys.modules.
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "@dataclass(frozen=True)\n"
        "class GradeResult:\n"
        "    name: str\n"
        "def grade(evidence_dir, trajectory, fixture):\n"
        "    return GradeResult('fake')\n"
        "GRADERS = {'fake': grade}\n"
    )
    modules = set(sys.modules)
    graders = load_graders(path)
    assert graders.keys() == {"fake"}
    assert graders["fake"](tmp_path, {}, tmp_path).name == "fake"
    assert set(sys.modules) == modules
    assert list(tmp_path.iterdir()) == [path]  # no __pycache__ beside a protected file


def test_load_graders_reads_the_file_as_it_is_now(tmp_path):
    path = tmp_path / "graders.py"
    path.write_text("GRADERS = {'a': None}\n")
    assert load_graders(path) == {"a": None}
    path.write_text("GRADERS = {'b': None}\n")  # the same size, and maybe the same time
    assert load_graders(path) == {"b": None}


@pytest.mark.parametrize(
    "source",
    [
        None,
        "raise RuntimeError('broken')\n",
        "raise SystemExit(0)\n",
        "def broken(:\n",
        "OTHER = {}\n",
        "GRADERS = ['schema']\n",
    ],
    ids=["missing", "raises", "exits", "syntax", "no-graders", "not-a-dict"],
)
def test_load_graders_names_the_path_of_a_file_it_cannot_use(tmp_path, source):
    path = tmp_path / "graders.py"
    if source is not None:
        path.write_text(source)
    modules = set(sys.modules)
    with pytest.raises(ValueError) as raised:
        load_graders(path)
    assert str(path) in str(raised.value)
    assert set(sys.modules) == modules


def test_a_signal_while_the_graders_load_ends_the_worker(worker_signals, tmp_path):
    path = tmp_path / "graders.py"
    path.write_text("import signal\nsignal.raise_signal(signal.SIGTERM)\nGRADERS = {}\n")
    modules = set(sys.modules)
    with pytest.raises(SystemExit) as stopped:
        load_graders(path)
    assert stopped.value.code == 128 + signal.SIGTERM
    assert set(sys.modules) == modules


def test_load_graders_loads_the_repos_graders():
    graders = load_graders(GRADERS_PY)
    assert graders.keys() == {"schema", "planted_found", "distractor_not_flagged", "scope"}


@pytest.mark.parametrize(
    ("case", "failing"),
    [("known-pass", set()), ("fail-scope", {"scope"}), ("fail-planted-missed", {"planted_found"})],
)
def test_the_repos_graders_grade_a_recorded_case(case, failing):
    grades = grade_attempt(CASES / case, CLEAN, FIXTURE, load_graders(GRADERS_PY))
    assert [grade["grader"] for grade in grades] == [
        "distractor_not_flagged",
        "planted_found",
        "schema",
        "scope",
        *RULES,
    ]
    assert {grade["grader"] for grade in grades if not grade["passed"]} == failing


def context(**changes) -> SimpleNamespace:
    """The fields of an ``AttemptContext`` that ``grading_hook`` reads."""
    fields = {"fixture": True, "fixture_dir": FIXTURE, "graders_file": GRADERS_PY}
    return SimpleNamespace(**fields | changes)


def test_the_hook_grades_with_the_answer_key_and_the_graders_of_the_context():
    hook = grading_hook(context())
    graders = load_graders(GRADERS_PY)
    for case in ("known-pass", "fail-planted-missed"):
        assert hook(CASES / case, CLEAN) == grade_attempt(CASES / case, CLEAN, FIXTURE, graders)


def test_a_real_task_has_no_hook_even_with_paths():
    assert grading_hook(context(fixture=False)) is None


def test_a_fixture_folder_that_cannot_be_looked_up_is_a_failed_grade(tmp_path):
    name = "a" * 5000  # too long for any folder
    [grade] = grading_hook(context(fixture_dir=tmp_path / name))(tmp_path, CLEAN)
    assert (grade["grader"], grade["passed"]) == ("graders_loaded", False)
    assert str(tmp_path) not in grade["detail"]


def test_a_signal_while_the_hook_loads_the_graders_ends_the_worker(worker_signals, tmp_path):
    path = tmp_path / "graders.py"
    path.write_text("import signal\nsignal.raise_signal(signal.SIGTERM)\nGRADERS = {}\n")
    with pytest.raises(SystemExit) as stopped:
        grading_hook(context(graders_file=path))
    assert stopped.value.code == 128 + signal.SIGTERM


def test_results_come_in_name_order_before_the_process_rules():
    graders = {
        "b_pass": returns(result("b_pass", version=2, value=1, detail="all good")),
        "a_fail": returns(result("a_fail", passed=False, value=0.5, detail="1 of 2")),
    }
    grades = grade_all(graders)
    assert grades[:2] == [
        {"grader": "a_fail", "version": 3, "passed": False, "value": 0.5, "detail": "1 of 2"},
        {"grader": "b_pass", "version": 2, "passed": True, "value": 1.0, "detail": "all good"},
    ]
    assert [grade["grader"] for grade in grades[2:]] == RULES
    assert grade_all(dict(reversed(graders.items()))) == grades


@pytest.mark.parametrize("error", [KeyError("quoted evidence"), SystemExit(0)])
def test_a_grader_that_raises_fails_and_the_others_still_run(error):
    broken = raises(error)
    broken.version = 4
    grades = grade_all({"a": broken, "b": raises(error), "c": returns(result("c"))})
    detail = f"the grader raised {type(error).__name__}"
    failed = {"passed": False, "value": 0.0, "detail": detail}
    assert grades[0] == {"grader": "a", "version": 4, **failed}
    assert grades[1] == {"grader": "b", "version": 0, **failed}  # it has no version to name
    assert grades[2]["passed"] is True
    assert [grade["grader"] for grade in grades[3:]] == RULES


def test_an_interrupt_is_not_a_failed_grade():
    with pytest.raises(KeyboardInterrupt):
        grade_all({"fake": raises(KeyboardInterrupt())})


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_signal_while_grading_ends_the_worker(worker_signals, signum):
    def grade(evidence_dir, trajectory, fixture):
        signal.raise_signal(signum)

    with pytest.raises(SystemExit) as stopped:
        grade_all({"fake": grade})
    assert stopped.value.code == 128 + signum


@pytest.mark.parametrize(
    ("returned", "wrong"),
    [
        (None, "name, version, passed, value, detail"),
        (result(name="no_loops"), "name"),
        (result(version="1"), "version"),
        (result(version=-1), "version"),
        (result(passed=1), "passed"),
        (result(value=math.nan), "value"),
        (result(value=math.inf), "value"),
        (result(value=10**400), "value"),
        (result(value=True), "value"),
        (result(detail=None), "detail"),
    ],
    ids=[
        "nothing",
        "other-name",
        "text-version",
        "negative-version",
        "int-passed",
        "nan",
        "infinity",
        "huge",
        "bool-value",
        "no-detail",
    ],
)
def test_a_result_that_the_daemon_would_refuse_is_a_failure(returned, wrong):
    [grade, *rules] = grade_all({"fake": returns(returned)})
    assert grade == {
        "grader": "fake",
        "version": 0,
        "passed": False,
        "value": 0.0,
        "detail": f"the grader's result has an invalid {wrong}",
    }
    assert [rule["passed"] for rule in rules] == [True] * 3


def test_a_clean_trajectory_passes_every_process_rule():
    assert process_rules(CLEAN) == dict.fromkeys(RULES, True)


@pytest.mark.parametrize(
    ("change", "failing"),
    [
        ({"refusals": 1}, "no_refusals"),
        ({"caps_hit": "turns"}, "no_caps_hit"),
        ({"caps_hit": "wall_clock"}, "no_caps_hit"),
        ({"loops": 2}, "no_loops"),
        # A count that the harness doesn't expose isn't zero.
        ({"refusals": None}, "no_refusals"),
        ({"loops": None}, "no_loops"),
    ],
)
def test_each_process_rule_fails_alone(change, failing):
    assert process_rules(CLEAN | change) == {name: name != failing for name in RULES}


@pytest.mark.parametrize(
    ("key", "failing"),
    [("refusals", "no_refusals"), ("caps_hit", "no_caps_hit"), ("loops", "no_loops")],
)
def test_a_process_rule_without_its_input_fails(key, failing):
    trajectory = {name: value for name, value in CLEAN.items() if name != key}
    assert process_rules(trajectory) == {name: name != failing for name in RULES}


@pytest.mark.parametrize("complete", [0, None, True])
def test_an_incomplete_trajectory_fails_every_process_rule(complete):
    assert process_rules(CLEAN | {"complete": complete}) == dict.fromkeys(RULES, False)


def test_a_grader_cannot_change_the_summary_for_the_others():
    def tamper(evidence_dir, trajectory, fixture):
        trajectory["loops"] = 5
        return result("a")

    seen = []

    def look(evidence_dir, trajectory, fixture):
        seen.append(trajectory)
        return result("b")

    trajectory = dict(CLEAN)
    grades = grade_all({"a": tamper, "b": look}, trajectory)
    assert seen == [CLEAN]
    assert trajectory == CLEAN
    assert all(grade["passed"] for grade in grades)


def test_a_direct_call_writes_nothing(tmp_path):
    for name in ("review.json", "scope.json"):
        (tmp_path / name).write_bytes((CASES / "known-pass" / name).read_bytes())
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    grades = grade_attempt(tmp_path, CLEAN, FIXTURE, load_graders(GRADERS_PY))
    assert all(grade["passed"] for grade in grades)
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before
    json.dumps(grades, allow_nan=False)  # it can be sent
