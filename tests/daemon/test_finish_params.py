"""The type checks of ``worker.finish`` params and the settling of a contradictory ``ok``."""

import copy
import math
from dataclasses import replace

import pytest

from evalwright.adapters.base import Usage
from evalwright.core.types import TaskState, TerminalReason
from evalwright.daemon.finalize_rules import decide_finish
from evalwright.daemon.finish_params import FinishParams, parse_finish, settle_outcome
from evalwright.daemon.rpc import InvalidParamsError
from evalwright.worker.folders import EvidenceEntry

NOW = 1000
DELAYS = (60, 300, 1500)
MISSING = object()
MARKER = "marker-7f3a"
TOO_LARGE = 2**63

# The example payload of SPEC.md#workerfinish, with its placeholders filled in.
EXAMPLE = {
    "attempt_id": 41,
    "idempotency_key": "00000000-0000-0000-0000-000000000001",
    "auth": {"token": "the-runner-token"},
    "outcome": "ok",
    "error_code": None,
    "usage": {
        "cost_usd": 0.41,
        "input_tokens": 120000,
        "output_tokens": 4000,
        "duration_ms": 61500,
        "num_turns": 6,
        "model": "model-1",
        "harness_version": "1.2.3",
    },
    "evidence": [
        {"path": "review.md", "sha256": "a" * 64, "bytes": 3100},
        {"path": "review.json", "sha256": "b" * 64, "bytes": 2048},
        {"path": "scores.json", "sha256": "c" * 64, "bytes": 300},
        {"path": "trajectory.jsonl", "sha256": "d" * 64, "bytes": 9000},
        {"path": "grades.json", "sha256": "e" * 64, "bytes": 400},
        {"path": "run.json", "sha256": "0123456789abcdef" * 4, "bytes": 500},
    ],
    "trajectory": {
        "schema": 1,
        "source": "claude_stream",
        "complete": 1,
        "turns": 6,
        "tool_calls": 14,
        "tool_errors": 0,
        "retries": 0,
        "refusals": 0,
        "repeated_reads": 1,
        "loops": 0,
        "caps_hit": None,
        "tests_before_done": None,
        "subagents": 0,
        "unknown_events": 0,
        "wall_ms": 61500,
    },
    "scores": [{"name": "comments", "value": 4}],
    "grades": [
        {
            "grader": "anchors_valid",
            "version": 1,
            "passed": True,
            "value": 1.0,
            "detail": "4 of 4 on the diff",
        }
    ],
    "gate": {"artifacts": ["review.md", "review.json"]},
}

USAGE_COUNTS = ["input_tokens", "output_tokens", "duration_ms", "num_turns"]
TRAJECTORY_COUNTS = [
    *("turns", "tool_calls", "tool_errors", "retries", "refusals", "repeated_reads", "loops"),
    *("subagents", "unknown_events", "wall_ms"),
]


def payload(*changes):
    """The example with the value at each path replaced, added or, for ``MISSING``, removed."""
    params = copy.deepcopy(EXAMPLE)
    for path, value in changes:
        *parents, last = path
        target = params
        for key in parents:
            target = target[key]
        if value is MISSING:
            del target[last]
        else:
            target[last] = value
    return params


def refusal(params):
    with pytest.raises(InvalidParamsError) as caught:
        parse_finish(params)
    return str(caught.value)


def test_the_example_of_the_spec():
    finish = parse_finish(EXAMPLE)

    assert finish == FinishParams(
        idempotency_key=EXAMPLE["idempotency_key"],
        outcome=TerminalReason.OK,
        error_code=None,
        usage=Usage(**EXAMPLE["usage"]),
        evidence=tuple(EvidenceEntry(**entry) for entry in EXAMPLE["evidence"]),
        trajectory=EXAMPLE["trajectory"],
        scores=({"name": "comments", "value": 4},),
        grades=tuple(EXAMPLE["grades"]),
        gate_artifacts=("review.md", "review.json"),
    )
    assert type(finish.outcome) is TerminalReason
    assert type(finish.scores[0]["value"]) is float
    assert finish.grades[0]["passed"] is True


