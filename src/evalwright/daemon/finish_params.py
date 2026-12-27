"""The params of ``worker.finish``, checked before ``finalize()`` works with them.

``parse_finish`` refuses params that don't fit SPEC.md#workerfinish. ``settle_outcome`` turns an
``ok`` that the rest of the finish contradicts into ``error``. It isn't refused, because a refused
finish would end as a lost worker and be retried.
"""

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

from evalwright.adapters.base import Usage
from evalwright.core.errors import ErrorCode
from evalwright.core.types import TerminalReason
from evalwright.daemon.finalize_rules import _GATE_REQUEST
from evalwright.daemon.rpc import InvalidParamsError
from evalwright.security import signing
from evalwright.worker.folders import EvidenceEntry

_MAX_COUNT = 2**63 - 1  # the largest integer SQLite holds
_SHA256 = re.compile("[0-9a-f]{64}")

# ``worker_lost`` and ``lease_lost`` are set only by the daemon.
_OUTCOMES = (
    TerminalReason.OK,
    TerminalReason.ERROR,
    TerminalReason.TIMEOUT,
    TerminalReason.CANCELLED,
)
_SOURCES = ("claude_stream", "codex_jsonl", "sdk_trace")
_CAPS = ("turns", "wall_clock")
_TRAJECTORY_COUNTS = (
    "turns",
    "tool_calls",
    "tool_errors",
    "retries",
    "refusals",
    "repeated_reads",
    "loops",
    "subagents",
    "unknown_events",
    "wall_ms",
)
_FIELDS = frozenset(
    {
        "idempotency_key",
        "outcome",
        "error_code",
        "usage",
        "evidence",
        "trajectory",
        "scores",
        "grades",
        "gate",
    }
)


@dataclass(frozen=True)
class FinishParams:
    """What a runner sent with ``worker.finish``, with every value of the right type."""

    idempotency_key: str
    outcome: TerminalReason
    error_code: str | None
    usage: Usage
    evidence: tuple[EvidenceEntry, ...]
    trajectory: Mapping[str, object]  # the summary, with every key; one not sent is None
    scores: tuple[Mapping[str, object], ...]
    grades: tuple[Mapping[str, object], ...]
    gate_artifacts: tuple[str, ...] | None  # None: no gate request


def parse_finish(params: Mapping[str, object]) -> FinishParams:
    """Check the type of every field. Keys that aren't a field's are ignored.

    A missing value counts as null, which not every field may be. Numbers become floats, as the
    store holds them.

    Raises ``InvalidParamsError`` for a value that doesn't fit, and for params without a canonical
    form, which ``request_sha256`` couldn't hash. Its message names the field and holds no value.
    """
    finish = FinishParams(
        idempotency_key=_string("idempotency_key", params.get("idempotency_key")),
        outcome=TerminalReason(_choice("outcome", params.get("outcome"), _OUTCOMES)),
        error_code=_optional(_name, "error_code", params.get("error_code")),
        usage=_usage(params.get("usage")),
        evidence=tuple(
            EvidenceEntry(
                path=_string(f"{field}.path", entry.get("path")),
                sha256=_sha256(f"{field}.sha256", entry.get("sha256")),
                bytes=_count(f"{field}.bytes", entry.get("bytes")),
            )
            for field, entry in _objects("evidence", params.get("evidence"))
        ),
        trajectory=_trajectory(params.get("trajectory")),
        scores=tuple(
            {
                "name": _name(f"{field}.name", score.get("name")),
                "value": _optional(_number, f"{field}.value", score.get("value")),
            }
            for field, score in _objects("scores", params.get("scores"))
        ),
        grades=_grades(params.get("grades", [])),
        gate_artifacts=_optional(_gate_artifacts, "gate", params.get("gate")),
    )
    _check_canonical(params)
    return finish


def settle_outcome(finish: FinishParams, *, fixture: bool) -> FinishParams:
    """Make an ``ok`` that the rest of the finish contradicts an ``error``, for ``decide_finish``.

    The first contradiction decides the ``error_code``. ``finish`` comes back as it is if there is
    none, or if its outcome isn't ``ok``.
    """
    if finish.outcome is not TerminalReason.OK:
        return finish
    failed = replace(finish, outcome=TerminalReason.ERROR)
    if finish.error_code is not None or finish.trajectory["caps_hit"] is not None:
        return failed  # with the code that was sent, or none for a cap
    if finish.trajectory["complete"] != 1:
        return replace(failed, error_code=ErrorCode.TRAJECTORY_INCOMPLETE.name)
    if not fixture and finish.gate_artifacts == ():
        return replace(failed, error_code=_GATE_REQUEST, gate_artifacts=None)
    return finish


