"""``evalwright`` entry point: argument parsing and dispatch to one function per command."""

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from functools import partial
from pathlib import Path
from types import FrameType
from typing import NoReturn, TextIO

from evalwright import API_VERSION, SCHEMA_VERSION, __version__
from evalwright.adapters.base import Harness, SelfTestReport
from evalwright.adapters.claude_code import ClaudeCode, signed_in
from evalwright.adapters.claude_settings import needs_sandbox
from evalwright.adapters.redact import redact
from evalwright.adapters.selftest import (
    EndedReport,
    NoAnswerReport,
    SelfTestError,
    config_folder,
    harness_runs,
    plan,
)
from evalwright.classes.loader import class_names, class_spec
from evalwright.cli import clean, doctor, evals, gates, tasks
from evalwright.cli.client import (
    DEFAULT_HOME,
    HOME_VARIABLE,
    ClientError,
    DaemonNotRunningError,
    call,
    load_config,
)
from evalwright.cli.hook import EVENTS, hook
from evalwright.cli.init import InitError, init_home
from evalwright.cli.launch import launch
from evalwright.cli.text import one_line as _one_line
from evalwright.config.load import Config
from evalwright.config.schema import ConfigError
from evalwright.core.clock import Clock, SystemClock
from evalwright.core.errors import EvalwrightError, exit_code
from evalwright.daemon import selftests
from evalwright.daemon.context import build_context
from evalwright.daemon.finalize_guards import revoke_finished_attempts
from evalwright.daemon.installation import InstallationWatch
from evalwright.daemon.listener import DaemonStartError
from evalwright.daemon.log import close_log, flush, log, open_log, print_line
from evalwright.daemon.loop import SchedulerLoop, open_scheduler
from evalwright.daemon.server import STOP_SIGNALS, Daemon
from evalwright.daemon.spawner import ProcessSpawner
from evalwright.drivers import registry
from evalwright.drivers.commands import Commands
from evalwright.mcp.worker_server import BridgeError, server_from_env
from evalwright.retention.schedule import SweepSchedule
from evalwright.retention.sweep import Sweep
from evalwright.security.keystore import KeyStoreError
from evalwright.security.keystore_macos import Runner
from evalwright.security.tty import NoTerminalError, RealTty, Tty
from evalwright.store import db
from evalwright.store.repo import SqliteStore
from evalwright.worker.env import build_env

# The calls after which a task may be ready to start: a new one, or one that waited for a slot.
_WAKING_METHODS = frozenset({"eval.run", "task.add", "worker.finish"})

# What follows the :// of a URL in a usage error. The URL ends at a space, or at the quote that
# argparse puts around it. A quote with more behind it is still part of the URL.
_AFTER_SCHEME = re.compile(r"://.*?(?=['\"]?(?: |$))")

_PING_WAIT_S = 5  # for the daemon to answer doctor


class _UsageError(Exception):
    """The arguments don't fit each other or the config. The message is one line."""


class _StoppedError(Exception):
    """SIGTERM or SIGHUP ended the command, after its clean-up."""

    def __init__(self, signum: signal.Signals) -> None:
        super().__init__(f"stopped by {signum.name}: run the command again to start over")
        self.exit_code = 128 + signum


def _versions() -> dict[str, object]:
    return {"version": __version__, "api": API_VERSION, "schema_version": SCHEMA_VERSION}


def _cmd_version(args: argparse.Namespace) -> int:
    versions = _versions()
    if args.json:
        print(json.dumps(versions, sort_keys=True))
    else:
        print(
            f"evalwright {versions['version']} "
            f"(api {versions['api']}, schema {versions['schema_version']})"
        )
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    harness = args.harness or ClaudeCode(args.home, os.environ, SystemClock())
    for line in init_home(args.home, args.platform, args.tty, harness.version):
        print(_one_line(line))
    return 0