# The path of each field -> values that don't fit it, besides the marker. The marker is a string,
# so a field that takes any string gets it inside a list.
COUNT = [True, 4.0, -1, TOO_LARGE, [1]]
NUMBER = [True, math.inf, -math.inf, math.nan, 10**400, [1]]
STRING = [1, True, [MARKER], {MARKER: 1}]
NAME = ["", None, *STRING]
WRONG = {
    ("idempotency_key",): [None, MISSING, *STRING],
    ("outcome",): [None, MISSING, "worker_lost", "lease_lost", "OK", "", MARKER, *STRING],
    ("error_code",): ["", *STRING],
    ("usage",): [None, MISSING, MARKER, [], 1],
    ("usage", "cost_usd"): [-0.01, -1, MARKER, *NUMBER],
    **{("usage", name): [MARKER, *COUNT] for name in USAGE_COUNTS},
    ("usage", "model"): STRING,
    ("usage", "harness_version"): [None, MISSING, *STRING],
    ("evidence",): [None, MISSING, MARKER, {}, 1],
    ("evidence", 1): [None, MARKER, [], 1],
    ("evidence", 1, "path"): [None, MISSING, *STRING],
    ("evidence", 1, "sha256"): [
        *(None, MISSING, MARKER, "", "A" * 64, "a" * 63, "a" * 65, "g" * 64, "a" * 64 + "\n"),
        *STRING,
    ],
    ("evidence", 1, "bytes"): [None, MISSING, MARKER, *COUNT],
    ("trajectory",): [None, MISSING, MARKER, [], 1],
    ("trajectory", "schema"): [None, MISSING, MARKER, *COUNT],
    ("trajectory", "source"): [None, MISSING, "", MARKER, *STRING],
    ("trajectory", "caps_hit"): ["", MARKER, *STRING],
    ("trajectory", "tests_before_done"): [2, 1.0, False, MARKER, *COUNT],
    **{("trajectory", name): [MARKER, *COUNT] for name in TRAJECTORY_COUNTS},
    ("scores",): [None, MISSING, MARKER, {}, 1],
    ("scores", 0): [None, MARKER, [], 1],
    ("scores", 0, "name"): [MISSING, *NAME],
    ("scores", 0, "value"): [MARKER, *NUMBER],
    ("grades",): [None, MARKER, {}, 1],
    ("grades", 0): [None, MARKER, [], 1],
    ("grades", 0, "grader"): [MISSING, *NAME],
    ("grades", 0, "version"): [None, MISSING, MARKER, *COUNT],
    ("grades", 0, "passed"): [None, MISSING, MARKER, 0, 1, []],
    ("grades", 0, "value"): [MARKER, *NUMBER],
    ("grades", 0, "detail"): STRING,
    ("gate",): [MARKER, [], 1, False],
    ("gate", "artifacts"): [None, MISSING, MARKER, {}, 1],
    ("gate", "artifacts", 1): [None, *STRING],
}


def field_name(path):
    """A path as a message names it, like ``evidence[1].bytes``."""
    return "".join(f"[{key}]" if isinstance(key, int) else f".{key}" for key in path)[1:]


CASES = [(path, i) for path, values in WRONG.items() for i in range(len(values))]


@pytest.mark.parametrize(("path", "i"), CASES, ids=[f"{field_name(path)}-{i}" for path, i in CASES])
def test_a_value_that_does_not_fit_is_refused_by_its_field_name(path, i):
    message = refusal(payload((path, WRONG[path][i])))

    assert message.startswith(f"{field_name(path)} is not ")
    assert MARKER not in message


def test_the_table_of_wrong_values_has_every_field():
    fields = {(name,) for name in EXAMPLE} - {("attempt_id",), ("auth",)}
    fields |= {("usage", name) for name in EXAMPLE["usage"]}
    fields |= {("evidence", 1, name) for name in EXAMPLE["evidence"][1]}
    # ``complete`` takes any value.
    fields |= {("trajectory", name) for name in EXAMPLE["trajectory"] if name != "complete"}
    fields |= {("scores", 0, name) for name in EXAMPLE["scores"][0]}
    fields |= {("grades", 0, name) for name in EXAMPLE["grades"][0]}
    fields.add(("gate", "artifacts"))

    assert fields <= WRONG.keys()


def test_a_grader_named_twice_is_refused():
    grade = EXAMPLE["grades"][0] | {"grader": MARKER}

    message = refusal(payload((("grades",), [grade, EXAMPLE["grades"][0], grade])))

    assert "grades" in message
    assert MARKER not in message


@pytest.mark.parametrize(
    "path",
    [
        ("idempotency_key",),
        ("error_code",),
        ("usage", "model"),
        ("usage", "harness_version"),
        ("evidence", 0, "path"),
        ("scores", 0, "name"),
        ("grades", 0, "grader"),
        ("grades", 0, "detail"),
        ("gate", "artifacts", 0),
        ("trajectory", "complete"),
        ("trajectory", "ignored"),
    ],
    ids=field_name,
)
def test_a_lone_surrogate_is_refused(path):
    message = refusal(payload((path, f"{MARKER}\ud800")))

    assert message.startswith(f"{path[0]} ")
    assert MARKER not in message


