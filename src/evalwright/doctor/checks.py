"""The doctor's checks (FR-3): one function per check, listed in order in ``CHECKS``.

A check takes a ``DoctorContext`` and returns a ``CheckResult``. It never raises.

The daemon runs ``db_schema``, ``no_inet_listener`` and ``lease_stuck`` itself, in
``daemon/doctor.py``. The functions here only ask it for the results, so they never open the
database.
"""

import functools
import os
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

from evalwright.adapters.claude_settings import needs_sandbox
from evalwright.adapters.claude_stream import version_in
from evalwright.classes.loader import class_names, class_spec
from evalwright.cli import client
from evalwright.cli.init import HOME_MODE
from evalwright.cli.text import one_line
from evalwright.config.load import Config, load, socket_path_ok
from evalwright.config.schema import ConfigError
from evalwright.core.clock import Clock
from evalwright.core.errors import EvalwrightError
from evalwright.daemon.listener import SOCKET_MODE
from evalwright.security.keystore import KeyStore, KeyStoreError
from evalwright.security.keystore_macos import Runner
from evalwright.security.secrets import find_secrets

MIN_PYTHON = (3, 13)

_NO_CONFIG = "the config can't be loaded: fix what the config check reports, then try again"
_START = "start it with evalwright daemon --foreground and the same --home"
_NO_CLAUDE = "claude isn't on PATH: install Claude Code, or add its folder to PATH"
_LAUNCHER = 'claude is a launcher or another build, see "Launchers" in SECURITY.md'

# What Claude Code's sandbox needs on Linux, and how a hint names it.
_SANDBOX_TOOLS = {"bwrap": "bwrap (package bubblewrap)", "socat": "socat"}

_PING_SECONDS = 10.0
_DAEMON_CHECKS_SECONDS = 60.0  # they may wait for a locked database, and lsof for host names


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


def as_check[C](func: Callable[[C], _Outcome]) -> Callable[[C], CheckResult]:
    """Make a check, named after ``func``, that fails if ``func`` raises."""

    @functools.wraps(func)
    def check(ctx: C) -> CheckResult:
        try:
            status, hint = func(ctx)
        except Exception as error:
            # Only the type: the message may hold anything, even a secret.
            status = Status.FAIL
            hint = f"the check could not run ({type(error).__name__}): fix the cause and try again"
        return CheckResult(func.__name__, status, one_line(hint))

    return check


@as_check
def python(ctx: DoctorContext) -> _Outcome:
    if ctx.python_version >= MIN_PYTHON:
        return _PASS
    found, needed = (".".join(map(str, version)) for version in (ctx.python_version, MIN_PYTHON))
    return Status.FAIL, f"Python {found} is too old: install evalwright with {needed} or later"


@as_check
def uv(ctx: DoctorContext) -> _Outcome:
    if ctx.which("uv"):
        return _PASS
    return Status.FAIL, "uv isn't on PATH: install uv, or add its folder to PATH"


@as_check
def source_tools(ctx: DoctorContext) -> _Outcome:
    missing = [tool for tool in ("git", "ssh") if not ctx.which(tool)]
    if not missing:
        return _PASS
    hint = f"not on PATH: {', '.join(missing)}: install what is missing, to read merge requests"
    # Without a config, nothing says that the tools aren't needed.
    needed = ctx.config is None or ctx.config.data["drivers"]["gitlab"]["hosts"]
    return Status.FAIL if needed else Status.WARN, hint