def _cmd_daemon(args: argparse.Namespace) -> int:
    """Serve the API and run the scheduler until SIGINT, SIGTERM or SIGHUP."""
    installation = InstallationWatch()  # first: an update from here on is noticed
    config = load_config(args.home)
    endpoint = _endpoint_for_tasks(config)
    harness = args.harness or _harness(args.home, endpoint, "endpoints[0]")
    _check_command_on_path()
    with closing(_open_database(config.db_path())) as conn:
        clock = SystemClock()

        def after_call(method: str) -> None:
            if method in _WAKING_METHODS:
                loop.wake()

        def after_tick() -> None:
            daemon.drop_ended_statuses()
            sweep_if_due()

        # Made after the check of PATH, which also makes its entries absolute.
        commands = Commands(os.environ)
        https = Commands(os.environ, transport="https")
        drivers = registry.drivers(config, commands, https)
        store = SqliteStore(conn, clock)
        # One for both, so that the daily sweep and an ``evalwright clean`` wait for each other.
        sweep = Sweep(config, clock, stopping=lambda: loop.stopping())
        sweep_if_due = SweepSchedule(
            sweep,
            partial(db.connect, config.db_path()),
            clock,
            config.data["retention"]["sweep_time"],
        )
        daemon = Daemon(
            config,
            store,
            clock,
            drivers=drivers,
            after_call=after_call,
            harness=harness,
            sweep=sweep,
        )
        spawner = ProcessSpawner(
            partial(build_context, config=config, harness=harness),
            config.socket_path(),
            debug=args.debug,
        )
        loop = SchedulerLoop(
            partial(
                open_scheduler,
                config,
                clock,
                harness,
                spawner,
                drivers=drivers,
                installation_changed=installation.changed,
            ),
            config.data["scheduler"]["tick_seconds"],
            db_path=config.db_path(),
            after_tick=after_tick,
        )
        # A daemon thread, so that a check in progress can't keep the process alive.
        thread = threading.Thread(target=loop.run, name="evalwright-scheduler", daemon=True)

        def on_ready() -> None:
            # No request is answered until this returns, and no other daemon has this home.
            open_log(config.home, clock)
            at_stop.callback(close_log, "daemon stopped")
            log(f"daemon started: version {__version__}")
            revoke_finished_attempts(conn, clock)
            thread.start()
            print_line("evalwright daemon ready", sys.stdout)

        with _on_stop_signals(daemon.shutdown) as signals, ExitStack() as at_stop:
            try:
                daemon.serve_forever(on_ready=on_ready, signals=signals)
            finally:
                # The loop first: a fetch that ends because the daemon stops must not fail its
                # task. All under the handlers: a second signal can't end the process in between.
                loop.stop()
                commands.close()
                https.close()
    return 0


def _endpoint_for_tasks(config: Config) -> Mapping[str, object]:
    """The config's first endpoint, checked before the daemon starts.

    A task may also run on a later one, which needs no check here: ``doctor`` checks it before its
    self-test, and without a passing self-test no task runs on it.

    Raises ``DaemonStartError`` or ``ConfigError`` for what would make every attempt fail: a
    built-in class that doesn't load, no endpoint, or an endpoint ``env`` that a run refuses.
    """
    for name in class_names():
        try:
            class_spec(name)
        except EvalwrightError as error:
            raise DaemonStartError(
                f"cannot load the class {name}: {error.message}: install evalwright again"
            ) from error
    endpoints = config.data["endpoints"]
    if not endpoints:
        raise ConfigError("config: endpoints is empty: add the endpoint to run tasks on")
    endpoint = endpoints[0]
    _check_env(endpoint, "endpoints[0]")
    return endpoint


def _check_env(endpoint: Mapping[str, object], path: str) -> None:
    """Raise ``ConfigError`` if a run refuses the ``env`` of the endpoint at ``path``."""
    try:
        build_env({}, Path(), Path(), endpoint.get("env", {}))  # only to have the names checked
    except ValueError as error:
        raise ConfigError(f"config: {path}.env: {error}: remove it") from error


