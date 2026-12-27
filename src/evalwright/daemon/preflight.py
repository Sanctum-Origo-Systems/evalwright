"""The preflight pipeline: the checks a task must pass before it gets an attempt.

It only runs the checks it is given. Moving the task to its next state, the audit rows, the
attempt and the lease are the scheduler's job.
"""

from collections.abc import Callable, Sequence
from pathlib import Path

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Check, Task

PreflightCheck = Callable[[Task, Path], Check]
"""Takes the arguments of ``Preflight.run``; returns whether the task may go on."""


class Preflight:
    """Runs ``checks`` in the order given."""

    def __init__(self, checks: Sequence[PreflightCheck]) -> None:
        self._checks = tuple(checks)

    def run(self, task: Task, path: Path) -> None:
        """Call each check once, stopping at the first that fails.

        Raises ``PREFLIGHT_FAILED`` for that check, whose name is in ``data.check``. An exception
        from a check itself is not caught, so a check that can't run never counts as a pass.
        """
        for check in self._checks:
            result = check(task, path)
            if not result.ok:
                raise EvalwrightError(
                    ErrorCode.PREFLIGHT_FAILED,
                    "a preflight check failed",
                    {"check": result.name, "hint": result.hint},
                )
