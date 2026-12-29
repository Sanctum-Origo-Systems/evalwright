"""``evalwright daemon --foreground`` (FR-6a), mostly as a real process on a ``short_tmp`` home."""

import errno
import fcntl
import hashlib
import os
import select
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path

import loop_processes
import pytest
from loop_processes import FETCHING, TICKED, ReviewHarness, pass_self_test

import evalwright
from evalwright.adapters.claude_code import policy_hash
from evalwright.classes import loader
from evalwright.classes.loader import ClassSpec, class_spec
from evalwright.cli import main as main_module
from evalwright.cli.client import call
from evalwright.cli.main import build_parser, main
from evalwright.config.load import load
from evalwright.config.schema import PROVIDER_SWITCHES
from evalwright.core.clock import SystemClock
from evalwright.daemon import rpc
from evalwright.daemon.listener import DaemonStartError
from evalwright.daemon.server import Daemon
from evalwright.store import db
from evalwright.store.repo import SqliteStore

WAIT_SECONDS = 30
MARKER = "marker-88c1"
LIMIT = {"darwin": 103, "linux": 107}[sys.platform]
PING_RESULT = {"ok": True, "version": evalwright.__version__, "api": 1, "schema_version": 3}
FOREGROUND = ["daemon", "--foreground"]
BIN = Path(sys.executable).parent
COMMAND = BIN / "evalwright"  # the real command
PATH_HINT = "add the folder of the evalwright command to PATH, then start again"
SIGNUMS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)  # those that stop it
STARTED = f"evalwright: daemon started: version {evalwright.__version__}\n"
STOPPED = "evalwright: daemon stopped\n"


@pytest.fixture(autouse=True)
def _own_registry(monkeypatch):
    """What a daemon in this process registers is gone after the test."""
    monkeypatch.setattr(rpc, "_methods", dict(rpc._methods))


@pytest.fixture(autouse=True)
def _sighup_not_ignored():
    """SIGHUP isn't ignored, even if the tests run under nohup. A child gets the default action."""
    before = signal.signal(signal.SIGHUP, lambda *_: None)
    yield
    signal.signal(signal.SIGHUP, before)