def _check_command_on_path() -> None:
    """Raise ``DaemonStartError`` unless ``evalwright`` on PATH is a command of this installation.

    A run finds its launcher, its hooks and its MCP bridge through PATH, from another current
    folder. So the entries of PATH are made absolute first.
    """
    hint = "add the folder of the evalwright command to PATH, then start again"
    if path := os.environ.get("PATH"):
        # Joined, not normalized: after a link, ".." isn't the folder that the text says.
        entries = [
            entry if os.path.isabs(entry) else os.path.join(os.getcwd(), entry)
            for entry in path.split(os.pathsep)
        ]
        os.environ["PATH"] = os.pathsep.join(entries)
    found = shutil.which("evalwright")
    if found is None:
        raise DaemonStartError(f"evalwright isn't on PATH: {hint}")
    # The interpreter itself isn't resolved: in a venv, it's a link that leads out of it. The
    # folders are compared, not their names: a bind mount, say, gives one folder two names.
    if not os.path.samefile(Path(found).resolve().parent, Path(sys.executable).parent):
        raise DaemonStartError(
            f"evalwright on PATH is {found}, which isn't this installation: {hint}"
        )


def _cmd_doctor(args: argparse.Namespace) -> int:
    if args.live:
        if args.only is not None:
            raise _UsageError("--only does not work with --live: leave one of them out")
        with _stop_signals_interrupt():
            return _self_test(args)
    if args.endpoint is not None:
        raise _UsageError("--endpoint only works with --live: add --live, or leave it out")
    if args.only is not None and args.only not in doctor.CHECKS:
        raise _UsageError(f"no check is named {redact(args.only)}: evalwright doctor lists them")
    return doctor.run_checks(args)


def _self_test(args: argparse.Namespace) -> int:
    """Self-test one endpoint, once for each tool list that its classes have.

    If the model gives no answer, that ends it: the next tool list would get none either.
    """
    config = load_config(args.home)
    endpoint, path = _endpoint_to_test(config, args.endpoint)
    # Classes with the same tools have the same policy, so one self-test counts for all of them.
    classes: dict[tuple[str, ...], list[str]] = {}
    for name in dict.fromkeys(endpoint.get("classes", class_names())):
        classes.setdefault(class_spec(name).allowed_tools, []).append(name)
    if not classes:
        raise ConfigError(f"config: {path}.classes is empty: name a class to test")
    harness = args.harness or _harness(args.home, endpoint, path)
    _check_env(endpoint, path)
    settings = selftests.endpoint_sha256(endpoint["harness"], endpoint.get("env", {}))
    _check_command_on_path()
    hashes = selftests.policy_hashes(harness, endpoint.get("classes", class_names()))
    _check_daemon(config, endpoint, settings, hashes)
    if endpoint["auth"] == "subscription_login":  # else the provider's own credentials decide
        _check_login(args.home, endpoint)
    runs = sum(harness_runs(plan(tools, needs_sandbox(tools))) for tools in classes)

    all_passed = True
    # Opened first: a self-test costs money, so there must be a place for its result.
    with closing(_open_database(config.db_path())) as conn, _json_document(args.json) as document:
        store = SqliteStore(conn, args.clock)
        for number, (tools, names) in enumerate(classes.items()):
            sandbox = needs_sandbox(tools)
            version = _version(harness)  # before: the harness may update itself during the test
            policy_hash = hashes[names[0]]
            if number == 0:
                # A stdout that is broken doesn't stop the results from being stored.
                with suppress(Exception):
                    _print_cost(endpoint["id"], runs, sys.stderr if args.json else sys.stdout)
            report = harness.self_test(args.home, tools, sandbox)
            # Before anything is printed: that may block, and a failure may be stored meanwhile.
            after = _newest_id(store) if report.passed else None  # a failure is always stored
            if isinstance(report, EndedReport):
                # Before the row: what ended the self-test, a full disk say, may stop that too.
                # Whatever is wrong with stderr must not stop the row either.
                with suppress(Exception):
                    _print_cause(report, debug=args.debug)
            elif isinstance(report, NoAnswerReport):
                with suppress(Exception):  # as above
                    _print_no_answer(report, debug=args.debug)
            key = selftests.SelfTestKey(
                endpoint["id"], version, policy_hash, endpoint["auth"], settings
            )
            try:
                # Before the row too: the runs are paid, so their result must be seen.
                if args.json:
                    document.append(_as_json(names, report))
                else:
                    _print_probes(", ".join(names), report)
            finally:
                _store_result(store, key, report, after=after, home=args.home, wait=args.wait)
            all_passed = all_passed and report.passed
            if isinstance(report, NoAnswerReport):
                break
    return 0 if all_passed else 1


