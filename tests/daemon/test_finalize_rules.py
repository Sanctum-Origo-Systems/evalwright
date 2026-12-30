"""The outcome rules of a finish (SPEC.md#task-lifecycle and SPEC.md#finalize)."""

import ast
from dataclasses import replace
from itertools import product
from pathlib import Path

import pytest

from evalwright.core import states
from evalwright.core.types import AttemptState, TaskState, TerminalReason
from evalwright.daemon import finalize_rules
from evalwright.daemon.finalize_rules import FinishDecision, decide_finish

NOW = 1000
DELAYS = (60, 300, 1500)

EVIDENCE = ("review.md", "review.json", "run.json")
GATE = ("review.md", "review.json")
OUTSIDE = ("review.md", "notes.md")  # notes.md is not in the evidence

OK, ERROR, TIMEOUT, CANCELLED = OUTCOMES = (
    TerminalReason.OK,
    TerminalReason.ERROR,
    TerminalReason.TIMEOUT,
    TerminalReason.CANCELLED,
)
CODES = {OK: None, ERROR: "output_schema", TIMEOUT: None, CANCELLED: None}
GATES = (None, GATE, OUTSIDE)
# Each with the ``fail_reason`` it gives. No runner sends the two that are a ``harness_exit``.
NOT_RETRYABLE_CODES = {
    "EVIDENCE_MISSING": "evidence_missing",
    "LABEL_BLOCKED": "harness_exit",
    "PREFLIGHT_FAILED": "harness_exit",
    "SANDBOX_OFF": "sandbox_off",
    "SELFTEST_REQUIRED": "preflight_failed",
}


def finish(**changes):
    """The arguments of a real ``ok`` finish with a valid gate, with some of them changed."""
    return {
        "fixture": False,
        "task_state": TaskState.RUNNING,
        "attempt": 1,
        "outcome": OK,
        "error_code": None,
        "caps_hit": None,
        "gate_artifacts": GATE,
        "evidence_paths": EVIDENCE,
        "evidence_verified": True,
        "retry_delays": DELAYS,
        "now": NOW,
    } | changes


def real(**changes):
    return finish(**changes)


def fixture(**changes):
    return finish(**{"fixture": True, "gate_artifacts": None} | changes)


def cancelled(**changes):
    return finish(**{"task_state": TaskState.CANCELLED} | changes)


def cancelled_fixture(**changes):
    return fixture(**{"task_state": TaskState.CANCELLED} | changes)


def decision(
    attempt, task, not_before=None, *, why=(None, None), opens=False, ignored=False, void=False
):
    """The expected result. ``attempt`` is its terminal reason, state and error code.

    ``why`` is the ``fail_code`` and the ``fail_reason`` of a task that fails.
    """
    reason, state, code = attempt
    fail_code, fail_reason = why
    return FinishDecision(
        terminal_reason=TerminalReason(reason),
        attempt_state=AttemptState(state),
        error_code=code,
        task_state=TaskState(task),
        not_before=not_before,
        open_gate=opens,
        gate_ignored=ignored,
        void_grades=void,
        fail_code=fail_code,
        fail_reason=fail_reason,
    )


SENT_OK = ("ok", "ok", None)
SENT_ERROR = ("error", "error", "output_schema")
SENT_TIMEOUT = ("timeout", "killed", None)
SENT_CANCELLED = ("cancelled", "cancelled", None)
NO_GATE = ("error", "error", "gate_request")
FIXTURE_GATE = ("error", "error", "INVALID_STATE")
UNVERIFIED = ("error", "error", "EVIDENCE_MISSING")

NO_GATE_WHY = (None, "output_check: gate_request")
TIMEOUT_WHY = (None, "wall_clock_cap")
UNVERIFIED_WHY = ("EVIDENCE_MISSING", "evidence_missing")

FAILING = {"outcome": ERROR, "error_code": "output_schema"}
BAD_EVIDENCE = {"evidence_verified": False}

