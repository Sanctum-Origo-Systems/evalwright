"""Error codes, the package's one exception type, and the CLI exit code for each error."""

from enum import IntEnum


class ErrorCode(IntEnum):
    """The fixed codes of SPEC.md#error-codes. 1015 is reserved for a later budget error."""

    FORBIDDEN_SCOPE = 1001
    BAD_TOKEN = 1002
    BAD_SIGNATURE = 1003
    REPLAY = 1004
    STALE_SIGNATURE = 1005
    NOT_FOUND = 1006
    INVALID_STATE = 1007
    LEASE_LOST = 1008
    LABEL_BLOCKED = 1009
    PREFLIGHT_FAILED = 1010
    TAMPERED = 1011
    SELFTEST_REQUIRED = 1012
    SCHEMA_MISMATCH = 1013
    TOO_LARGE = 1014
    TRAJECTORY_INCOMPLETE = 1016
    EVAL_REGRESSION = 1017
    EVIDENCE_MISSING = 1018
    SANDBOX_OFF = 1019


class EvalwrightError(Exception):
    """A failure with a fixed code. ``data`` may hold check and hint, never content or secrets."""

    def __init__(
        self, code: ErrorCode, message: str = "", data: dict[str, object] | None = None
    ) -> None:
        super().__init__(code, message, data)
        self.code = code
        self.message = message
        self.data = data


# SPEC.md#versions-and-the-cli: an API error the exit table doesn't list exits 1.
EXIT_CODES: dict[ErrorCode, int] = dict.fromkeys(ErrorCode, 1) | {
    ErrorCode.FORBIDDEN_SCOPE: 4,
    ErrorCode.BAD_SIGNATURE: 4,
    ErrorCode.REPLAY: 4,
    ErrorCode.STALE_SIGNATURE: 4,
    ErrorCode.NOT_FOUND: 6,
    ErrorCode.INVALID_STATE: 7,
}


def exit_code(code: ErrorCode) -> int:
    """The CLI exit code for an error."""
    return EXIT_CODES[code]
