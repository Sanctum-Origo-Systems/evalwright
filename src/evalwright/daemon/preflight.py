"""The preflight pipeline: the checks a task must pass before it gets an attempt.

``Preflight`` only runs the checks it is given. Moving the task to its next state, the audit rows,
the attempt and the lease are the scheduler's job. ``selftest_present`` goes before
``fetch_source``, so that nothing is fetched for a task that can't run. ``no_git_in_work`` checks
what ``fetch_source`` wrote, so it goes after it.
"""

import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from evalwright.adapters.base import Harness
from evalwright.adapters.claude_settings import needs_sandbox
from evalwright.classes.loader import class_spec
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Check, Task
from evalwright.daemon.selftests import SelfTestKey, endpoint_sha256, latest_passed
from evalwright.drivers.base import SourceDriver
from evalwright.drivers.registry import DRIVERS, find
from evalwright.drivers.snapshot import GIT_FOLDER_HINT, find_repository, fold_name
from evalwright.store.repo import SqliteStore
from evalwright.worker.folders import empty_work_folder

PreflightCheck = Callable[[Task, Path], Check]
"""Takes the arguments of ``Preflight.run``; returns whether the task may go on."""

_SELFTEST_PRESENT = "selftest_present"  # data.check of each check below
_FETCH_SOURCE = "fetch_source"
_NO_GIT_IN_WORK = "no_git_in_work"

_CHECK_NAME = re.compile(r"[a-z0-9_]{1,64}")  # what a driver may name its check


@dataclass(frozen=True)
class SelfTestCheck(Check):
    """A passed ``selftest_present``, with the harness version whose self-test it looked up."""

    harness_version: str


class Preflight:
    """Runs ``checks`` in the order given."""

    def __init__(self, checks: Sequence[PreflightCheck]) -> None:
        self._checks = tuple(checks)

    def run(self, task: Task, path: Path) -> SelfTestCheck | None:
        """Call each check once, stopping at the first that fails.

        Raises ``PREFLIGHT_FAILED`` for that check, whose name is in ``data.check``. An exception
        from a check itself is not caught, so a check that can't run never counts as a pass.
        Returns the result of the self-test check, or None if there is no such check.
        """
        self_test = None
        for check in self._checks:
            result = check(task, path)
            if not result.ok:
                raise EvalwrightError(
                    ErrorCode.PREFLIGHT_FAILED,
                    "a preflight check failed",
                    {"check": result.name, "hint": result.hint},
                )
            if isinstance(result, SelfTestCheck):
                self_test = result
        return self_test


def selftest_present(
    task: Task,
    path: Path,
    *,
    store: SqliteStore,
    endpoint: Mapping[str, object],
    harness: Harness,
) -> SelfTestCheck:
    """Check that the newest self-test passed for what the task would run with.

    ``endpoint`` is the config's entry of the endpoint that the task would use. Raises
    ``SELFTEST_REQUIRED``, and not the ``PREFLIGHT_FAILED`` of a failed check, if that self-test
    didn't pass or if there is none.
    """
    tools = class_spec(task.class_).allowed_tools
    policy_hash = harness.policy_hash(tools, needs_sandbox(tools))
    version = harness.version()
    settings = endpoint_sha256(endpoint["harness"], endpoint.get("env", {}))
    key = SelfTestKey(endpoint["id"], version, policy_hash, endpoint["auth"], settings)
    if not latest_passed(store, key):
        raise EvalwrightError(
            ErrorCode.SELFTEST_REQUIRED,
            "no passing self-test for this endpoint, its settings, harness version and policy",
            {"check": _SELFTEST_PRESENT, "hint": "run evalwright doctor --live"},
        )
    return SelfTestCheck(True, _SELFTEST_PRESENT, "", version)


def fetch_source(task: Task, path: Path, *, drivers: Sequence[SourceDriver] = DRIVERS) -> Check:
    """Empty ``work/`` in the task folder ``path``, and fetch the task's source into it.

    If the driver's error names a check, the result has that name. The name is stored, so any
    other text there is not used. A hint never holds an error's text, because it may name a path.
    A task without a source fails, as no driver handles it.
    """
    source = task.source
    driver = None if source is None else find(drivers, source)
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
        named = isinstance(check, str) and _CHECK_NAME.fullmatch(check)
        name = check if named else _FETCH_SOURCE
        return Check(False, name, "the driver can't serve the task's source")
    except OSError:
        return Check(False, _FETCH_SOURCE, "the task's source can't be read or written")
    return Check(True, _FETCH_SOURCE, "")


def no_git_in_work(task: Task, path: Path) -> Check:
    """Fail if git could take ``work/``, or anything under it, for a repository.

    ``find_repository`` has the rule. Follows no symlink. A folder that can't be read fails the
    check, as it may hold one.
    """
    try:
        hint = _git_hint(path / "work")
    except OSError:
        return Check(False, _NO_GIT_IN_WORK, "the work folder can't be read")
    return Check(not hint, _NO_GIT_IN_WORK, hint)


def _git_hint(folder: Path) -> str:
    """The hint for the first repository found in ``folder``, or an empty one without any."""
    if folder.is_symlink():  # os.scandir would follow this one
        raise NotADirectoryError
    unread = [os.fspath(folder)]  # not a recursive function: a tree may be nested deeply
    while unread:
        names: set[str] = set()
        with os.scandir(unread.pop()) as entries:
            for entry in entries:
                names.add(fold_name(entry.name))
                found = find_repository(names)
                if found is not None:
                    return "the source holds a .git entry" if found == "entry" else GIT_FOLDER_HINT
                # This may raise. os.walk would take the entry for a file then.
                if entry.is_dir(follow_symlinks=False):
                    unread.append(entry.path)
    return ""