def _endpoint_to_test(config: Config, endpoint_id: str | None) -> tuple[Mapping[str, object], str]:
    """The config's entry of the endpoint, by default the first, and its path in the config."""
    endpoints = config.data["endpoints"]
    if endpoint_id is None and not endpoints:
        raise ConfigError("config: endpoints is empty: add the endpoint to test")
    for index, endpoint in enumerate(endpoints):
        if endpoint_id in (None, endpoint["id"]):
            return endpoint, f"endpoints[{index}]"
    raise _UsageError(f"the config has no endpoint {endpoint_id}: use an id from its endpoints")


def _check_daemon(
    config: Config, endpoint: Mapping[str, object], settings: str, hashes: Mapping[str, str]
) -> None:
    """Check that a daemon answers, which some probes need, and that the result counts for it.

    ``settings`` is the endpoint's ``endpoint_sha256``, and ``hashes`` has the policy hash of each
    class to test. Raises ``DaemonNotRunningError`` if no daemon answers, and ``SelfTestError`` if
    it has other code or another config than this command.
    """
    params = {"endpoint": endpoint["id"]}
    try:
        answer = call("daemon.ping", params, config=config, timeout=_PING_WAIT_S)
    except ClientError as error:
        if error.code is not None:  # it did answer, with an error
            raise
        raise DaemonNotRunningError(str(error)) from error
    difference = _difference(answer, endpoint["auth"], settings, hashes)
    if difference is not None:
        raise SelfTestError(
            f"the running daemon has {difference}, so the result would not count: stop it, "
            "then start evalwright daemon --foreground with the same home"
        )


def _difference(
    answer: Mapping[str, object], auth_path: str, settings: str, hashes: Mapping[str, str]
) -> str | None:
    """What the daemon that gave this answer has other than this command, or None."""
    # Older code may have the same version number, but it doesn't say what it expects.
    if answer.get("version") != __version__ or "selftest" not in answer:
        return "another version of evalwright"
    expected = answer["selftest"]
    if expected is None:
        return "no usable settings for this endpoint"
    if expected["auth_path"] != auth_path or expected["endpoint_sha256"] != settings:
        return "other settings for this endpoint"
    if any(expected["policy_hashes"].get(name) != own for name, own in hashes.items()):
        return "another policy"
    return None


def _check_login(home: Path, endpoint: Mapping[str, object]) -> None:
    """Raise ``SelfTestError`` unless there is a login in the self-test's own config folder."""
    folder = config_folder(home)
    try:
        found = signed_in(folder, home, os.environ, endpoint.get("env", {}))
    except RuntimeError as error:
        raise SelfTestError(f"{error}: check the claude on PATH, then try again") from error
    if not found:
        raise SelfTestError(
            "the self-test has no login: sign in with "
            f"CLAUDE_CONFIG_DIR={shlex.quote(str(folder))} claude auth login"
        )


def _print_cost(endpoint_id: str, runs: int, file: TextIO) -> None:
    """Say what is about to be paid for. It's fewer runs if the self-test ends early."""
    line = f"endpoint {endpoint_id}: up to {runs} harness runs, which use quota or cost money"
    print(_one_line(line), file=file, flush=True)


def _newest_id(store: SqliteStore) -> int | Exception:
    """``selftests.newest_id``, or its error, for ``_store_result`` to raise."""
    try:
        return selftests.newest_id(store)
    except Exception as error:
        return error


def _store_result(
    store: SqliteStore,
    key: selftests.SelfTestKey,
    report: SelfTestReport,
    *,
    after: int | Exception | None,
    home: Path,
    wait: Callable[[float], object],
) -> None:
    """Add the self-test's row, if need be once the database is no longer locked.

    ``after`` is the ``_newest_id`` from the end of the self-test, or None if it failed. Raises
    ``SelfTestError`` if the row can't be added, if ``after`` is an error, or if the self-test
    passed and a failure for the same key was stored since: the older pass would hide it.
    """

    def on_locked() -> None:
        line = (
            "evalwright: the database is locked: trying to store the result for up to "
            f"{selftests.RETRY_SECONDS} more seconds"
        )
        with suppress(Exception):  # as for the cause: the row matters more
            print(line, file=sys.stderr, flush=True)

    try:
        if isinstance(after, Exception):
            raise after
        write = partial(
            selftests.record, store, *key, report, report.cost_usd, home=home, after=after
        )
        selftests.retry_while_locked(store, write, wait=wait, on_locked=on_locked)
    except Exception as error:
        problem = "the result of the self-test was not stored"
        hint = "run it again, with --debug to see why"
        if not report.passed:
            problem += ", and an older pass may still count"
            hint = "run it again before the next task, with --debug to see why"
        raise SelfTestError(f"{problem}: {hint}") from error