@pytest.fixture
def spawn():
    """Start ``evalwright <args>`` as a process. Those still running are killed at the end.

    ``command`` is what to start it with, and ``path`` its PATH if not that of the tests.
    """
    processes = []

    def run(*args, command=(sys.executable, "-m", "evalwright.cli.main"), path=None):
        process = subprocess.Popen(
            [*map(str, command), *map(str, args)],
            env=os.environ if path is None else {**os.environ, "PATH": str(path)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        processes.append(process)
        return process

    yield run
    for process in processes:
        process.kill()
        process.communicate()


@pytest.fixture
def spawn_ready(spawn):
    """Start a daemon on a home and return it once it says it's ready.

    The home gets the folder ``logs/`` first, as from ``evalwright init``, unless ``logs`` is False.
    """

    def run(home, logs=True, **options):
        if logs:
            (home / "logs").mkdir(exist_ok=True)
        process = spawn(*FOREGROUND, "--home", home, **options)
        readable, _, _ = select.select([process.stdout], [], [], WAIT_SECONDS)
        assert readable, "the daemon printed nothing"
        line = process.stdout.readline()
        assert line == "evalwright daemon ready\n", process.communicate()[1]
        return process

    return run


@pytest.fixture
def no_socket_use(monkeypatch):
    """The addresses that this process tried to bind or connect to."""
    used = []
    monkeypatch.setattr(socket.socket, "bind", lambda self, address: used.append(address))
    monkeypatch.setattr(socket.socket, "connect", lambda self, address: used.append(address))
    return used


@pytest.fixture
def run_steps(short_tmp, monkeypatch):
    """Run the daemon in this process, calling one of ``steps`` right before each wait."""

    def run(*steps, **options):
        left = list(steps)

        class Selector(selectors.DefaultSelector):
            def select(self, timeout=None):
                assert left, "the serve loop woke up more often than expected"
                left.pop(0)()
                ready = super().select(WAIT_SECONDS)
                assert ready, "nothing woke the serve loop"
                return ready

        monkeypatch.setattr(selectors, "DefaultSelector", Selector)
        code = _run_to_the_end(short_tmp, **options)
        assert left == [], "the serve loop ended early"
        return code

    return run


def _run_to_the_end(home: Path, **options) -> int:
    """Run the daemon in this process, and return once the thread of its scheduler has ended too."""
    (home / "logs").mkdir(exist_ok=True)  # as ``evalwright init`` does
    code = main([*FOREGROUND, "--home", str(home)], **options)
    for thread in threading.enumerate():
        if thread.name == "evalwright-scheduler":
            thread.join(WAIT_SECONDS)
            assert not thread.is_alive(), "the scheduler did not stop"
    return code


def _long_home(folder: Path) -> Path:
    return folder / ("h" * 120)


def _assert_too_long(capsys, home: Path) -> None:
    out, err = capsys.readouterr()
    path = home / "evalwright.sock"
    assert out == ""
    assert len(err.splitlines()) == 1
    assert f"{path} is {len(os.fsencode(path))} bytes" in err
    assert f"limit of {LIMIT}" in err
    assert "socket:" in err
    assert "Traceback" not in err
    assert "OSError" not in err


def test_a_ready_daemon_answers_ping_on_a_private_socket(short_tmp, spawn_ready):
    spawn_ready(short_tmp)
    assert call("daemon.ping", {}, home=short_tmp) == PING_RESULT
    assert stat.S_IMODE((short_tmp / "evalwright.sock").stat().st_mode) == 0o600


@pytest.mark.parametrize("signum", SIGNUMS)
def test_a_signal_stops_it_cleanly(short_tmp, spawn_ready, signum):
    process = spawn_ready(short_tmp)
    process.send_signal(signum)
    out, err = process.communicate(timeout=WAIT_SECONDS)
    assert process.returncode == 0
    assert (out, err) == ("", STARTED + STOPPED)  # on stdout, the ready line was the only one
    assert not os.path.lexists(short_tmp / "evalwright.sock")


def test_a_sighup_stops_it_cleanly_when_nobody_reads_its_output(short_tmp, spawn_ready):
    process = spawn_ready(short_tmp)
    process.stdout.close()
    process.stderr.close()
    process.send_signal(signal.SIGHUP)
    assert process.wait(WAIT_SECONDS) == 0
    assert not os.path.lexists(short_tmp / "evalwright.sock")


def test_a_daemon_started_with_sighup_ignored_ends_only_on_sigterm(short_tmp, spawn_ready):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)  # the daemon inherits it, as from nohup
    process = spawn_ready(short_tmp)
    process.send_signal(signal.SIGHUP)
    assert call("daemon.ping", {}, home=short_tmp) == PING_RESULT
    process.send_signal(signal.SIGTERM)
    assert process.communicate(timeout=WAIT_SECONDS) == ("", STARTED + STOPPED)
    assert process.returncode == 0
    assert not os.path.lexists(short_tmp / "evalwright.sock")


def test_a_second_daemon_fails_and_the_first_keeps_answering(short_tmp, spawn, spawn_ready):
    spawn_ready(short_tmp)
    second = spawn(*FOREGROUND, "--home", short_tmp)
    out, err = second.communicate(timeout=WAIT_SECONDS)
    assert second.returncode == 1
    assert out == ""
    assert len(err.splitlines()) == 1
    assert "already running" in err
    assert call("daemon.ping", {}, home=short_tmp) == PING_RESULT


def test_a_stale_socket_does_not_stop_startup(short_tmp, spawn_ready):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(short_tmp / "evalwright.sock"))
    spawn_ready(short_tmp)
    assert call("daemon.ping", {}, home=short_tmp) == PING_RESULT


