"""``evalwright daemon --foreground`` (FR-6a), mostly as a real process on a ``short_tmp`` home."""

import errno
import os
import select
import selectors
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import evalwright
from evalwright.cli import main as main_module
from evalwright.cli.client import call
from evalwright.cli.main import build_parser, main
from evalwright.daemon import rpc
from evalwright.daemon.server import Daemon

WAIT_SECONDS = 30
LIMIT = {"darwin": 103, "linux": 107}[sys.platform]
PING_RESULT = {"ok": True, "version": evalwright.__version__, "api": 1, "schema_version": 1}
FOREGROUND = ["daemon", "--foreground"]


@pytest.fixture(autouse=True)
def _own_registry(monkeypatch):
    """What a daemon in this process registers is gone after the test."""
    monkeypatch.setattr(rpc, "_methods", dict(rpc._methods))


@pytest.fixture
def spawn():
    """Start ``evalwright <args>`` as a process. Those still running are killed at the end."""
    processes = []

    def run(*args):
        process = subprocess.Popen(
            [sys.executable, "-m", "evalwright.cli.main", *map(str, args)],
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
    """Start a daemon on a home and return it once it says it's ready."""

    def run(home):
        process = spawn(*FOREGROUND, "--home", home)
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

    def run(*steps):
        left = list(steps)

        class Selector(selectors.DefaultSelector):
            def select(self, timeout=None):
                assert left, "the serve loop woke up more often than expected"
                left.pop(0)()
                ready = super().select(WAIT_SECONDS)
                assert ready, "nothing woke the serve loop"
                return ready

        monkeypatch.setattr(selectors, "DefaultSelector", Selector)
        code = main([*FOREGROUND, "--home", str(short_tmp)])
        assert left == [], "the serve loop ended early"
        return code

    return run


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


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_stops_it_cleanly(short_tmp, spawn_ready, signum):
    process = spawn_ready(short_tmp)
    process.send_signal(signum)
    out, err = process.communicate(timeout=WAIT_SECONDS)
    assert process.returncode == 0
    assert (out, err) == ("", "")  # the ready line was the only one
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
    before = [signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)]
    stops = []
    with main_module._on_stop_signals(lambda: stops.append(1)):
        signal.raise_signal(signal.SIGINT)
        signal.raise_signal(signal.SIGTERM)
    assert stops == [1, 1]
    assert [signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)] == before


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_whose_handler_has_not_run_ends_the_wait(run_steps, monkeypatch, capsys, signum):
    # Python may only run the handler after the wait. Here the handler never does anything.
    monkeypatch.setattr(Daemon, "shutdown", lambda self: None)
    code = run_steps(lambda: signal.raise_signal(signum))
    assert (code, *capsys.readouterr()) == (0, "evalwright daemon ready\n", "")


def test_a_signal_whose_handler_has_not_run_ends_the_wait_of_a_shortage(
    short_tmp, monkeypatch, capsys
):
    path = short_tmp / "evalwright.sock"
    signalled_at = []

    def fail(self):
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:

        class Selector(selectors.DefaultSelector):
            def select(self, timeout=None):
                if timeout is None:  # the wait for clients
                    if not signalled_at:
                        client.connect(str(path))
                else:  # the pause after accept() failed
                    assert timeout == 1.0
                    assert not signalled_at, "the signal did not end the serve loop"
                    signalled_at.append(time.monotonic())
                    signal.raise_signal(signal.SIGTERM)
                return super().select(timeout)

        monkeypatch.setattr(Daemon, "shutdown", lambda self: None)  # what the handler calls
        monkeypatch.setattr(socket.socket, "accept", fail)
        monkeypatch.setattr(selectors, "DefaultSelector", Selector)
        code = main([*FOREGROUND, "--home", str(short_tmp)])
        returned_at = time.monotonic()

    assert code == 0
    assert "EMFILE" in capsys.readouterr().err
    [start] = signalled_at
    assert returned_at - start < 0.5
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
    assert (code, *capsys.readouterr()) == (0, "evalwright daemon ready\n", "")
    client.join(WAIT_SECONDS)
    assert handled == [1]
    assert answers == [PING_RESULT]


def test_the_command_puts_the_handlers_and_the_wakeup_fd_back(run_steps):
    signums = (signal.SIGINT, signal.SIGTERM)
    handlers = [signal.getsignal(signum) for signum in signums]
    receiver, sender = socket.socketpair()
    with receiver, sender:
        sender.setblocking(False)
        original = signal.set_wakeup_fd(sender.fileno())
        try:
            assert run_steps(lambda: signal.raise_signal(signal.SIGTERM)) == 0
        finally:
            after = signal.set_wakeup_fd(original)
        assert after == sender.fileno()
    assert [signal.getsignal(signum) for signum in signums] == handlers