def _harness(home: Path, endpoint: Mapping[str, object], path: str) -> Harness:
    """The adapter for the endpoint at ``path`` in the config."""
    if endpoint["harness"] != ClaudeCode.name:
        raise ConfigError(f"config: {path}.harness must be {ClaudeCode.name}")
    return ClaudeCode(home, os.environ, SystemClock(), endpoint_env=endpoint.get("env"))


def _version(harness: Harness) -> str:
    try:
        return harness.version()
    except RuntimeError as error:
        raise SelfTestError(
            "cannot start Claude Code: install it or put it on PATH, or see why with --debug"
        ) from error


def _print_probes(classes: str, report: SelfTestReport) -> None:
    """Print one line per probe: the classes it is for, its name and whether it held."""
    for name, result in _results(report):
        print(_one_line(f"{classes}: {name}: {result}"), flush=True)


def _results(report: SelfTestReport) -> list[tuple[str, str]]:
    """The name of each probe, and whether it held."""
    return [
        (probe["name"], "held" if probe["held"] else f"FAILED ({probe['reason']})")
        for probe in json.loads(report.report)["probes"]
    ]


def _as_json(classes: Sequence[str], report: SelfTestReport) -> dict[str, object]:
    """What ``--json`` prints for one self-test."""
    return {
        "classes": list(classes),
        "passed": report.passed,
        "cost_usd": report.cost_usd,
        "probes": [{"name": name, "result": result} for name, result in _results(report)],
    }


@contextmanager
def _json_document(wanted: bool) -> Iterator[list[dict[str, object]]]:
    """Yield a list for the self-tests, and print it as one document when the block ends.

    Also if an error or a signal ends it, but not without a self-test: their runs are paid.
    """
    done: list[dict[str, object]] = []
    try:
        yield done
    finally:
        if wanted and done:
            print(json.dumps({"selftests": done}, sort_keys=True), flush=True)


def _print_cause(report: EndedReport, *, debug: bool) -> None:
    """Say on stderr which error ended the self-test, without its message: it may hold a path."""
    line = f"evalwright: {report.probe}: {type(report.error).__name__}: see why with --debug"
    print(_one_line(line), file=sys.stderr)
    if debug:
        _print_trace(report.error)


def _print_no_answer(report: NoAnswerReport, *, debug: bool) -> None:
    """Say on stderr why the model gave no answer. Only ``debug`` shows the harness's own text."""
    line = f"evalwright: no answer from the model: {report.cause}: check login and model"
    print(_one_line(line), file=sys.stderr)
    if debug and report.text is not None:
        print(_one_line(redact(report.text)), file=sys.stderr)


def _print_trace(error: BaseException) -> None:
    for line in _trace(error):
        print(line, file=sys.stderr)


def _trace(error: BaseException) -> list[str]:
    # Escaped line by line: an error's message may hold any text from the daemon.
    trace = "".join(traceback.format_exception(error)).removesuffix("\n")
    return [_one_line(line) for line in trace.split("\n")]


def _open_database(path: Path) -> sqlite3.Connection:
    """The database at ``path``, with its schema up to date."""
    try:
        conn = db.connect(path)
        try:
            db.migrate(conn)
        except BaseException:
            conn.close()
            raise
    except sqlite3.Error as error:
        raise DaemonStartError(
            f"cannot open the database {path}: {error}: "
            "run evalwright init, or check that file and its folder"
        ) from error
    return conn