@pytest.mark.parametrize("exists", [False, True], ids=["no-home", "home"])
@pytest.mark.parametrize("home_first", [False, True], ids=["home-last", "home-first"])
def test_a_too_long_socket_path_is_one_line(short_tmp, capsys, no_socket_use, exists, home_first):
    home = _long_home(short_tmp)
    if exists:
        home.mkdir()
    flags = ["--home", str(home)]
    assert main([*flags, *FOREGROUND] if home_first else [*FOREGROUND, *flags]) == 1
    _assert_too_long(capsys, home)
    assert no_socket_use == []
    assert not (home / "evalwright.db").exists()


def test_a_home_too_long_for_the_file_system_gets_the_same_error(short_tmp, capsys):
    home = short_tmp / ("h" * 300)
    assert main([*FOREGROUND, "--home", str(home)]) == 1
    _assert_too_long(capsys, home)


@pytest.mark.parametrize("debug_first", [False, True])
def test_debug_adds_the_stack_trace_in_both_positions(short_tmp, capsys, debug_first):
    argv = [*FOREGROUND, "--home", str(_long_home(short_tmp))]
    assert main(["--debug", *argv] if debug_first else [*argv, "--debug"]) == 1
    err = capsys.readouterr().err
    assert "Traceback" in err
    assert err.splitlines()[-1].startswith("evalwright: config: ")


@pytest.mark.parametrize(("flags", "debug"), [([], False), (["--debug"], True)])
def test_debug_is_passed_on_to_the_workers(short_tmp, monkeypatch, flags, debug):
    passed = []

    def spawner(*args, **options):
        passed.append(options)
        raise DaemonStartError("this is all the test needs")

    monkeypatch.setattr(main_module, "ProcessSpawner", spawner)
    assert main([*flags, *FOREGROUND, "--home", str(short_tmp)]) == 1
    assert passed == [{"debug": debug}]


def test_global_flags_parse_alike_before_and_after_the_command():
    flags = ["--home", "/x/h", "--debug"]
    before = build_parser().parse_args([*flags, *FOREGROUND])
    after = build_parser().parse_args([*FOREGROUND, *flags])
    assert before == after
    assert (after.home, after.debug) == (Path("/x/h"), True)


def test_foreground_is_required(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["daemon"])
    assert exc.value.code == 2


def test_an_invalid_config_is_one_line(short_tmp, capsys):
    (short_tmp / "config.yaml").write_text("scheduler: { wokers: 2 }\n")
    assert main([*FOREGROUND, "--home", str(short_tmp)]) == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1
    assert "scheduler.wokers" in err
    assert str(short_tmp) in err


def test_a_missing_home_is_one_line_that_names_init(short_tmp, capsys):
    home = short_tmp / "h"
    assert main([*FOREGROUND, "--home", str(home)]) == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1
    assert str(home / "evalwright.db") in err
    assert "run evalwright init" in err
    assert not home.exists()


def test_the_signal_handlers_are_put_back():
    before = [signal.getsignal(signum) for signum in SIGNUMS]
    stops = []
    with main_module._on_stop_signals(lambda: stops.append(1)):
        for signum in SIGNUMS:
            signal.raise_signal(signum)
    assert stops == [1, 1, 1]
    assert [signal.getsignal(signum) for signum in SIGNUMS] == before


@pytest.mark.parametrize("signum", SIGNUMS)
def test_a_signal_whose_handler_has_not_run_ends_the_wait(run_steps, monkeypatch, capsys, signum):
    # Python may only run the handler after the wait. Here the handler never does anything.
    monkeypatch.setattr(Daemon, "shutdown", lambda self: None)
    code = run_steps(lambda: signal.raise_signal(signum))
    assert (code, *capsys.readouterr()) == (0, "evalwright daemon ready\n", STARTED + STOPPED)


