"""Error codes and exit codes (SPEC.md#error-codes, SPEC.md#versions-and-the-cli)."""

import re
from pathlib import Path

import pytest

from evalwright.core.errors import EXIT_CODES, ErrorCode, EvalwrightError, exit_code

SPEC = Path(__file__).resolve().parents[2] / "SPEC.md"

CODES = {
    "FORBIDDEN_SCOPE": 1001,
    "BAD_TOKEN": 1002,
    "BAD_SIGNATURE": 1003,
    "REPLAY": 1004,
    "STALE_SIGNATURE": 1005,
    "NOT_FOUND": 1006,
    "INVALID_STATE": 1007,
    "LEASE_LOST": 1008,
    "LABEL_BLOCKED": 1009,
    "PREFLIGHT_FAILED": 1010,
    "TAMPERED": 1011,
    "SELFTEST_REQUIRED": 1012,
    "SCHEMA_MISMATCH": 1013,
    "TOO_LARGE": 1014,
    "TRAJECTORY_INCOMPLETE": 1016,
    "EVAL_REGRESSION": 1017,
    "EVIDENCE_MISSING": 1018,
    "SANDBOX_OFF": 1019,
}
# Every code not listed here exits 1.
SPECIAL_EXITS = {
    "FORBIDDEN_SCOPE": 4,
    "BAD_SIGNATURE": 4,
    "REPLAY": 4,
    "STALE_SIGNATURE": 4,
    "NOT_FOUND": 6,
    "INVALID_STATE": 7,
}


def _members() -> dict[str, int]:
    # __members__ includes aliases, which iterating the enum would hide.
    return {name: member.value for name, member in ErrorCode.__members__.items()}


def test_error_codes_are_the_designed_ones():
    assert len(CODES) == 18
    assert _members() == CODES


def test_error_codes_match_the_spec_table():
    rows = re.findall(r"^\| (\d{4}) \| `(\w+)` \|", SPEC.read_text(encoding="utf-8"), re.M)
    assert _members() == {name: int(number) for number, name in rows}


def test_1015_stays_reserved():
    assert 1015 not in _members().values()


@pytest.mark.parametrize("name", CODES)
def test_exit_code(name):
    assert exit_code(ErrorCode[name]) == SPECIAL_EXITS.get(name, 1)


def test_every_error_code_has_an_exit_code():
    assert set(EXIT_CODES) == set(ErrorCode)


def test_error_is_an_exception_that_holds_its_arguments():
    data = {"check": "disk", "hint": "free some space"}
    try:
        raise EvalwrightError(ErrorCode.PREFLIGHT_FAILED, "a check failed", data)
    except Exception as error:
        caught = error
    assert isinstance(caught, EvalwrightError)
    assert caught.code is ErrorCode.PREFLIGHT_FAILED
    assert caught.message == "a check failed"
    assert caught.data == data


def test_error_message_and_data_are_optional():
    error = EvalwrightError(ErrorCode.NOT_FOUND)
    assert error.code is ErrorCode.NOT_FOUND
    assert error.message == ""
    assert error.data is None