@contextmanager
def _on_stop_signals(stop: Callable[[], None]) -> Iterator[socket.socket]:
    """Call ``stop`` on SIGINT, SIGTERM or SIGHUP, in place of what they did before.

    A SIGHUP that is ignored, as under ``nohup``, stays so.

    Python runs the handler in the main thread, on top of whatever that is doing, so ``stop``
    must not wait for it or take a lock that it may hold.

    A handler that is due just before a blocking call only runs after it. So this also yields a
    socket that gets the number of each signal, as one byte, the moment the signal arrives: wait
    on it too. It gets every signal that has a Python handler, not only these three.
    """
    signums = set(STOP_SIGNALS)
    if signal.getsignal(signal.SIGHUP) == signal.SIG_IGN:
        signums.remove(signal.SIGHUP)
    receiver, sender = socket.socketpair()
    with receiver, sender:
        receiver.setblocking(False)
        sender.setblocking(False)
        before = {signum: signal.signal(signum, lambda *_: stop()) for signum in signums}
        # A full buffer needs no warning: the bytes in it already wake the reader.
        wakeup_fd = signal.set_wakeup_fd(sender.fileno(), warn_on_full_buffer=False)
        try:
            yield receiver
        finally:
            signal.set_wakeup_fd(wakeup_fd)
            for signum, handler in before.items():
                signal.signal(signum, handler)


@contextmanager
def _stop_signals_interrupt() -> Iterator[None]:
    """Make SIGTERM and SIGHUP raise ``KeyboardInterrupt`` in the block, as SIGINT does.

    So all three run the same clean-up. After it, ``_StoppedError`` leaves the block for SIGTERM
    and SIGHUP. Only the first signal counts. Later ones do nothing, also after the block: only the
    exit of the process is left then. A signal that is ignored, as under ``nohup``, stays so.
    """
    received: list[signal.Signals] = []

    def interrupt(signum: int, frame: FrameType | None) -> None:
        if not received:
            received.append(signal.Signals(signum))
            raise KeyboardInterrupt

    before = {signum: signal.getsignal(signum) for signum in STOP_SIGNALS}
    before = {signum: old for signum, old in before.items() if old != signal.SIG_IGN}
    try:
        for signum in before:
            signal.signal(signum, interrupt)
        yield
    finally:
        for signum, old in before.items():
            signal.signal(signum, signal.SIG_IGN if received else old)
        if received and received[0] != signal.SIGINT:
            raise _StoppedError(received[0])


@contextmanager
def _terminal_may_be_gone() -> Iterator[None]:
    """Let no failed write to stdout or stderr get out of the block, or fail again at exit.

    SIGHUP often means that the terminal was closed. The error would replace the exit code.
    """
    with suppress(OSError):
        yield
    for stream in filter(None, (sys.stdout, sys.stderr)):  # None if closed before the start
        try:
            stream.flush()
        except OSError:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, stream.fileno())
            os.close(devnull)


def _failure(error: Exception | KeyboardInterrupt) -> tuple[int, str]:
    """The exit code for an error, and what to print: what failed, then a hint."""
    if isinstance(error, KeyboardInterrupt):
        return 1, "cancelled: run the command again to start over"
    if isinstance(error, _StoppedError):
        return error.exit_code, str(error)
    if isinstance(error, EvalwrightError):
        message = error.message or error.code.name
        hint = (error.data or {}).get("hint")
        return exit_code(error.code), f"{message}: {hint}" if hint else message
    if isinstance(error, ClientError):
        return error.exit_code, str(error)
    if isinstance(error, _UsageError):
        return 2, str(error)
    if isinstance(error, NoTerminalError):
        return 5, str(error)
    if isinstance(
        error,
        (InitError, KeyStoreError, ConfigError, DaemonStartError, BridgeError, SelfTestError),
    ):
        return 1, str(error)
    if isinstance(error, OSError) and error.filename is not None:
        return 1, f"{error.filename}: {error.strerror}: check that path and its permissions"
    return 1, f"{type(error).__name__}: {error}: run again with --debug for the stack trace"


def _home(text: str) -> Path:
    """The value of ``--home``, absolute. An empty one would mean the current folder: refused."""
    if not text:
        raise argparse.ArgumentTypeError("the path is empty")
    # expanduser, because a shell may leave the ~ in --home=~/x as it is.
    return Path(os.path.expanduser(text)).absolute()