def test_a_signal_whose_handler_has_not_run_ends_the_wait_of_a_shortage(
    short_tmp, monkeypatch, capsys
):
    path = short_tmp / "evalwright.sock"
    signalled = []

    def fail(self):
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:

        class Selector(selectors.DefaultSelector):
            def select(self, timeout=None):
                if timeout is None:  # the wait for clients
                    if not signalled:
                        client.connect(str(path))
                else:  # the pause after accept() failed
                    assert timeout == 1.0
                    assert not signalled, "the signal did not end the serve loop"
                    signalled.append(1)
                    signal.raise_signal(signal.SIGTERM)
                    ready = super().select(WAIT_SECONDS)
                    assert ready, "the signal did not end the pause"
                    return ready
                return super().select(timeout)

        monkeypatch.setattr(Daemon, "shutdown", lambda self: None)  # what the handler calls
        monkeypatch.setattr(socket.socket, "accept", fail)
        monkeypatch.setattr(selectors, "DefaultSelector", Selector)
        code = _run_to_the_end(short_tmp)

    assert code == 0
    assert "EMFILE" in capsys.readouterr().err
    assert signalled == [1]
    assert not os.path.lexists(path)


def test_another_signal_leaves_it_serving(short_tmp, run_steps, capsys):
    handled = []
    answers = []

    def ping_then_stop():
        try:
            answers.append(call("daemon.ping", {}, home=short_tmp))
        finally:
            os.kill(os.getpid(), signal.SIGTERM)

    client = threading.Thread(target=ping_then_stop, daemon=True)
    before = signal.signal(signal.SIGUSR1, lambda *_: handled.append(1))
    try:
        # It wakes up for SIGUSR1, then for the client, then for SIGTERM.
        code = run_steps(lambda: signal.raise_signal(signal.SIGUSR1), client.start, lambda: None)
    finally:
        signal.signal(signal.SIGUSR1, before)
    assert (code, *capsys.readouterr()) == (0, "evalwright daemon ready\n", STARTED + STOPPED)
    client.join(WAIT_SECONDS)
    assert handled == [1]
    assert answers == [PING_RESULT]


def test_the_command_puts_the_handlers_and_the_wakeup_fd_back(run_steps):
    handlers = [signal.getsignal(signum) for signum in SIGNUMS]
    receiver, sender = socket.socketpair()
    with receiver, sender:
        sender.setblocking(False)
        original = signal.set_wakeup_fd(sender.fileno())
        try:
            assert run_steps(lambda: signal.raise_signal(signal.SIGTERM)) == 0
        finally:
            after = signal.set_wakeup_fd(original)
        assert after == sender.fileno()
    assert [signal.getsignal(signum) for signum in SIGNUMS] == handlers


def test_a_ping_that_names_an_endpoint_is_told_which_self_test_counts(short_tmp, spawn_ready):
    spawn_ready(short_tmp)
    settings = hashlib.sha256(b'{"env":{},"harness":"claude_code"}').hexdigest()
    names = ("mr_review", "research")
    expected = {
        "auth_path": "subscription_login",
        "endpoint_sha256": settings,
        "policy_hashes": {
            name: policy_hash(class_spec(name).allowed_tools, False) for name in names
        },
    }
    answer = call("daemon.ping", {"endpoint": "claude-max"}, home=short_tmp)
    assert answer == {**PING_RESULT, "selftest": expected}
    for name in ("other", None, ["claude-max"]):
        answer = call("daemon.ping", {"endpoint": name}, home=short_tmp)
        assert answer == {**PING_RESULT, "selftest": None}


# The log file


def _without_times(text: str) -> str:
    """The text of a log file without the time that each line starts with."""
    lines = text.splitlines(keepends=True)
    for line in lines:
        datetime.strptime(line.partition(" ")[0], "%Y-%m-%dT%H:%M:%SZ")
    return "".join(line.partition(" ")[2] for line in lines)


def test_the_log_file_has_the_start_and_last_the_stop(short_tmp, spawn_ready):
    process = spawn_ready(short_tmp)
    path = short_tmp / "logs/daemon.log"
    assert _without_times(path.read_text()) == STARTED
    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=WAIT_SECONDS)
    assert _without_times(path.read_text()) == STARTED + STOPPED