def test_an_ignored_key_without_a_canonical_form_is_refused():
    deep = []
    for _ in range(100_000):
        deep = [deep]

    for params in (
        payload(((MARKER,), "\ud800")),
        payload(((MARKER,), math.inf)),
        payload(((f"{MARKER}\ud800",), 1)),
        payload(((MARKER,), deep)),
    ):
        message = refusal(params)
        assert message.startswith("params ")
        assert MARKER not in message


def test_auth_and_unknown_keys_are_ignored():
    params = payload(
        (("auth",), {"token": "\ud800"}),
        (("extra",), 1),
        (("usage", "extra"), 1),
        (("evidence", 0, "extra"), 1),
        (("trajectory", "extra"), 1),
        (("scores", 0, "extra"), 1),
        (("grades", 0, "extra"), 1),
        (("gate", "extra"), 1),
    )

    assert parse_finish(params) == parse_finish(EXAMPLE)


@pytest.mark.parametrize("outcome", ["ok", "error", "timeout", "cancelled"])
def test_an_allowed_outcome_becomes_a_terminal_reason(outcome):
    assert parse_finish(payload((("outcome",), outcome))).outcome is TerminalReason(outcome)


@pytest.mark.parametrize("value", [None, MISSING], ids=["null", "missing"])
def test_a_null_or_missing_value_is_none(value):
    usage = ["cost_usd", *USAGE_COUNTS, "model"]
    trajectory = ["caps_hit", "tests_before_done", *TRAJECTORY_COUNTS]

    finish = parse_finish(
        payload(
            (("error_code",), value),
            *((("usage", name), value) for name in usage),
            *((("trajectory", name), value) for name in trajectory),
            (("scores", 0, "value"), value),
            (("grades", 0, "value"), value),
            (("grades", 0, "detail"), value),
            (("gate",), value),
        )
    )

    assert finish.error_code is None
    assert finish.usage == Usage(None, None, None, None, None, None, harness_version="1.2.3")
    assert finish.trajectory == dict.fromkeys(trajectory) | {
        "schema": 1,
        "source": "claude_stream",
        "complete": 1,
    }
    assert finish.scores == ({"name": "comments", "value": None},)
    assert (finish.grades[0]["value"], finish.grades[0]["detail"]) == (None, None)
    assert finish.gate_artifacts is None


def test_empty_lists_and_missing_grades_are_empty_tuples():
    finish = parse_finish(
        payload(
            (("evidence",), []),
            (("scores",), []),
            (("grades",), MISSING),
            (("gate", "artifacts"), []),
        )
    )

    assert (finish.evidence, finish.scores, finish.grades) == ((), (), ())
    assert finish.gate_artifacts == ()


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("trajectory", "source"), "codex_jsonl"),
        (("trajectory", "source"), "sdk_trace"),
        (("trajectory", "caps_hit"), "turns"),
        (("trajectory", "caps_hit"), "wall_clock"),
        (("trajectory", "tests_before_done"), 0),
        (("trajectory", "tests_before_done"), 1),
        (("trajectory", "wall_ms"), TOO_LARGE - 1),
        (("usage", "input_tokens"), 0),
        (("usage", "cost_usd"), 0),
        (("scores", 0, "value"), -2.5),
        (("grades", 0, "passed"), False),
    ],
)
def test_the_other_allowed_values(path, value):
    finish = parse_finish(payload((path, value)))

    found = getattr(finish, path[0])
    for key in path[1:]:
        found = getattr(found, key) if isinstance(found, Usage) else found[key]
    assert found == value


@pytest.mark.parametrize("value", [0, True, "1", 1.0, 2, None, [1], MISSING])
def test_only_the_integer_1_is_complete(value):
    complete = parse_finish(payload((("trajectory", "complete"), value))).trajectory["complete"]

    assert (type(complete), complete) == (int, 0)


# Each contradiction of an ``ok``, in the order they are checked, and the ``error_code`` it gives.
SENT_CODE = (("error_code",), "SANDBOX_OFF")
CAP = (("trajectory", "caps_hit"), "turns")
INCOMPLETE = (("trajectory", "complete"), 0)
EMPTY_GATE = (("gate", "artifacts"), [])
CONTRADICTIONS = [
    pytest.param(SENT_CODE, "SANDBOX_OFF", TaskState.FAILED, id="error-code"),
    pytest.param(CAP, None, TaskState.FAILED, id="cap"),
    pytest.param(INCOMPLETE, "TRAJECTORY_INCOMPLETE", TaskState.QUEUED, id="incomplete"),
    pytest.param(EMPTY_GATE, "gate_request", TaskState.QUEUED, id="empty-gate"),
]
NO_GATE = (("gate",), None)