def _usage(value: object) -> Usage:
    usage = _object("usage", value)
    counts = {
        name: _optional(_count, f"usage.{name}", usage.get(name))
        for name in ("input_tokens", "output_tokens", "duration_ms", "num_turns")
    }
    return Usage(
        cost_usd=_optional(_cost, "usage.cost_usd", usage.get("cost_usd")),
        **counts,
        model=_optional(_string, "usage.model", usage.get("model")),
        harness_version=_string("usage.harness_version", usage.get("harness_version")),
    )


def _trajectory(value: object) -> dict[str, object]:
    sent = _object("trajectory", value)
    complete, caps_hit = sent.get("complete"), sent.get("caps_hit")
    tests = _optional(_count, "trajectory.tests_before_done", sent.get("tests_before_done"))
    if tests not in (0, 1, None):
        raise _invalid("trajectory.tests_before_done", "1, 0 or null")
    return {
        "schema": _count("trajectory.schema", sent.get("schema")),
        "source": _choice("trajectory.source", sent.get("source"), _SOURCES),
        "complete": 1 if type(complete) is int and complete == 1 else 0,
        "caps_hit": None if caps_hit is None else _choice("trajectory.caps_hit", caps_hit, _CAPS),
        "tests_before_done": tests,
        **{
            name: _optional(_count, f"trajectory.{name}", sent.get(name))
            for name in _TRAJECTORY_COUNTS
        },
    }


def _grades(value: object) -> tuple[Mapping[str, object], ...]:
    grades = tuple(
        {
            "grader": _name(f"{field}.grader", grade.get("grader")),
            "version": _count(f"{field}.version", grade.get("version")),
            "passed": _boolean(f"{field}.passed", grade.get("passed")),
            "value": _optional(_number, f"{field}.value", grade.get("value")),
            "detail": _optional(_string, f"{field}.detail", grade.get("detail")),
        }
        for field, grade in _objects("grades", value)
    )
    if len({grade["grader"] for grade in grades}) < len(grades):
        # The table holds one row for each grader of an attempt.
        raise InvalidParamsError("grades has the same grader twice")
    return grades


def _gate_artifacts(field: str, value: object) -> tuple[str, ...]:
    field, artifacts = f"{field}.artifacts", _object(field, value).get("artifacts")
    return tuple(_string(f"{field}[{i}]", path) for i, path in enumerate(_list(field, artifacts)))


def _check_canonical(params: Mapping[str, object]) -> None:
    """Refuse a lone surrogate, infinity or very deep nesting, also under a key that is ignored."""
    for name, value in params.items():
        if name == "auth":
            continue
        try:
            signing.canonical({name: value})
        except (ValueError, RecursionError):
            # The name of an ignored key is the caller's text too. The cause may quote the value.
            field = name if name in _FIELDS else "params"
            raise InvalidParamsError(f"{field} has no canonical JSON form") from None


# Each of these returns the value of a field if it fits, and otherwise raises.


def _invalid(field: str, expected: str) -> InvalidParamsError:
    return InvalidParamsError(f"{field} is not {expected}")


def _optional[T](check: Callable[[str, object], T], field: str, value: object) -> T | None:
    return None if value is None else check(field, value)


def _object(field: str, value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _invalid(field, "an object")
    return value


def _list(field: str, value: object) -> list[object]:
    if not isinstance(value, list):
        raise _invalid(field, "a list")
    return value


def _objects(field: str, value: object) -> list[tuple[str, dict[str, object]]]:
    """The objects of a list, each with its own field name."""
    names = ((f"{field}[{i}]", item) for i, item in enumerate(_list(field, value)))
    return [(name, _object(name, item)) for name, item in names]


def _string(field: str, value: object) -> str:
    if not isinstance(value, str):
        raise _invalid(field, "a string")
    return value


def _name(field: str, value: object) -> str:
    if not isinstance(value, str) or not value:
        raise _invalid(field, "a non-empty string")
    return value


def _choice(field: str, value: object, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise _invalid(field, f"one of {', '.join(allowed)}")
    return value


def _sha256(field: str, value: object) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise _invalid(field, "a lower-case sha256 in hex")
    return value


def _boolean(field: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise _invalid(field, "a boolean")
    return value


def _count(field: str, value: object) -> int:
    # Not isinstance(): in Python True is an int.
    if type(value) is not int or not 0 <= value <= _MAX_COUNT:
        raise _invalid(field, "an integer from 0 to 2**63-1")
    return value


def _number(field: str, value: object) -> float:
    if type(value) in (int, float):
        try:
            number = float(value)
        except OverflowError:  # an integer too large for a float
            number = math.inf
        if math.isfinite(number):
            return number
    raise _invalid(field, "a finite number")


def _cost(field: str, value: object) -> float:
    number = _number(field, value)
    if number < 0:
        raise _invalid(field, "a number of at least 0")
    return number