def test_a_start_that_fails_after_the_log_is_open_still_logs_the_stop(
    short_tmp, monkeypatch, capsys
):
    def fail(conn, clock):
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(main_module, "revoke_finished_attempts", fail)
    assert _run_to_the_end(short_tmp) == 1
    assert _without_times((short_tmp / "logs/daemon.log").read_text()) == STARTED + STOPPED
    assert capsys.readouterr().err.startswith(STARTED + STOPPED)


def test_a_second_daemon_adds_nothing_to_the_log(short_tmp, spawn, spawn_ready):
    spawn_ready(short_tmp)
    path = short_tmp / "logs/daemon.log"
    before = path.read_bytes()
    second = spawn(*FOREGROUND, "--home", short_tmp)
    _, err = second.communicate(timeout=WAIT_SECONDS)
    assert second.returncode == 1
    assert "daemon started" not in err
    assert "daemon stopped" not in err
    assert path.read_bytes() == before
    assert os.listdir(short_tmp / "logs") == ["daemon.log"]


def test_a_command_that_is_not_the_daemon_writes_no_log(short_tmp, spawn, spawn_ready):
    (short_tmp / "logs").mkdir()
    assert main(["status", "--home", str(short_tmp)]) == 3  # no daemon is running
    assert os.listdir(short_tmp / "logs") == []
    spawn_ready(short_tmp)
    before = (short_tmp / "logs/daemon.log").read_bytes()
    assert main(["status", "--home", str(short_tmp)]) == 0
    assert (short_tmp / "logs/daemon.log").read_bytes() == before


@pytest.mark.parametrize("case", ["symlink", "folder", "fifo", "no-logs"])
def test_a_log_file_that_cannot_be_opened_leaves_a_daemon_that_answers(
    short_tmp, spawn_ready, case
):
    logs, target = short_tmp / "logs", short_tmp / "target"
    target.write_text("kept")
    if case != "no-logs":
        logs.mkdir()
    if case == "symlink":
        (logs / "daemon.log").symlink_to(target)
    elif case == "folder":
        (logs / "daemon.log").mkdir()
    elif case == "fifo":
        os.mkfifo(logs / "daemon.log")
    process = spawn_ready(short_tmp, logs=False)
    assert call("daemon.ping", {}, home=short_tmp) == PING_RESULT
    process.send_signal(signal.SIGTERM)
    _, err = process.communicate(timeout=WAIT_SECONDS)
    assert process.returncode == 0
    report, *lines = err.splitlines(keepends=True)
    assert report.startswith("evalwright: cannot write logs/daemon.log: ")
    assert lines == [STARTED, STOPPED]
    assert target.read_text() == "kept"
    assert logs.exists() == (case != "no-logs")


def test_a_full_disk_leaves_a_daemon_that_answers(short_tmp, run_steps, monkeypatch, capsys):
    path = short_tmp / "logs/daemon.log"
    real = os.write
    answers = []

    def write(fd, data):
        if path.exists() and os.path.samestat(os.fstat(fd), path.stat()):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return real(fd, data)

    def ping_then_stop():
        try:
            answers.append(call("daemon.ping", {}, home=short_tmp))
        finally:
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(os, "write", write)
    client = threading.Thread(target=ping_then_stop, daemon=True)
    assert run_steps(client.start, lambda: None) == 0
    client.join(WAIT_SECONDS)
    assert answers == [PING_RESULT]
    reason = os.strerror(errno.ENOSPC)
    report = f"evalwright: cannot write logs/daemon.log: {reason}: check it and its folder\n"
    assert capsys.readouterr().err == STARTED + report + STOPPED
    assert path.read_bytes() == b""


# The command on PATH


@pytest.fixture
def folders(short_tmp):
    """An empty home, and an empty folder to be on PATH."""
    home, folder = short_tmp / "h", short_tmp / "bin"
    home.mkdir()
    folder.mkdir()
    return home, folder


def test_a_path_without_the_command_stops_the_start(folders, spawn):
    home, folder = folders
    process = spawn(*FOREGROUND, "--home", home, command=[COMMAND], path=folder)
    out, err = process.communicate(timeout=WAIT_SECONDS)
    assert (process.returncode, out) == (1, "")
    assert err == f"evalwright: evalwright isn't on PATH: {PATH_HINT}\n"
    assert os.listdir(home) == []  # no database and no socket