# name -> the arguments and the expected result
TABLE = {
    # Real, ok.
    "real-ok-gate": (real(), decision(SENT_OK, "waiting_gate", opens=True)),
    "real-ok-gate-attempt-4": (
        real(attempt=4),
        decision(SENT_OK, "waiting_gate", opens=True),
    ),
    "real-ok-gate-names-all-evidence": (
        real(gate_artifacts=EVIDENCE),
        decision(SENT_OK, "waiting_gate", opens=True),
    ),
    "real-ok-no-gate-1": (real(gate_artifacts=None), decision(NO_GATE, "queued", NOW + 60)),
    "real-ok-no-gate-2": (
        real(gate_artifacts=None, attempt=2),
        decision(NO_GATE, "queued", NOW + 300),
    ),
    "real-ok-no-gate-3": (
        real(gate_artifacts=None, attempt=3),
        decision(NO_GATE, "queued", NOW + 1500),
    ),
    "real-ok-no-gate-4": (
        real(gate_artifacts=None, attempt=4),
        decision(NO_GATE, "failed", why=NO_GATE_WHY),
    ),
    "real-ok-outside-gate-1": (
        real(gate_artifacts=OUTSIDE),
        decision(NO_GATE, "queued", NOW + 60),
    ),
    "real-ok-outside-gate-2": (
        real(gate_artifacts=OUTSIDE, attempt=2),
        decision(NO_GATE, "queued", NOW + 300),
    ),
    "real-ok-outside-gate-3": (
        real(gate_artifacts=OUTSIDE, attempt=3),
        decision(NO_GATE, "queued", NOW + 1500),
    ),
    "real-ok-outside-gate-4": (
        real(gate_artifacts=OUTSIDE, attempt=4),
        decision(NO_GATE, "failed", why=NO_GATE_WHY),
    ),
    "real-ok-no-gate-cap-hit": (
        real(gate_artifacts=None, caps_hit="turns"),
        decision(NO_GATE, "failed", why=(None, "turn_cap")),
    ),
    # The delays are the caller's.
    "one-delay-1": (
        real(gate_artifacts=None, retry_delays=(120,)),
        decision(NO_GATE, "queued", NOW + 120),
    ),
    "one-delay-2": (
        real(gate_artifacts=None, retry_delays=(120,), attempt=2),
        decision(NO_GATE, "failed", why=NO_GATE_WHY),
    ),
    "no-delays": (
        real(gate_artifacts=None, retry_delays=()),
        decision(NO_GATE, "failed", why=NO_GATE_WHY),
    ),
    # Real, not ok.
    "real-error-1": (
        real(**FAILING, gate_artifacts=None),
        decision(SENT_ERROR, "queued", NOW + 60),
    ),
    "real-error-2": (
        real(**FAILING, gate_artifacts=None, attempt=2),
        decision(SENT_ERROR, "queued", NOW + 300),
    ),
    "real-error-3": (
        real(**FAILING, gate_artifacts=None, attempt=3),
        decision(SENT_ERROR, "queued", NOW + 1500),
    ),
    "real-error-4": (
        real(**FAILING, gate_artifacts=None, attempt=4),
        decision(SENT_ERROR, "failed", why=(None, "output_check: output_schema")),
    ),
    "real-error-no-code": (
        real(outcome=ERROR, gate_artifacts=None),
        decision(("error", "error", None), "queued", NOW + 60),
    ),
    "real-error-turns": (
        real(**FAILING, gate_artifacts=None, caps_hit="turns"),
        decision(SENT_ERROR, "failed", why=(None, "turn_cap")),
    ),
    "real-error-wall-clock": (
        real(**FAILING, gate_artifacts=None, caps_hit="wall_clock"),
        decision(SENT_ERROR, "failed", why=TIMEOUT_WHY),
    ),
    **{
        f"real-error-{code}": (
            real(outcome=ERROR, error_code=code, gate_artifacts=None),
            decision(("error", "error", code), "failed", why=(code, reason)),
        )
        for code, reason in NOT_RETRYABLE_CODES.items()
    },
    "real-timeout": (
        real(outcome=TIMEOUT, gate_artifacts=None),
        decision(SENT_TIMEOUT, "failed", why=TIMEOUT_WHY),
    ),
    "real-cancelled": (
        real(outcome=CANCELLED, gate_artifacts=None),
        decision(SENT_CANCELLED, "failed", why=(None, "cancelled")),
    ),
    "real-error-gate": (
        real(**FAILING),
        decision(SENT_ERROR, "queued", NOW + 60, ignored=True),
    ),
    "real-timeout-gate": (
        real(outcome=TIMEOUT),
        decision(SENT_TIMEOUT, "failed", why=TIMEOUT_WHY, ignored=True),
    ),
    # Fixture.
    "fixture-ok-1": (fixture(), decision(SENT_OK, "graded")),
    "fixture-ok-4": (fixture(attempt=4), decision(SENT_OK, "graded")),
    "fixture-error-1": (fixture(**FAILING), decision(SENT_ERROR, "graded")),
    "fixture-error-4": (fixture(**FAILING, attempt=4), decision(SENT_ERROR, "graded")),
    "fixture-timeout-1": (fixture(outcome=TIMEOUT), decision(SENT_TIMEOUT, "graded")),
    "fixture-timeout-4": (
        fixture(outcome=TIMEOUT, attempt=4),
        decision(SENT_TIMEOUT, "graded"),
    ),
    "fixture-cancelled": (
        fixture(outcome=CANCELLED),
        decision(SENT_CANCELLED, "failed", why=(None, "cancelled")),
    ),
    **{
        f"fixture-{outcome}-gate": (
            fixture(outcome=outcome, error_code=CODES[outcome], gate_artifacts=GATE),
            decision(FIXTURE_GATE, "graded"),
        )
        for outcome in OUTCOMES
    },
    # The evidence failed verification.
    "real-ok-gate-unverified": (
        real(**BAD_EVIDENCE),
        decision(UNVERIFIED, "failed", why=UNVERIFIED_WHY, void=True),
    ),
    "real-ok-no-gate-unverified": (
        real(**BAD_EVIDENCE, gate_artifacts=None),
        decision(UNVERIFIED, "failed", why=UNVERIFIED_WHY, void=True),
    ),
    "real-error-gate-unverified": (
        real(**BAD_EVIDENCE, **FAILING),
        decision(UNVERIFIED, "failed", why=UNVERIFIED_WHY, ignored=True, void=True),
    ),
    "fixture-ok-unverified": (
        fixture(**BAD_EVIDENCE),
        decision(UNVERIFIED, "graded", void=True),
    ),
    "fixture-ok-gate-unverified": (
        fixture(**BAD_EVIDENCE, gate_artifacts=GATE),
        decision(UNVERIFIED, "graded", void=True),
    ),
    "cancelled-real-unverified": (
        cancelled(**BAD_EVIDENCE),
        decision(UNVERIFIED, "cancelled", void=True),
    ),
    "cancelled-fixture-unverified": (
        cancelled_fixture(**BAD_EVIDENCE),
        decision(UNVERIFIED, "cancelled", void=True),
    ),
    # The user cancelled the task.
    "cancelled-real-ok-gate": (cancelled(), decision(SENT_OK, "cancelled")),
    "cancelled-real-ok-no-gate": (
        cancelled(gate_artifacts=None),
        decision(NO_GATE, "cancelled"),
    ),
    "cancelled-real-ok-outside-gate": (
        cancelled(gate_artifacts=OUTSIDE),
        decision(NO_GATE, "cancelled"),
    ),
    "cancelled-real-error": (
        cancelled(**FAILING, gate_artifacts=None),
        decision(SENT_ERROR, "cancelled"),
    ),
    "cancelled-real-error-gate": (
        cancelled(**FAILING),
        decision(SENT_ERROR, "cancelled", ignored=True),
    ),
    "cancelled-real-timeout": (
        cancelled(outcome=TIMEOUT, gate_artifacts=None),
        decision(SENT_TIMEOUT, "cancelled"),
    ),
    "cancelled-real-cancelled": (
        cancelled(outcome=CANCELLED, gate_artifacts=None),
        decision(SENT_CANCELLED, "cancelled"),
    ),
    "cancelled-fixture-ok": (cancelled_fixture(), decision(SENT_OK, "cancelled")),
    "cancelled-fixture-error": (
        cancelled_fixture(**FAILING),
        decision(SENT_ERROR, "cancelled"),
    ),
    "cancelled-fixture-timeout": (
        cancelled_fixture(outcome=TIMEOUT),
        decision(SENT_TIMEOUT, "cancelled"),
    ),
    "cancelled-fixture-cancelled": (
        cancelled_fixture(outcome=CANCELLED),
        decision(SENT_CANCELLED, "cancelled"),
    ),
    "cancelled-fixture-gate": (
        cancelled_fixture(gate_artifacts=GATE),
        decision(FIXTURE_GATE, "cancelled"),
    ),
}


