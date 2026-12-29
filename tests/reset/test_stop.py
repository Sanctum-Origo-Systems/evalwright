"""Ending the daemon before a reset, and keeping every other one out while it runs.

A small script stands for the daemon. Its PID comes from the real reader of the platform.
"""

import errno
import fcntl
import os
import signal
import socket
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from evalwright.config.load import Config, load
from evalwright.daemon.listener import DaemonRunningError, bind_listener
from evalwright.reset import stop
from evalwright.reset.plan import ResetRefused
from evalwright.reset.stop import keep_daemons_out, stop_daemon

pytestmark = pytest.mark.usefixtures("no_hang")

# It listens on argv[1] and prints the number of each signal that it gets. At SIGTERM it removes
# the socket file and ends 0.5 s later, unless argv[2] is "stays".
# The signals stay blocked and sigwait takes them: a handler that prints could interrupt another
# print, which is an error, and a signal just before a pause() would be missed.
CHILD = r"""
import os, signal, socket, sys, threading

numbers = {signal.SIGTERM, signal.SIGWINCH}
signal.pthread_sigmask(signal.SIG_BLOCK, numbers)
# Never called, but macOS drops a SIGWINCH that has no handler, even a blocked one.
signal.signal(signal.SIGWINCH, lambda number, frame: None)
listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
listener.bind(sys.argv[1])
listener.listen()
os.write(1, b"ready\n")
while True:
    number = signal.sigwait(numbers)
    os.write(1, b"%d\n" % number)
    if number == signal.SIGTERM and sys.argv[2] == "ends":
        os.unlink(sys.argv[1])
        threading.Event().wait(0.5)
        os._exit(0)
"""


@pytest.fixture
def config(home: Path) -> Config:
    return load(home)


@contextmanager
def child(config: Config, at_sigterm: str) -> Iterator[subprocess.Popen]:
    argv = [sys.executable, "-c", CHILD, config.socket_path(), at_sigterm]
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) as process:
        try:
            assert process.stdout.readline() == "ready\n"
            yield process
        finally:
            process.kill()


def signals_of(process: subprocess.Popen) -> list[int]:
    """The signals that a running child has got until now."""
    # sigwait takes the lowest pending number first, so a SIGTERM would be printed before this one.
    process.send_signal(signal.SIGWINCH)
    got = []
    while (number := int(process.stdout.readline())) != signal.SIGWINCH:
        got.append(number)
    return got


def refusal(call: Callable[[], object]) -> str:
    """The message of the refusal, which is one line."""
    with pytest.raises(ResetRefused) as caught:
        call()
    message = str(caught.value)
    assert message.isprintable()
    return message


def never(sock: socket.socket) -> int:
    raise AssertionError("there is no daemon to ask about")


def names(folder: Path) -> set[str]:
    return {str(path) for path in folder.rglob("*")}


def can_lock(path: Path) -> bool:
    with open(path, "a") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def db_lock(config: Config) -> Path:
    return Path(f"{config.db_path()}.lock")


# stop_daemon


def test_it_returns_once_the_process_has_ended(config):
    with child(config, "ends") as process:
        assert stop_daemon(config) is None
        assert process.poll() == 0
        assert process.stdout.read() == f"{int(signal.SIGTERM)}\n"
    assert not config.socket_path().exists()


def test_a_process_that_does_not_end_is_named_and_not_killed(config):
    with child(config, "stays") as process:
        message = refusal(lambda: stop_daemon(config, timeout_s=0.3))
        assert f"PID {process.pid}" in message
        assert signals_of(process) == [signal.SIGTERM]
        assert process.poll() is None


@pytest.mark.parametrize("answer", ["OSError", "LookupError", "0", "1", "own"])
def test_without_a_usable_pid_nothing_is_signalled(config, answer):
    def pid_of(sock):
        match answer:
            case "OSError":
                raise OSError("no\nPID")
            case "LookupError":
                raise LookupError
            case "own":
                return os.getpid()
        return int(answer)

    with child(config, "stays") as process:
        message = refusal(lambda: stop_daemon(config, pid_of=pid_of))
        assert str(config.socket_path()) in message
        assert "by hand" in message
        assert signals_of(process) == []