@as_check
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
    """What to do if the mode of ``path`` isn't ``expected``. Raises if nothing is there.

    With ``SOCKET_MODE``, it must be a socket too.
    """
    is_socket_path = expected == SOCKET_MODE
    try:
        # The home may be a link. At the socket path, the daemon refuses one.
        found = (path.lstat() if is_socket_path else path.stat()).st_mode
    except FileNotFoundError:
        raise
    except OSError as error:
        return f"can't check the mode of {path}: {error.strerror}: check the folders above it"
    if is_socket_path and not stat.S_ISSOCK(found):
        # As the daemon says it. A chmod would lock the user out of a folder, and help nothing.
        return (
            f"{path} exists and is not a socket: "
            "move it away, or set socket: in config.yaml to another path"
        )
    mode = stat.S_IMODE(found)
    if mode == expected:
        return None
    # Five digits: with fewer, GNU chmod keeps the setgid bit that a folder may have inherited.
    fix = f"chmod {expected:05o} {shlex.quote(str(path))}"
    return f"{path} has mode {mode:04o}, not {expected:04o}: run {fix}"


@as_check
def socket_path(ctx: DoctorContext) -> _Outcome:
    if ctx.config is None:
        # The system can't look inside a home that is far too long, so its config doesn't load.
        check = socket_path_ok(ctx.home / "evalwright.sock", ctx.platform)
        if not check.ok and not os.path.exists(ctx.home):
            return Status.FAIL, check.hint
        return Status.FAIL, f"can't tell where the socket is: {_NO_CONFIG}"
    check = socket_path_ok(ctx.config.socket_path(), ctx.platform)
    return _PASS if check.ok else (Status.FAIL, check.hint)


@as_check
def config(ctx: DoctorContext) -> _Outcome:
    try:
        load(ctx.home)
    except ConfigError as error:
        problem = str(error)
        if find_secrets(problem):  # it names keys and IDs, and a token may be in the place of one
            problem = "config: a key or an ID looks like a secret"
        return Status.FAIL, f"{problem}: fix config.yaml or config.local.yaml in {ctx.home}"
    return _PASS


@as_check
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


@as_check
def daemon(ctx: DoctorContext) -> _Outcome:
    if ctx.config is None:
        return Status.FAIL, f"can't look for the daemon: {_NO_CONFIG}"
    try:
        client.call("daemon.ping", {}, config=ctx.config, timeout=_PING_SECONDS)
    except client.DaemonNotRunningError:
        return Status.FAIL, f"the daemon is not running: {_START}"
    except ConfigError:
        return Status.FAIL, f"the daemon can't run: fix what socket_path reports, then {_START}"
    except (client.ClientError, EvalwrightError):  # the message may be any text from the socket
        return Status.FAIL, (
            "the daemon gives no usable answer: check its output and the permissions of its "
            f"socket, stop it if it still runs, then {_START}"
        )
    return _PASS


@as_check
def db_schema(ctx: DoctorContext) -> _Outcome:
    return _ask_daemon(ctx, "db_schema")


@as_check
def no_inet_listener(ctx: DoctorContext) -> _Outcome:
    return _ask_daemon(ctx, "no_inet_listener")


@as_check
def lease_stuck(ctx: DoctorContext) -> _Outcome:
    return _ask_daemon(ctx, "lease_stuck")


def _ask_daemon(ctx: DoctorContext, name: str) -> _Outcome:
    """The daemon's own result for the check ``name``.

    It is a skip only if no daemon is running. With any other reason for no result, it's a fail.
    """
    if ctx.config is None:
        return Status.FAIL, f"can't ask the daemon: {_NO_CONFIG}"
    try:
        answer = client.call("doctor.daemon", {}, config=ctx.config, timeout=_DAEMON_CHECKS_SECONDS)
    except client.DaemonNotRunningError:
        return Status.SKIP, f"not checked, the daemon is not running: {_START}"
    except (client.ClientError, ConfigError, EvalwrightError) as error:
        # Only the type: the message may be any text from the socket.
        return Status.FAIL, (
            f"the daemon could not be asked ({type(error).__name__}): "
            f"check its output, stop it if it still runs, then {_START}"
        )
    for result in answer["results"]:
        match result:
            case {"name": str(found), "status": Status.PASS} if found == name:
                return _PASS
            case {"name": str(found), "status": Status.FAIL, "hint": str(hint)} if found == name:
                return Status.FAIL, hint or "the daemon gave no reason: check its output"
    return Status.FAIL, f"the daemon gave no result for this: stop it, then {_START}"