def decide(*changes, fixture=False, evidence_verified=True):
    """Parse, settle and decide a finish on attempt 1 of a running task."""
    finish = settle_outcome(parse_finish(payload(*changes)), fixture=fixture)
    return decide_finish(
        fixture=fixture,
        task_state=TaskState.RUNNING,
        attempt=1,
        outcome=finish.outcome,
        error_code=finish.error_code,
        caps_hit=finish.trajectory["caps_hit"],
        gate_artifacts=finish.gate_artifacts,
        evidence_paths=[entry.path for entry in finish.evidence],
        evidence_verified=evidence_verified,
        retry_delays=DELAYS,
        now=NOW,
    )


def test_a_real_ok_without_a_contradiction_opens_its_gate():
    decision = decide()

    assert (decision.terminal_reason, decision.open_gate) == (TerminalReason.OK, True)


@pytest.mark.parametrize(("change", "code", "task"), CONTRADICTIONS)
def test_a_contradictory_real_ok_records_an_error_and_opens_no_gate(change, code, task):
    decision = decide(change)

    assert (decision.terminal_reason, decision.error_code) == (TerminalReason.ERROR, code)
    assert decision.task_state is task
    assert decision.not_before == (NOW + 60 if task is TaskState.QUEUED else None)
    assert not decision.open_gate


@pytest.mark.parametrize(("change", "code", "task"), CONTRADICTIONS[:3])
def test_a_contradictory_fixture_ok_is_graded_as_an_error(change, code, task):
    alone = decide(change, NO_GATE, fixture=True)
    with_gate = decide(change, fixture=True)

    assert (alone.terminal_reason, alone.error_code) == (TerminalReason.ERROR, code)
    assert (with_gate.terminal_reason, with_gate.error_code) == (
        TerminalReason.ERROR,
        "INVALID_STATE",
    )
    assert alone.task_state is with_gate.task_state is TaskState.GRADED
    assert not alone.open_gate and not with_gate.open_gate


def test_an_empty_gate_on_a_fixture_is_still_a_gate():
    finish = parse_finish(payload(EMPTY_GATE))

    assert settle_outcome(finish, fixture=True) == finish
    assert decide(EMPTY_GATE, fixture=True).error_code == "INVALID_STATE"


@pytest.mark.parametrize("fixture", [False, True])
@pytest.mark.parametrize(("change", "code", "task"), CONTRADICTIONS)
def test_failed_evidence_comes_before_a_contradiction(change, code, task, fixture):
    decision = decide(change, fixture=fixture, evidence_verified=False)

    assert (decision.terminal_reason, decision.error_code) == (
        TerminalReason.ERROR,
        "EVIDENCE_MISSING",
    )
    assert not decision.open_gate


@pytest.mark.parametrize(
    ("first", "second", "code"),
    [
        (SENT_CODE, CAP, "SANDBOX_OFF"),
        (SENT_CODE, INCOMPLETE, "SANDBOX_OFF"),
        (SENT_CODE, EMPTY_GATE, "SANDBOX_OFF"),
        (CAP, INCOMPLETE, None),
        (CAP, EMPTY_GATE, None),
        (INCOMPLETE, EMPTY_GATE, "TRAJECTORY_INCOMPLETE"),
    ],
)
def test_the_first_of_two_contradictions_decides(first, second, code):
    finish = parse_finish(payload(first, second))

    # An empty gate that doesn't decide stays, like every other field.
    assert settle_outcome(finish, fixture=False) == replace(
        finish, outcome=TerminalReason.ERROR, error_code=code
    )


def test_an_empty_gate_that_decides_is_removed():
    finish = parse_finish(payload(EMPTY_GATE))

    assert settle_outcome(finish, fixture=False) == replace(
        finish, outcome=TerminalReason.ERROR, error_code="gate_request", gate_artifacts=None
    )


@pytest.mark.parametrize("fixture", [False, True])
@pytest.mark.parametrize("gate", [EXAMPLE["gate"], None])
def test_an_ok_without_a_contradiction_stays_as_it_is(gate, fixture):
    finish = parse_finish(payload((("gate",), gate)))

    assert settle_outcome(finish, fixture=fixture) == finish


@pytest.mark.parametrize("fixture", [False, True])
@pytest.mark.parametrize(
    "changes",
    [(), (SENT_CODE,), (CAP,), (INCOMPLETE,), (EMPTY_GATE,), (CAP, INCOMPLETE, EMPTY_GATE)],
)
@pytest.mark.parametrize("outcome", ["error", "timeout", "cancelled"])
def test_any_other_outcome_stays_as_it_is(outcome, changes, fixture):
    finish = parse_finish(payload((("outcome",), outcome), *changes))

    assert settle_outcome(finish, fixture=fixture) == finish