def test_a_daemon_of_another_user_is_not_signalled(config, monkeypatch):
    monkeypatch.setattr(stop, "peer_uid", lambda sock: os.geteuid() + 1)
    with child(config, "stays") as process:
        message = refusal(lambda: stop_daemon(config))
        assert str(config.socket_path()) in message
        assert signals_of(process) == []


def test_a_peer_whose_uid_cannot_be_read_is_not_signalled(config, monkeypatch):
    def fail(sock):
        raise OSError("no UID")

    monkeypatch.setattr(stop, "peer_uid", fail)
    with child(config, "stays") as process:
        assert str(config.socket_path()) in refusal(lambda: stop_daemon(config))
        assert signals_of(process) == []


def test_a_process_whose_start_time_cannot_be_read_is_not_signalled(config, monkeypatch):
    def fail(pid):
        raise ValueError("unexpected /proc stat line")

    monkeypatch.setattr(stop, "process_start_time", fail)
    with child(config, "stays") as process:
        message = refusal(lambda: stop_daemon(config))
        assert str(config.socket_path()) in message
        assert f"PID {process.pid}" in message
        assert signals_of(process) == []


def test_it_refuses_if_it_cannot_tell_whether_the_process_has_ended(config, monkeypatch):
    def fail(pid, started_at):
        raise PermissionError("not allowed")

    monkeypatch.setattr(stop, "process_alive", fail)
    with child(config, "stays") as process:
        assert f"PID {process.pid}" in refusal(lambda: stop_daemon(config))


def test_a_process_that_has_just_ended_is_fine(config):
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    with child(config, "stays") as process:
        assert stop_daemon(config, pid_of=lambda sock: ended.pid) is None
        assert signals_of(process) == []


def test_without_a_socket_file_there_is_no_daemon(config):
    assert stop_daemon(config, pid_of=never) is None


def test_without_a_home_there_is_no_daemon(short_tmp):
    assert stop_daemon(load(short_tmp / "missing"), pid_of=never) is None
    assert names(short_tmp) == set()


def test_a_home_that_cannot_be_opened_is_refused(short_tmp):
    home = short_tmp / "file"
    home.touch()
    message = refusal(lambda: stop_daemon(Config(home=home, data={}), pid_of=never))
    assert f"cannot open the home {home}: " in message


def test_a_home_that_cannot_be_locked_is_refused(config, monkeypatch):
    def fail(fd, operation):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "flock", fail)
    message = refusal(lambda: stop_daemon(config, pid_of=never))
    assert f"cannot lock the home {config.home}: No locks available" in message


def test_another_reset_is_not_taken_for_the_daemon(config):
    """It listens on the socket too, so its PID is the one that the system gives."""
    with keep_daemons_out(config):
        message = refusal(lambda: stop_daemon(config, pid_of=never))
        assert str(config.home) in message
        assert str(config.home) in refusal(keep_daemons_out(config).__enter__)
        assert config.socket_path().is_socket()
    assert stop_daemon(config, pid_of=never) is None


def test_no_other_reset_starts_while_one_stops_the_daemon(config):
    def pid_of(sock):
        message = refusal(keep_daemons_out(config).__enter__)
        assert f"another reset works on the home {config.home}" in message
        raise LookupError

    with child(config, "stays") as process:
        assert "(LookupError)" in refusal(lambda: stop_daemon(config, pid_of=pid_of))
        assert signals_of(process) == []


def test_with_a_socket_that_nothing_listens_on_there_is_no_daemon(config):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(config.socket_path()))
    assert stop_daemon(config, pid_of=never) is None
    assert config.socket_path().is_socket()


def test_it_refuses_if_it_cannot_connect(home):
    path = home / "evalwright.db/daemon.sock"  # below a file
    (home / "config.yaml").write_text(f"socket: {path}\n")
    assert str(path) in refusal(lambda: stop_daemon(load(home), pid_of=never))


def test_it_refuses_if_connecting_takes_too_long(config, monkeypatch):
    def connect(sock, path, deadline):
        raise TimeoutError

    monkeypatch.setattr(stop, "_connect", connect)
    message = refusal(lambda: stop_daemon(config, pid_of=never))
    assert f"{config.socket_path()}: timed out: " in message


# keep_daemons_out