@pytest.mark.parametrize(("args", "expected"), TABLE.values(), ids=TABLE)
def test_each_rule_decides_every_field(args, expected):
    result = decide_finish(**args)

    assert result == expected
    assert decide_finish(**args) == result
    if args["task_state"] is TaskState.RUNNING:
        states.check(TaskState.RUNNING, result.task_state, "core")


@pytest.mark.parametrize("attempt", [1, 4])
@pytest.mark.parametrize("gate", GATES)
@pytest.mark.parametrize("outcome", OUTCOMES)
@pytest.mark.parametrize(
    ("make", "task"),
    [
        (real, "failed"),
        (fixture, "graded"),
        (cancelled, "cancelled"),
        (cancelled_fixture, "cancelled"),
    ],
)
def test_failed_evidence_decides_every_finish(make, task, outcome, gate, attempt):
    result = decide_finish(
        **make(
            outcome=outcome,
            error_code=CODES[outcome],
            gate_artifacts=gate,
            attempt=attempt,
            evidence_verified=False,
        )
    )

    # Whether the gate counts as ignored depends on what was sent, not on the evidence.
    why = UNVERIFIED_WHY if task == "failed" else (None, None)
    assert replace(result, gate_ignored=False) == decision(UNVERIFIED, task, why=why, void=True)