@as_check
def sweep_job(ctx: DoctorContext) -> _Outcome:
    return Status.SKIP, (
        "not checked: the daemon runs the daily sweep, and logs/daemon.log says if it failed"
    )


@as_check
def harness_installed(ctx: DoctorContext) -> _Outcome:
    """``claude`` is on PATH. A script is only a warning: it may add settings of its own."""
    claude = ctx.which("claude")
    if not claude:
        return Status.FAIL, _NO_CLAUDE
    try:
        with open(claude, "rb") as file:  # follows links: the usual install is one
            is_script = file.read(2) == b"#!"
    except OSError:  # a program can run without being readable
        is_script = False
    return (Status.WARN, _LAUNCHER) if is_script else _PASS


@as_check
def harness_version(ctx: DoctorContext) -> _Outcome:
    """The installed version is the tested one, printed as Claude Code prints it.

    Another version, or another form of the output, is only a warning.
    """
    claude = ctx.which("claude")
    if not claude:
        return Status.FAIL, _NO_CLAUDE
    if ctx.config is None:
        return Status.FAIL, f"can't tell which version was tested: {_NO_CONFIG}"
    fix = "run it yourself to see why, and if need be install Claude Code again"
    try:
        done = ctx.run([claude, "--version"], b"")
    except (OSError, subprocess.SubprocessError) as error:  # a timeout is one of the latter
        # Only the type: the message may hold what the program printed.
        return Status.FAIL, f"claude --version could not run ({type(error).__name__}): {fix}"
    if done.returncode != 0:
        return Status.FAIL, f"claude --version ended with {done.returncode}: {fix}"
    try:
        printed = done.stdout.decode("utf-8")
    except UnicodeDecodeError:
        printed = ""
    installed = version_in(printed)
    if installed is None:
        return Status.FAIL, f"claude --version printed no version: {fix}"
    tested = ctx.config.data["harness"]["claude_code"]["tested_version"]
    if installed == tested:
        usual = printed.strip() in (installed, f"{installed} (Claude Code)")
        return _PASS if usual else (Status.WARN, _LAUNCHER)
    return Status.WARN, (
        f"claude is {installed}, but the tested version is {tested}: run evalwright doctor --live, "
        "and if it passes, set harness.claude_code.tested_version to the installed version"
    )


@as_check
def sandbox_prereqs(ctx: DoctorContext) -> _Outcome:
    if ctx.platform == "darwin":
        return Status.SKIP, "not needed: on macOS, Claude Code's sandbox needs no other program"
    missing = [label for tool, label in _SANDBOX_TOOLS.items() if not ctx.which(tool)]
    if not missing:
        return _PASS
    hint = f"not on PATH: {', '.join(missing)}: install what is missing, for Claude Code's sandbox"
    if any(needs_sandbox(class_spec(name).allowed_tools) for name in _enabled_classes(ctx)):
        return Status.FAIL, f"{hint}, which an enabled class needs"
    return Status.WARN, f"{hint}, which no enabled class needs yet"


def _enabled_classes(ctx: DoctorContext) -> set[str]:
    """The classes that some endpoint of the config may run. Without a config, every class."""
    if ctx.config is None:
        return set(class_names())
    endpoints = ctx.config.data["endpoints"]
    return {name for entry in endpoints for name in entry.get("classes", class_names())}


@as_check
def selftest(ctx: DoctorContext) -> _Outcome:
    # The results are in the daemon's database, which the doctor never opens itself.
    return Status.SKIP, "not checked here: run evalwright doctor --live to test the confinement"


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
            db_schema,
            daemon,
            no_inet_listener,
            signing_key,
            sweep_job,
            # The harness group.
            harness_installed,
            harness_version,
            sandbox_prereqs,
            selftest,
            lease_stuck,
        )
    }
)
"""Every check by its name, in the order they run: the base group, then the harness group."""