def _home_not_given(environ: Mapping[str, str]) -> Path:
    """The home without ``--home``: the one that ``HOME_VARIABLE`` names, or else the default.

    Raises ``_UsageError`` if the value is wrong. With the default, the command would silently use
    another home, and a relative path would be another one in each folder.
    """
    text = environ.get(HOME_VARIABLE)
    if text is None:
        return _home(DEFAULT_HOME)
    if text.startswith("~/"):  # a shell leaves it as it is inside quotes
        text = os.path.expanduser(text)
    if not os.path.isabs(text):
        raise _UsageError(f"{HOME_VARIABLE} is empty or not an absolute path: correct or unset it")
    return Path(text)


def _cmd_launch(args: argparse.Namespace) -> int:
    return launch(args.pgid_file, args.child_argv)


def _cmd_hook(args: argparse.Namespace) -> int:
    return hook(args.event, SystemClock())


def _cmd_mcp_worker(args: argparse.Namespace) -> int:
    server = server_from_env(load_config(args.home), os.environ)
    # Detached: at exit Python closes sys.stdin, and aborts if a thread is still reading it.
    server.serve(sys.stdin.detach(), sys.stdout.buffer)
    return 0


class _CommandParser(argparse.ArgumentParser):
    """A parser whose usage errors are one line. All parsers here are of this class.

    With ``takes_child_argv``, a command's arguments end in ``-- <argv...>``. What follows the
    first ``--`` is another program's argument list. It goes into ``child_argv`` without argparse
    seeing it, so no flag or further ``--`` is taken from it.

    With ``takes_note``, an unrecognized argument isn't repeated in the error: it may be a word of
    a note without quotes, and a note is never printed.
    """

    takes_child_argv = False
    takes_note = False

    def parse_known_args(self, args=None, namespace=None):
        if not self.takes_child_argv:
            namespace, extra = super().parse_known_args(args, namespace)
            if extra and self.takes_note:
                self.error("an argument is not recognized, or a note has no quotes around it")
            return namespace, extra
        args = list(args)
        split = args.index("--") if "--" in args else len(args)
        namespace, extra = super().parse_known_args(args[:split], namespace)
        namespace.child_argv = args[split + 1 :]
        if not namespace.child_argv:
            self.error("a program to run is required after --")
        return namespace, extra

    def error(self, message: str) -> NoReturn:
        # The message may repeat an argument, and a URL may hold a login or a token.
        text = _AFTER_SCHEME.sub("://...", _one_line(message))
        self.exit(2, f"{self.prog}: {text}: see {self.prog} --help\n")