@pytest.mark.parametrize("gate", GATES)
@pytest.mark.parametrize("outcome", OUTCOMES)
@pytest.mark.parametrize("is_fixture", [False, True])
def test_a_cancelled_task_stays_cancelled_and_its_attempt_is_decided_as_usual(
    is_fixture, outcome, gate
):
    args = finish(
        fixture=is_fixture, outcome=outcome, error_code=CODES[outcome], gate_artifacts=gate
    )
    running = decide_finish(**args)

    result = decide_finish(**args | {"task_state": TaskState.CANCELLED})

    assert result == replace(
        running,
        task_state=TaskState.CANCELLED,
        not_before=None,
        open_gate=False,
        fail_code=None,
        fail_reason=None,
    )


# How the last attempt of a task ended -> the task's ``fail_code`` and ``fail_reason``. The daemon
# alone ends one as ``worker_lost`` or ``lease_lost``: see ``test_leases.py``.
WHY = {
    "turn-cap": ({"caps_hit": "turns"}, (None, "turn_cap")),
    "wall-clock-cap": ({"outcome": TIMEOUT, "caps_hit": "wall_clock"}, (None, "wall_clock_cap")),
    "timeout-alone": ({"outcome": TIMEOUT}, (None, "wall_clock_cap")),
    "gate-request": ({"error_code": "gate_request"}, (None, "output_check: gate_request")),
    "artifact-unsafe": ({"error_code": "artifact_unsafe"}, (None, "output_check: artifact_unsafe")),
    "another-check": ({"error_code": "check_2"}, (None, "output_check: check_2")),
    "evidence-missing": (
        {"error_code": "EVIDENCE_MISSING"},
        ("EVIDENCE_MISSING", "evidence_missing"),
    ),
    "sandbox-off": ({"error_code": "SANDBOX_OFF"}, ("SANDBOX_OFF", "sandbox_off")),
    "no-code": ({}, (None, "harness_exit")),
    "another-code": (
        {"error_code": "TRAJECTORY_INCOMPLETE"},
        ("TRAJECTORY_INCOMPLETE", "harness_exit"),
    ),
    # The runner says so on its own, as the task isn't cancelled.
    "cancelled": ({"outcome": CANCELLED}, (None, "cancelled")),
    # No name of a check or of an ``ErrorCode``, so it stays out of the task's row.
    "text": ({"error_code": "the harness said no"}, (None, "harness_exit")),
    "two-lines": ({"error_code": "gate_request\nmore"}, (None, "harness_exit")),
    "not-ascii": ({"error_code": "pr\u00fcfung"}, (None, "harness_exit")),
    "unknown-code": ({"error_code": "NO_SUCH_CODE"}, (None, "harness_exit")),
    # Two at once.
    "sandbox-off-and-cap": (
        {"error_code": "SANDBOX_OFF", "caps_hit": "turns"},
        ("SANDBOX_OFF", "sandbox_off"),
    ),
    "unverified-and-cap": ({"evidence_verified": False, "caps_hit": "turns"}, UNVERIFIED_WHY),
    "incomplete-and-cap": (
        {"error_code": "TRAJECTORY_INCOMPLETE", "caps_hit": "turns"},
        ("TRAJECTORY_INCOMPLETE", "turn_cap"),
    ),
    "timeout-after-the-turn-cap": (
        {"outcome": TIMEOUT, "caps_hit": "turns"},
        (None, "wall_clock_cap"),
    ),
}


