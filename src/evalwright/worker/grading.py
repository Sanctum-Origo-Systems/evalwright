"""Grades an attempt from its staged evidence (SPEC.md#graders).

A check that can't run is a failure, never a pass. That holds for a grader that raises, for one
whose result the daemon would refuse, and for a process rule whose count is unknown. None of them
stops the attempt's other grades or its ``worker.finish``.
"""

import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Protocol

from evalwright.worker.stopped import Stopped

_MODULE = "evalwright_graders"
_FIELDS = ("name", "version", "passed", "value", "detail")
_PROCESS_RULE_VERSION = 1


class GradeResult(Protocol):
    """What a grader returns. The class itself is in the graders module, which isn't imported."""

    @property
    def name(self) -> str: ...
    @property
    def version(self) -> int: ...
    @property
    def passed(self) -> bool: ...
    @property
    def value(self) -> float: ...
    @property
    def detail(self) -> str: ...


Grader = Callable[[Path, dict, Path], GradeResult]
"""``grade(evidence_dir, trajectory, fixture)`` of SPEC.md#graders."""


def load_graders(path: Path) -> dict[str, Grader]:
    """Import a graders module by its file path and return its ``GRADERS``.

    Raises ``ValueError`` with the path if the file is missing, can't be imported or has no
    ``GRADERS`` dict.
    """
    module = ModuleType(_MODULE)
    module.__file__ = str(path)
    # Not by importlib, which could run an outdated .pyc and would write one beside the file.
    sys.modules[_MODULE] = module  # dataclasses look the module up while it runs
    try:
        exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    except Stopped:
        raise
    except (Exception, SystemExit) as error:
        raise ValueError(f"{path} can't be imported: {type(error).__name__}: {error}") from error
    finally:
        sys.modules.pop(_MODULE, None)
    graders = getattr(module, "GRADERS", None)
    if not isinstance(graders, dict):
        raise ValueError(f"{path} has no GRADERS dict")
    return graders


def grade_attempt(
    evidence_dir: Path, trajectory: dict, fixture: Path, graders: Mapping[str, Grader]
) -> list[dict]:
    """Run each grader in name order, then the process rules, and return the attempt's ``grades``.

    ``trajectory`` is the summary sent in ``worker.finish``, and ``fixture`` the folder with the
    answer key. This writes no file: the runner writes ``grades.json`` from what it returns.
    """
    grades = [
        # Each gets its own copy of the summary: the runner still has to send it.
        _grade(name, graders[name], evidence_dir, dict(trajectory), fixture)
        for name in sorted(graders)
    ]
    return grades + _process_rules(trajectory)


def _grade(name: str, grader: Grader, evidence_dir: Path, trajectory: dict, fixture: Path) -> dict:
    try:
        result = grader(evidence_dir, trajectory, fixture)
    except Stopped:  # a stopped worker sends no finish, so the attempt is retried
        raise
    except (Exception, SystemExit) as error:  # without its text, which may quote the evidence
        return _failed(name, grader, f"the grader raised {type(error).__name__}")
    fields = {field: getattr(result, field, None) for field in _FIELDS}
    wrong = _wrong_fields(name, fields)
    if wrong:
        return _failed(name, grader, f"the grader's result has an invalid {', '.join(wrong)}")
    # The detail may name a file of the harness. A name that isn't UTF-8 has lone surrogates, and
    # the daemon refuses a finish with one.
    detail = fields["detail"].encode("utf-8", "backslashreplace").decode("utf-8")
    return _entry(name, fields["version"], fields["passed"], float(fields["value"]), detail)


def _wrong_fields(name: str, fields: Mapping[str, object]) -> list[str]:
    """The fields that would make the daemon refuse the whole finish, or that aren't the grader's.

    Another name than the one in ``GRADERS`` could be sent twice, which the daemon refuses too.
    """
    value = fields["value"]
    valid = {
        "name": fields["name"] == name,
        "version": _is_count(fields["version"]),
        "passed": type(fields["passed"]) is bool,
        # False for NaN, infinity and an integer too large for a float.
        "value": type(value) in (int, float) and abs(value) <= sys.float_info.max,
        "detail": isinstance(fields["detail"], str),
    }
    return [field for field in _FIELDS if not valid[field]]


def _failed(name: str, grader: Grader, detail: str) -> dict:
    """The grade of a grader without a valid result. Version 0 means that it names none."""
    version = getattr(grader, "version", None)
    return _entry(name, version if _is_count(version) else 0, False, 0.0, detail)


def _process_rules(trajectory: Mapping[str, object]) -> list[dict]:
    complete = trajectory.get("complete")
    if type(complete) is not int or complete != 1:  # as the daemon reads it: True isn't 1
        unknown = (False, "the trajectory is incomplete")
        results = {"no_refusals": unknown, "no_caps_hit": unknown, "no_loops": unknown}
    else:
        results = {
            "no_refusals": _none_counted(trajectory, "refusals"),
            "no_caps_hit": _no_cap(trajectory),
            "no_loops": _none_counted(trajectory, "loops"),
        }
    return [
        _entry(name, _PROCESS_RULE_VERSION, passed, 1.0 if passed else 0.0, detail)
        for name, (passed, detail) in results.items()
    ]


def _none_counted(trajectory: Mapping[str, object], counter: str) -> tuple[bool, str]:
    count = trajectory.get(counter)
    if not _is_count(count):  # null is a count that the harness doesn't expose, not zero
        return False, f"the trajectory has no count of {counter}"
    return count == 0, f"{counter}: {count}"


def _no_cap(trajectory: Mapping[str, object]) -> tuple[bool, str]:
    if "caps_hit" not in trajectory:
        return False, "the trajectory doesn't say whether a cap was hit"
    cap = trajectory["caps_hit"]
    return cap is None, "no cap was hit" if cap is None else f"cap hit: {cap}"


def _entry(name: str, version: int, passed: bool, value: float, detail: str) -> dict:
    """An item of ``grades`` in SPEC.md#workerfinish."""
    return {
        "grader": name,
        "version": version,
        "passed": passed,
        "value": value,
        "detail": detail,
    }


def _is_count(value: object) -> bool:
    return type(value) is int and value >= 0