def _global_flags(parser: argparse.ArgumentParser, top: bool) -> None:
    """Add the global flags.

    On a command's parser they default to "not given", so a flag works before or after the
    command name and one position never resets the other.
    """
    default = False if top else argparse.SUPPRESS
    parser.add_argument("--json", action="store_true", default=default, help="machine output")
    parser.add_argument(
        "--debug", action="store_true", default=default, help="show the stack trace of a failure"
    )
    parser.add_argument(
        "--home",
        type=_home,
        default=None if top else argparse.SUPPRESS,  # for None, main() calls _home_not_given()
        metavar="<path>",
        help=f"the evalwright home folder (default: {HOME_VARIABLE}, or else {DEFAULT_HOME})",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _CommandParser(
        prog="evalwright",
        description="A local agent runtime that drafts code reviews and leaves every decision "
        "to you.",
    )
    _global_flags(parser, top=True)
    commands = parser.add_subparsers(dest="command", metavar="<command>")
    commands.required = True
    init = commands.add_parser("init", help="set up the home folder; safe to run again")
    _global_flags(init, top=False)
    init.set_defaults(func=_cmd_init)
    version = commands.add_parser("version", help="print package, API and schema versions")
    _global_flags(version, top=False)
    version.set_defaults(func=_cmd_version)
    daemon = commands.add_parser("daemon", help="run the daemon until SIGINT, SIGTERM or SIGHUP")
    _global_flags(daemon, top=False)
    daemon.add_argument(
        "--foreground", action="store_true", required=True, help="stay in this terminal"
    )
    daemon.set_defaults(func=_cmd_daemon)
    tasks.add_commands(commands, partial(_global_flags, top=False))
    gates.add_commands(commands, partial(_global_flags, top=False))
    clean.add_commands(commands, partial(_global_flags, top=False))
    evals.add_commands(commands, partial(_global_flags, top=False))
    doctor_command = commands.add_parser(
        "doctor", help="check the setup, or with --live that the harness is confined"
    )
    _global_flags(doctor_command, top=False)
    doctor_command.add_argument("--only", metavar="<check>", help="run just this check")
    doctor_command.add_argument(
        "--live",
        action="store_true",
        help="self-test one endpoint with real harness runs, which use quota or cost money",
    )
    doctor_command.add_argument(
        "--endpoint",
        metavar="<id>",
        help="the endpoint that --live tests (default: the first one in the config)",
    )
    doctor_command.set_defaults(func=_cmd_doctor)
    launch_command = commands.add_parser(
        "launch",
        help="internal: record a new process group, then run a program in it",
        usage="evalwright launch [-h] [--json] [--debug] [--home <path>] <pgid file> -- <argv...>",
    )
    launch_command.takes_child_argv = True
    _global_flags(launch_command, top=False)
    launch_command.add_argument("pgid_file", metavar="<pgid file>", type=Path)
    launch_command.set_defaults(func=_cmd_launch)
    hook_command = commands.add_parser(
        "hook", help="internal: log one harness hook event, and block a tool the task denies"
    )
    _global_flags(hook_command, top=False)
    hook_command.add_argument("event", choices=EVENTS)
    hook_command.set_defaults(func=_cmd_hook)
    mcp = commands.add_parser("mcp", help="internal: MCP servers that the harness starts")
    _global_flags(mcp, top=False)
    servers = mcp.add_subparsers(dest="server", metavar="<server>", required=True)
    mcp_worker = servers.add_parser("worker", help="let the harness report its attempt's status")
    _global_flags(mcp_worker, top=False)
    mcp_worker.set_defaults(func=_cmd_mcp_worker)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    platform: str = sys.platform,
    tty: Tty | None = None,
    clock: Clock | None = None,
    harness: Harness | None = None,
    rand: Callable[[int], bytes] = os.urandom,
    wait: Callable[[float], object] = time.sleep,
    which: Callable[[str], str | None] = shutil.which,
    run: Runner | None = None,
) -> int:
    """Run one command and return its exit code (SPEC.md#versions-and-the-cli).

    ``platform`` is a ``sys.platform`` value. ``tty`` is the user's terminal, by default the
    real one. ``clock`` is what ``status`` and ``show`` measure ages with, and what dates a signed
    decision and the results that ``doctor`` stores, by default the machine's. ``harness`` is what
    ``doctor --live`` tests and what ``daemon`` asks for its version and policy, by default the one
    that the config names, and what ``init`` asks for its version, by default Claude Code.
    ``rand(n)`` returns n random bytes, for a decision's nonce. ``wait`` is how ``doctor --live``
    waits, in seconds, for a locked database, and ``eval`` for its result. ``which`` finds a
    program for the checks of ``doctor`` and ``run`` runs it, by default ``doctor.run_program``.
    """
    args = build_parser().parse_args(argv)
    args.platform = platform
    args.tty = RealTty() if tty is None else tty
    args.clock = SystemClock() if clock is None else clock
    args.harness = harness
    args.rand = rand
    args.wait = wait
    args.which = which
    args.run = run
    try:
        if args.home is None:
            args.home = _home_not_given(os.environ)
        return args.func(args)
    # Every failure is one line; --debug adds the stack trace.
    except (Exception, KeyboardInterrupt) as error:
        code, message = _failure(error)
        if args.func is _cmd_daemon:
            # Its scheduler keeps the lock until the process ends, which a blocked terminal must
            # not prevent.
            for line in _trace(error) if args.debug else ():
                print_line(line, sys.stderr)
            print_line(f"evalwright: {_one_line(message)}", sys.stderr)
            flush()
            return code
        with _terminal_may_be_gone() if isinstance(error, _StoppedError) else nullcontext():
            if args.debug:
                _print_trace(error)
            print(f"evalwright: {_one_line(message)}", file=sys.stderr)
        return code


if __name__ == "__main__":
    sys.exit(main())