@pytest.mark.parametrize(("ending", "why"), WHY.values(), ids=WHY)
def test_a_task_that_fails_says_why(ending, why):
    args = {"outcome": ERROR, "gate_artifacts": None, "attempt": 4} | ending

    result = decide_finish(**real(**args))

    assert result.task_state is TaskState.FAILED
    assert (result.fail_code, result.fail_reason) == why

    result = decide_finish(**cancelled(**args))

    assert (result.fail_code, result.fail_reason) == (None, None)


@pytest.mark.parametrize(
    ("ending", "reason"),
    [
        ({"error_code": "provider_error"}, "provider_error"),
        ({"error_code": "provider_error_100"}, "provider_error: 100"),
        ({"error_code": "provider_error_400"}, "provider_error: 400"),
        ({"error_code": "provider_error_599"}, "provider_error: 599"),
        ({"error_code": "provider_error_400", "caps_hit": "turns"}, "turn_cap"),
        ({"error_code": "provider_error_400", "outcome": TIMEOUT}, "wall_clock_cap"),
        # No code of a runner's. They are read as the name of a check, or as text.
        ({"error_code": "provider_error_99"}, "output_check: provider_error_99"),
        ({"error_code": "provider_error_600"}, "output_check: provider_error_600"),
        ({"error_code": "provider_error_"}, "output_check: provider_error_"),
        ({"error_code": "other_provider_error_400"}, "output_check: other_provider_error_400"),
        ({"error_code": "provider_error_400\n"}, "harness_exit"),
        ({"error_code": "provider_error_400 fox"}, "harness_exit"),
    ],
)
def test_a_task_that_the_provider_failed_says_so(ending, reason):
    args = {"outcome": ERROR, "gate_artifacts": None, "attempt": 4} | ending

    result = decide_finish(**real(**args))

    assert result.task_state is TaskState.FAILED
    assert (result.fail_code, result.fail_reason) == (None, reason)


@pytest.mark.parametrize("code", ["provider_error", "provider_error_400", "provider_error_529"])
@pytest.mark.parametrize(("attempt", "delay"), [(1, 60), (2, 300), (3, 1500)])
def test_a_provider_error_is_retried_like_any_other_exit(code, attempt, delay):
    args = {"outcome": ERROR, "gate_artifacts": None, "attempt": attempt}

    result = decide_finish(**real(**args, error_code=code))

    assert (result.task_state, result.not_before) == (TaskState.QUEUED, NOW + delay)
    assert (result.error_code, result.fail_reason) == (code, None)
    assert replace(result, error_code=None) == decide_finish(**real(**args))


@pytest.mark.parametrize("attempt", [1, 2, 3, 4])
@pytest.mark.parametrize("caps_hit", [None, "turns", "wall_clock"])
@pytest.mark.parametrize("gate", [GATE, OUTSIDE, ()])
@pytest.mark.parametrize("outcome", [ERROR, TIMEOUT, CANCELLED])
def test_an_ignored_gate_changes_only_its_flag(outcome, gate, caps_hit, attempt):
    args = real(outcome=outcome, error_code=CODES[outcome], caps_hit=caps_hit, attempt=attempt)

    with_gate = decide_finish(**args | {"gate_artifacts": gate})
    without_gate = decide_finish(**args | {"gate_artifacts": None})

    assert (with_gate.gate_ignored, with_gate.open_gate) == (True, False)
    assert with_gate == replace(without_gate, gate_ignored=True)


def test_core_may_make_every_move_of_a_running_task():
    for is_fixture, outcome, gate, verified, attempt in product(
        [False, True], OUTCOMES, GATES, [False, True], [1, 4]
    ):
        result = decide_finish(
            **finish(
                fixture=is_fixture,
                outcome=outcome,
                error_code=CODES[outcome],
                gate_artifacts=gate,
                evidence_verified=verified,
                attempt=attempt,
            )
        )
        states.check(TaskState.RUNNING, result.task_state, "core")


def test_the_module_imports_only_data_types():
    tree = ast.parse(Path(finalize_rules.__file__).read_text(encoding="utf-8"))
    imports = [node for node in ast.walk(tree) if isinstance(node, ast.Import)]
    modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}

    assert imports == []
    assert modules == {
        "collections.abc",
        "dataclasses",
        "evalwright.core.errors",
        "evalwright.core.types",
    }