def test_another_command_first_on_path_stops_the_start_and_is_not_run(folders, spawn):
    home, folder = folders
    other = folder / "evalwright"
    other.write_text(f"#!/bin/sh\necho > '{folder}/was-run'\n")
    other.chmod(0o755)
    process = spawn(*FOREGROUND, "--home", home, command=[COMMAND], path=f"{folder}:{BIN}")
    out, err = process.communicate(timeout=WAIT_SECONDS)
    assert (process.returncode, out) == (1, "")
    problem = f"evalwright on PATH is {other}, which isn't this installation"
    assert err == f"evalwright: {problem}: {PATH_HINT}\n"
    assert os.listdir(home) == []
    assert os.listdir(folder) == ["evalwright"]


def test_a_link_to_the_command_is_accepted(folders, spawn_ready):
    home, folder = folders
    (folder / "evalwright").symlink_to(COMMAND)  # as `uv tool install` does
    spawn_ready(home, command=[COMMAND], path=f"{folder}:{os.defpath}")


@pytest.mark.parametrize("linked", ["interpreter", "path"])
def test_an_environment_behind_a_link_is_accepted(folders, spawn_ready, linked):
    home, folder = folders
    link = folder / "venv"
    link.symlink_to(BIN.parent)
    if linked == "interpreter":
        python, on_path = link / BIN.name / Path(sys.executable).name, BIN
    else:
        python, on_path = sys.executable, link / BIN.name
    command = [python, "-m", "evalwright.cli.main"]
    spawn_ready(home, command=command, path=f"{on_path}:{os.defpath}")


@pytest.mark.parametrize("entry", ["bin", ""])
def test_a_relative_entry_of_path_leads_the_run_to_the_same_command(folders, monkeypatch, entry):
    home, folder = folders
    (folder / "evalwright").symlink_to(COMMAND)
    monkeypatch.chdir(folder if entry == "" else folder.parent)
    monkeypatch.setenv("PATH", f"{entry}:{os.defpath}")
    main_module._check_command_on_path()
    monkeypatch.chdir(home)
    assert os.path.samefile(shutil.which("evalwright"), COMMAND)


@pytest.mark.parametrize("relative", [False, True])
def test_dots_after_a_link_in_path_lead_where_the_system_goes(folders, monkeypatch, relative):
    home, folder = folders
    (home / "inner").mkdir()
    (home / "evalwright").symlink_to(COMMAND)
    (folder / "link").symlink_to(home / "inner")
    monkeypatch.chdir(folder)
    entry = "link/.." if relative else f"{folder}/link/.."
    monkeypatch.setenv("PATH", f"{entry}:{os.defpath}")
    main_module._check_command_on_path()
    monkeypatch.chdir(home / "inner")
    assert os.path.samefile(shutil.which("evalwright"), COMMAND)


def test_status_works_without_the_command_on_path(folders, spawn, spawn_ready):
    home, folder = folders
    spawn_ready(home)
    process = spawn("status", "--home", home, command=[COMMAND], path=folder)
    _, err = process.communicate(timeout=WAIT_SECONDS)
    assert (process.returncode, err) == (0, "")


# The scheduler


BASH = ClassSpec(("Read", "Bash"), 5, 45, "Review it.", True)  # refused: it claims parsed_only
SWITCH = "CLAUDE_CODE_USE_BEDROCK: '1'"
ENTRY = f"id: one, harness: claude_code, auth: cloud_profile, labels: [public], env: {{ {SWITCH} }}"
NO_PROVIDER = (
    "evalwright: config: endpoints[0].env (id 'one') must turn on a cloud provider: "
    f'set one of {", ".join(PROVIDER_SWITCHES)} to "1"'
)


