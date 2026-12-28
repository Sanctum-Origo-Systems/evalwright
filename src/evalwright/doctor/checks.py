"""The doctor's checks (FR-3): one function per check, listed in order in ``CHECKS``.

A check takes a ``DoctorContext`` and returns a ``CheckResult``. It never raises.
"""

import functools
import os
import shlex
import stat
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

from evalwright.cli.init import HOME_MODE
from evalwright.cli.text import one_line
from evalwright.config.load import Config, load, socket_path_ok
from evalwright.config.schema import ConfigError
from evalwright.core.clock import Clock
from evalwright.daemon.listener import SOCKET_MODE
from evalwright.security.keystore import KeyStore, KeyStoreError
from evalwright.security.keystore_macos import Runner
from evalwright.security.secrets import find_secrets

MIN_PYTHON = (3, 13)

_NO_CONFIG = "the config can't be loaded: fix what the config check reports, then try again"


class Status(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    SKIP = "skip"
    WARN = "warn"


@dataclass(frozen=True)
class CheckResult:
    """The result of one check."""

    name: str
    status: Status
    hint: str  # one line, empty only for a pass. Never holds a secret.


@dataclass(frozen=True)
class DoctorContext:
    """What the checks look at. All of it is injected, so a test needs no installed tool."""

    # None if the config of ``home`` doesn't load. The ``config`` check says why; the checks that
    # need a value from it fail.
    config: Config | None
    home: Path
    platform: str  # a ``sys.platform`` value
    clock: Clock
    which: Callable[[str], str | None]  # as ``shutil.which``
    run: Runner
    # None if it can't be opened: on macOS that takes the key ID, which is in the config.
    key_store: KeyStore | None
    python_version: tuple[int, int] = sys.version_info[:2]


type Check = Callable[[DoctorContext], CheckResult]
type _Outcome = tuple[Status, str]  # the status and the hint

_PASS: _Outcome = (Status.PASS, "")


def _check(func: Callable[[DoctorContext], _Outcome]) -> Check:
    """Make a check, named after ``func``, that fails if ``func`` raises."""

    @functools.wraps(func)
    def check(ctx: DoctorContext) -> CheckResult:
        try:
            status, hint = func(ctx)
        except Exception as error:
            # Only the type: the message may hold anything, even a secret.
            status = Status.FAIL
            hint = f"the check could not run ({type(error).__name__}): fix the cause and try again"
        return CheckResult(func.__name__, status, one_line(hint))

    return check


@_check
def python(ctx: DoctorContext) -> _Outcome:
    if ctx.python_version >= MIN_PYTHON:
        return _PASS
    found, needed = (".".join(map(str, version)) for version in (ctx.python_version, MIN_PYTHON))
    return Status.FAIL, f"Python {found} is too old: install evalwright with {needed} or later"


@_check
def uv(ctx: DoctorContext) -> _Outcome:
    if ctx.which("uv"):
        return _PASS
    return Status.FAIL, "uv isn't on PATH: install uv, or add its folder to PATH"


@_check
def source_tools(ctx: DoctorContext) -> _Outcome:
    missing = [tool for tool in ("git", "ssh") if not ctx.which(tool)]
    if not missing:
        return _PASS
    hint = f"not on PATH: {', '.join(missing)}: install what is missing, to read merge requests"
    # Without a config, nothing says that the tools aren't needed.
    needed = ctx.config is None or ctx.config.data["drivers"]["gitlab"]["hosts"]
    return Status.FAIL if needed else Status.WARN, hint


@_check
def home_mode(ctx: DoctorContext) -> _Outcome:
    """The home is 0700, and the socket is 0600 if there is one: no daemon may have run yet."""
    try:
        problem = _mode_problem(ctx.home, HOME_MODE)
    except FileNotFoundError:
        return Status.FAIL, f"there is no home folder {ctx.home}: run evalwright init"
    if problem:
        return Status.FAIL, problem
    if ctx.config is None:
        return Status.FAIL, f"can't tell where the socket is: {_NO_CONFIG}"
    try:
        problem = _mode_problem(ctx.config.socket_path(), SOCKET_MODE)
    except FileNotFoundError:
        return _PASS
    return (Status.FAIL, problem) if problem else _PASS


def _mode_problem(path: Path, expected: int) -> str | None:
    """What to do if the mode of ``path`` isn't ``expected``. Raises if nothing is there."""
    try:
        found = path.stat().st_mode
    except FileNotFoundError:
        raise
    except OSError as error:
        return f"can't check the mode of {path}: {error.strerror}: check the folders above it"
    mode = stat.S_IMODE(found)
    if mode == expected:
        return None
    if expected == SOCKET_MODE and not stat.S_ISSOCK(found):
        # As the daemon says it. A chmod would lock the user out of a folder, and help nothing.
        return (
            f"{path} exists and is not a socket: "
            "move it away, or set socket: in config.yaml to another path"
        )
    # Five digits: with fewer, GNU chmod keeps the setgid bit that a folder may have inherited.
    fix = f"chmod {expected:05o} {shlex.quote(str(path))}"
    return f"{path} has mode {mode:04o}, not {expected:04o}: run {fix}"


@_check
def socket_path(ctx: DoctorContext) -> _Outcome:
    if ctx.config is None:
        # The system can't look inside a home that is far too long, so its config doesn't load.
        check = socket_path_ok(ctx.home / "evalwright.sock", ctx.platform)
        if not check.ok and not os.path.exists(ctx.home):
            return Status.FAIL, check.hint
        return Status.FAIL, f"can't tell where the socket is: {_NO_CONFIG}"
    check = socket_path_ok(ctx.config.socket_path(), ctx.platform)
    return _PASS if check.ok else (Status.FAIL, check.hint)


@_check
def config(ctx: DoctorContext) -> _Outcome:
    try:
        load(ctx.home)
    except ConfigError as error:
        problem = str(error)
        if find_secrets(problem):  # it names keys and IDs, and a token may be in the place of one
            problem = "config: a key or an ID looks like a secret"
        return Status.FAIL, f"{problem}: fix config.yaml or config.local.yaml in {ctx.home}"
    return _PASS


@_check
def signing_key(ctx: DoctorContext) -> _Outcome:
    """Only asks whether there is a key: reading it would ask the user to unlock it."""
    if ctx.key_store is None:
        return Status.FAIL, f"can't look for the signing key: {_NO_CONFIG}"
    try:
        if ctx.key_store.exists():
            return _PASS
    except KeyStoreError:  # only macOS raises it here, for a keychain that gives no answer
        return Status.FAIL, "can't look in the keychain: unlock the login keychain, then try again"
    return Status.FAIL, "there is no signing key: run evalwright init to make one"


@_check
def sweep_job(ctx: DoctorContext) -> _Outcome:
    return Status.SKIP, "not checked: the daily sweep job comes with Phase 4"


CHECKS: Mapping[str, Check] = MappingProxyType(
    {
        check.__name__: check
        for check in (
            python,
            uv,
            source_tools,
            home_mode,
            socket_path,
            config,
            signing_key,
            sweep_job,
        )
    }
)
"""Every check by its name, in the order they run."""
