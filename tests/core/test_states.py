"""The task state machine (SPEC.md#task-lifecycle)."""

import re
from pathlib import Path

import pytest

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.states import TRANSITIONS, allowed, check
from evalwright.core.types import TERMINAL_STATES, TaskState

SPEC = Path(__file__).resolve().parents[2] / "SPEC.md"

# Written out by hand, not derived from TRANSITIONS. None means the task is new.
ROWS = [
    (None, TaskState.QUEUED, "user"),
    (TaskState.QUEUED, TaskState.PREFLIGHT, "core"),
    (TaskState.PREFLIGHT, TaskState.QUEUED, "core"),
    (TaskState.PREFLIGHT, TaskState.RUNNING, "core"),
    (TaskState.PREFLIGHT, TaskState.FAILED, "core"),
    (TaskState.RUNNING, TaskState.WAITING_GATE, "core"),
    (TaskState.RUNNING, TaskState.GRADED, "core"),
    (TaskState.RUNNING, TaskState.QUEUED, "core"),
    (TaskState.RUNNING, TaskState.FAILED, "core"),
    (TaskState.QUEUED, TaskState.CANCELLED, "user"),
    (TaskState.PREFLIGHT, TaskState.CANCELLED, "user"),
    (TaskState.RUNNING, TaskState.CANCELLED, "user"),
    (TaskState.WAITING_GATE, TaskState.CANCELLED, "user"),
    (TaskState.WAITING_GATE, TaskState.DONE, "user"),
    (TaskState.DONE, TaskState.WAITING_GATE, "core"),
]
PAIRS = {(frm, to) for frm, to, _ in ROWS}
UNLISTED = [(frm, to) for frm in [None, *TaskState] for to in TaskState if (frm, to) not in PAIRS]
OTHER_ACTOR = {"user": "core", "core": "user"}


def _assert_refused(frm, to, actor):
    assert allowed(frm, to, actor) is False
    with pytest.raises(EvalwrightError) as caught:
        check(frm, to, actor)
    assert caught.value.code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize(("frm", "to", "actor"), ROWS)
def test_a_listed_transition_is_allowed(frm, to, actor):
    assert allowed(frm, to, actor) is True
    assert check(frm, to, actor) is None


@pytest.mark.parametrize(("frm", "to", "actor"), ROWS)
def test_a_listed_transition_is_refused_for_any_other_actor(frm, to, actor):
    _assert_refused(frm, to, OTHER_ACTOR[actor])
    _assert_refused(frm, to, "stranger")


@pytest.mark.parametrize(("frm", "to"), UNLISTED)
def test_an_unlisted_transition_is_refused(frm, to):
    _assert_refused(frm, to, "user")
    _assert_refused(frm, to, "core")


def test_the_unlisted_pairs_cover_everything_else():
    assert len(PAIRS) == 15
    assert len(UNLISTED) == 9 * 8 - 15
    assert {(state, state) for state in TaskState} <= set(UNLISTED)


def test_transitions_are_exactly_the_expected_ones():
    assert set(TRANSITIONS) == PAIRS
    assert TRANSITIONS == {(frm, to): frozenset({actor}) for frm, to, actor in ROWS}
    assert all(isinstance(actors, frozenset) for actors in TRANSITIONS.values())


def test_transitions_match_the_spec_table():
    section = SPEC.read_text(encoding="utf-8").split("\n## Task lifecycle\n")[1].split("\n## ")[0]
    rows = re.findall(r"^\| (.+?) \| `(\w+)` \| .+ \| (user|core) \|$", section, re.M)
    expected = {
        (None if frm == "(new)" else frm.strip("`"), to): {actor}
        for sources, to, actor in rows
        for frm in sources.split(", ")
    }
    assert TRANSITIONS == expected


def test_the_only_way_out_of_a_terminal_state_is_reopening_a_done_task():
    leaving = {pair: actors for pair, actors in TRANSITIONS.items() if pair[0] in TERMINAL_STATES}
    assert leaving == {(TaskState.DONE, TaskState.WAITING_GATE): {"core"}}


@pytest.mark.parametrize(
    ("to", "source"),
    [(TaskState.GRADED, TaskState.RUNNING), (TaskState.DONE, TaskState.WAITING_GATE)],
)
def test_the_only_source(to, source):
    assert [frm for frm, target in TRANSITIONS if target is to] == [source]