@pytest.mark.parametrize(
    ("config", "classes", "named"),
    [
        ("endpoints: []", {}, "endpoints is empty"),
        (
            f"endpoints: [{{ {ENTRY.replace(SWITCH, f'{SWITCH}, GITLAB_TOKEN: {MARKER}')} }}]",
            {},
            "GITLAB_TOKEN",
        ),
        (f"endpoints: [{{ {ENTRY.replace('claude_code', 'other')} }}]", {}, "endpoints[0].harness"),
        (f"endpoints: [{{ {ENTRY.replace(SWITCH, f'REGION: {MARKER}')} }}]", {}, NO_PROVIDER),
        ("", {"research": BASH}, "research"),
    ],
    ids=["no-endpoint", "refused-variable", "unknown-harness", "no-provider", "refused-class"],
)
def test_what_would_fail_every_attempt_stops_the_start(
    short_tmp, monkeypatch, capsys, no_socket_use, config, classes, named
):
    (short_tmp / "config.yaml").write_text(config)
    for name, spec in classes.items():
        monkeypatch.setitem(loader._BUILT_IN, name, spec)
    assert main([*FOREGROUND, "--home", str(short_tmp)]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert len(err.splitlines()) == 1
    assert named in err
    assert MARKER not in err
    assert no_socket_use == []
    assert os.listdir(short_tmp) == ["config.yaml"]


def test_the_loop_runs_while_the_daemon_serves(short_tmp, run_steps, monkeypatch):
    config = f"scheduler: {{ tick_seconds: 7 }}\ndb: {short_tmp}/x.db"
    (short_tmp / "config.yaml").write_text(config)
    events, daemons = [], []
    has_run = threading.Event()

    class Recorded(Daemon):
        def __init__(self, *args, after_call, **options):
            super().__init__(*args, after_call=after_call, **options)
            self.after_call = after_call
            daemons.append(self)

    class Loop:
        def __init__(self, opener, tick_seconds, *, db_path, after_tick):
            assert (tick_seconds, db_path) == (7, short_tmp / "x.db")
            assert after_tick == daemons[0].drop_ended_statuses

        def run(self):
            assert threading.current_thread().daemon
            events.append("run" if (short_tmp / "evalwright.sock").exists() else "too early")
            has_run.set()

        def wake(self):
            events.append("wake")

        def stop(self):
            events.append("stop")

    monkeypatch.setattr(main_module, "Daemon", Recorded)
    monkeypatch.setattr(main_module, "SchedulerLoop", Loop)
    monkeypatch.setattr(
        main_module, "revoke_finished_attempts", lambda conn, clock: events.append("revoke")
    )

    def end():
        assert has_run.wait(WAIT_SECONDS)
        for method in ("task.add", "daemon.ping", "worker.heartbeat", "worker.finish"):
            events.append(method)
            daemons[0].after_call(method)
        signal.raise_signal(signal.SIGTERM)

    assert run_steps(end) == 0
    expected = ["task.add", "wake", "daemon.ping", "worker.heartbeat", "worker.finish", "wake"]
    assert events == ["revoke", "run", *expected, "stop"]


def test_a_daemon_with_an_empty_queue_leaves_the_harness_alone(run_steps, monkeypatch, capsys):
    ticked = threading.Event()
    monkeypatch.setattr(Daemon, "drop_ended_statuses", lambda self: ticked.set())
    harness = ReviewHarness()

    def end():
        assert ticked.wait(WAIT_SECONDS)
        signal.raise_signal(signal.SIGTERM)

    assert run_steps(end, harness=harness) == 0
    assert harness.calls == []
    assert capsys.readouterr() == ("evalwright daemon ready\n", STARTED + STOPPED)


def test_sigterm_during_a_fetch_ends_the_daemon_and_the_next_one_resets_the_task(short_tmp):
    (short_tmp / "config.yaml").write_text("scheduler: { tick_seconds: 100000 }")
    for name in ("tasks", "logs"):  # as ``evalwright init`` does
        (short_tmp / name).mkdir()
    command = [sys.executable, loop_processes.__file__, "daemon", *FOREGROUND]
    pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    processes = []

    def start(*lines):
        process = subprocess.Popen([*command, "--home", short_tmp], **pipes)
        processes.append(process)
        _expect(process, *lines)
        return process

    try:
        with closing(db.connect(short_tmp / "evalwright.db")) as conn:
            db.migrate(conn)
            pass_self_test(SqliteStore(conn, SystemClock()), load(short_tmp))
            first = start("evalwright daemon ready")
            params = {"class": "mr_review", "template": "mr", "source": "fixture://mr-none-check"}
            task_id = call("task.add", params, home=short_tmp)["task_id"]
            _expect(first, FETCHING)
            with open(short_tmp / "evalwright.db.lock") as lock, pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

            first.send_signal(signal.SIGTERM)
            assert first.communicate(timeout=WAIT_SECONDS) == ("", STARTED + STOPPED)
            assert first.returncode == 0
            assert not os.path.lexists(short_tmp / "evalwright.sock")
            query = "SELECT task_id FROM audit WHERE action = 'preflight_reset'"
            assert conn.execute(query).fetchall() == []

            start("evalwright daemon ready", FETCHING)
            assert conn.execute(query).fetchall() == [(task_id,)]
    finally:
        for process in processes:
            process.kill()
            process.communicate()


def test_a_daemon_whose_installation_was_updated_starts_no_task_until_a_restart(
    short_tmp, monkeypatch, capsys
):
    home, lib = short_tmp / "h", short_tmp / "lib"
    for name in ("tasks", "logs"):  # as ``evalwright init`` does
        (home / name).mkdir(parents=True)
    (home / "config.yaml").write_text("scheduler: { tick_seconds: 100000 }")
    package = Path(evalwright.__file__).parent
    shutil.copytree(package, lib / "evalwright", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setenv("PYTHONPATH", str(lib))  # so the daemon runs from the copy
    pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    processes = []

    def start(mode, *lines):
        command = [sys.executable, loop_processes.__file__, mode, *FOREGROUND, "--home", home]
        process = subprocess.Popen(command, start_new_session=True, **pipes)
        processes.append(process)
        _expect(process, "evalwright daemon ready", *lines)
        return process

    try:
        with closing(db.connect(home / "evalwright.db")) as conn:
            db.migrate(conn)
            pass_self_test(SqliteStore(conn, SystemClock()), load(home))
            first = start("diff-daemon", TICKED)
            with open(lib / "evalwright/worker/runner.py", "a") as file:
                file.write("# updated\n")
            params = {"class": "mr_review", "template": "mr", "source": "fixture://mr-none-check"}
            tasks = []
            for _ in range(2):
                tasks.append(call("task.add", params, home=home)["task_id"])
                _expect(first, TICKED)

            assert main(["status", "--home", str(home)]) == 0
            assert capsys.readouterr().out.count("queued") == 2
            query = "SELECT task_id FROM audit WHERE action = 'preflight_started'"
            assert conn.execute(query).fetchall() == []

            first.send_signal(signal.SIGTERM)
            line = "evalwright: evalwright was updated: restart the daemon to run more tasks\n"
            logged = STARTED + line + STOPPED
            assert first.communicate(timeout=WAIT_SECONDS) == ("", logged)
            assert first.returncode == 0

            start("daemon", FETCHING)
            assert conn.execute(query).fetchall() == [(tasks[0],)]
    finally:
        for process in processes:
            if process.poll() is None:
                # With a worker that it shouldn't have started, which would keep the pipes open.
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate()


def _expect(process: subprocess.Popen, *lines: str) -> None:
    """Read these lines, in any order, from the process's output."""
    read = []
    for _ in lines:
        readable, _, _ = select.select([process.stdout], [], [], WAIT_SECONDS)
        assert readable, "the daemon printed too little"
        # Unbuffered, because select() doesn't see what a buffer holds.
        read.append(_read_line(process.stdout.fileno()))
    assert sorted(read) == sorted(lines)


def _read_line(fd: int) -> str:
    line = b""
    while (byte := os.read(fd, 1)) not in (b"", b"\n"):
        line += byte
    return line.decode()