@pytest.mark.parametrize("fails", [False, True])
def test_the_socket_and_the_database_are_held_until_the_end(config, fails):
    path = config.socket_path()
    try:
        with keep_daemons_out(config):
            with pytest.raises(DaemonRunningError):
                bind_listener(path)
            assert not can_lock(db_lock(config))
            if fails:
                raise LookupError
    except LookupError:
        assert fails
    assert not path.exists()
    assert db_lock(config).exists()
    assert Path(f"{path}.lock").exists()
    assert can_lock(db_lock(config))
    bind_listener(path).close()


def test_the_socket_file_goes_first_and_the_lock_of_the_database_last(config, monkeypatch):
    events = []
    real_unlink, real_close = os.unlink, os.close

    def listening() -> bool:
        try:
            client.recv(1)
        except BlockingIOError:
            return True
        except ConnectionResetError:
            pass
        return False

    def unlink(path, **options):
        events.append(("unlink", listening()))
        real_unlink(path, **options)

    def close(fd):
        events.append(("release", listening()))
        real_close(fd)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        with keep_daemons_out(config):
            client.connect(str(config.socket_path()))
            client.setblocking(False)
            monkeypatch.setattr(os, "unlink", unlink)
            monkeypatch.setattr(os, "close", close)
        monkeypatch.undo()
    # The last one is the lock of the home.
    assert events == [("unlink", True), ("release", False), ("release", False)]


def test_the_socket_of_another_home_stays_if_the_home_is_a_link_that_is_turned(home, short_tmp):
    other, link = short_tmp / "other", short_tmp / "link"
    other.mkdir()
    link.symlink_to(home)
    with bind_listener(other / "evalwright.sock"):
        with keep_daemons_out(load(link)):
            link.unlink()
            link.symlink_to(other)
        assert (other / "evalwright.sock").is_socket()


def test_a_socket_file_that_is_already_gone_is_fine(config):
    with keep_daemons_out(config):
        config.socket_path().unlink()
    assert not config.socket_path().exists()


def test_a_daemon_that_has_started_since_keeps_its_socket(config):
    path = config.socket_path()
    with bind_listener(path), pytest.raises(DaemonRunningError), keep_daemons_out(config):
        pytest.fail("the block ran next to a daemon")
    assert path.is_socket()
    assert not db_lock(config).exists()


def test_it_refuses_at_once_while_a_daemon_has_the_database(config):
    with open(db_lock(config), "w") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        message = refusal(keep_daemons_out(config).__enter__)
        assert str(db_lock(config)) in message
        assert not config.socket_path().exists()
        assert not can_lock(db_lock(config))
    bind_listener(config.socket_path()).close()


def test_a_lock_file_that_is_a_link_is_refused(config, home):
    db_lock(config).symlink_to(home / "elsewhere")
    assert str(db_lock(config)) in refusal(keep_daemons_out(config).__enter__)
    assert not (home / "elsewhere").exists()
    assert not config.socket_path().exists()


def test_a_database_outside_the_home_is_refused_before_any_file_is_made(home, short_tmp):
    outside = short_tmp / "outside"
    outside.mkdir()
    (outside / "my.db").touch()
    (home / "config.yaml").write_text(f"db: {outside}/my.db\n")
    before = names(short_tmp)
    assert f"{outside}/my.db" in refusal(keep_daemons_out(load(home)).__enter__)
    assert names(short_tmp) == before


def test_without_a_database_only_the_socket_is_held(config):
    config.db_path().unlink()
    with keep_daemons_out(config):
        with pytest.raises(DaemonRunningError):
            bind_listener(config.socket_path())
        assert not config.db_path().exists()
        assert not db_lock(config).exists()
    assert not config.socket_path().exists()
    assert not config.db_path().exists()
    assert not db_lock(config).exists()


def test_a_home_whose_real_path_is_too_long_for_a_socket_works_through_a_link(home, short_tmp):
    long = short_tmp / ("long" * 30)
    home.rename(long)
    home.symlink_to(long)
    config = load(home)
    with child(config, "ends") as process:
        stop_daemon(config)
        assert process.poll() == 0
    with keep_daemons_out(config):
        assert (long / "evalwright.sock").is_socket()
    assert not (long / "evalwright.sock").exists()
