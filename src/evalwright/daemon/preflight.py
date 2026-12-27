"""The preflight pipeline: the checks a task must pass before it gets an attempt.

``Preflight`` only runs the checks it is given. Moving the task to its next state, the audit rows,
the attempt and the lease are the scheduler's job. ``no_git_in_work`` checks what ``fetch_source``
wrote, so it goes after it.
"""

import os
from collections.abc import Callable, Sequence
from pathlib import Path

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Check, Task
from evalwright.drivers.base import SourceDriver
from evalwright.drivers.fixture import FixtureDriver
from evalwright.worker.folders import empty_work_folder

# The fixtures aren't part of the package, so they are only found in a source checkout.
DRIVERS: tuple[SourceDriver, ...] = (
    FixtureDriver(Path(__file__).resolve().parents[3] / "evals" / "fixtures"),
)
"""The source drivers. The first one that handles a task's source fetches it."""

PreflightCheck = Callable[[Task, Path], Check]
"""Takes the arguments of ``Preflight.run``; returns whether the task may go on."""

_FETCH_SOURCE = "fetch_source"  # data.check of each check below
_NO_GIT_IN_WORK = "no_git_in_work"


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


def fetch_source(task: Task, path: Path, *, drivers: Sequence[SourceDriver] = DRIVERS) -> Check:
    """Empty ``work/`` in the task folder ``path``, and fetch the task's source into it.

    If the driver's error names a check, the result has that name. A hint never holds an error's
    text, because it may name a path. A task without a source fails, as no driver handles it.
    """
    source = task.source
    driver = None
    if source is not None:
        driver = next((driver for driver in drivers if driver.handles(source)), None)
    if source is None or driver is None:
        return Check(False, _FETCH_SOURCE, "no driver handles the task's source")
    try:
        empty_work_folder(path)
    except (OSError, RecursionError):  # RecursionError: nested too deeply
        return Check(False, _FETCH_SOURCE, "the work folder can't be emptied")
    try:
        driver.fetch(source, path / "work")
    except EvalwrightError as error:
        check = (error.data or {}).get("check")
        name = check if isinstance(check, str) and check else _FETCH_SOURCE
        return Check(False, name, "the driver can't serve the task's source")
    except OSError:
        return Check(False, _FETCH_SOURCE, "the task's source can't be read or written")
    return Check(True, _FETCH_SOURCE, "")


def no_git_in_work(task: Task, path: Path) -> Check:
    """Fail if anything under ``work/`` is named ``.git``, whatever it is. Follows no symlink.

    Case is ignored, because on a case-insensitive file system ``.GIT`` is a repository too. A
    folder that can't be read fails the check, as it may hold one.
    """
    try:
        found = _holds_git(path / "work")
    except OSError:
        return Check(False, _NO_GIT_IN_WORK, "the work folder can't be read")
    return Check(not found, _NO_GIT_IN_WORK, "the source holds a .git entry" if found else "")


def _holds_git(folder: Path) -> bool:
    def refuse(error: OSError) -> None:
        raise error  # by default, os.walk skips what it can't read

    if folder.is_symlink():  # os.walk would follow this one
        raise NotADirectoryError
    return any(
        name.casefold() == ".git"
        for _, folders, files in os.walk(folder, onerror=refuse)
        for name in (*folders, *files)  # a symlink to a folder is in folders, but isn't walked
    )
