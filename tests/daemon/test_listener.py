"""Binding the daemon's socket (SPEC.md#config, SPEC.md#versions-and-the-cli)."""

import errno
import multiprocessing
import os
import socket
import stat
import sys

import pytest
from bind_race import RUNNING, WAIT_SECONDS, WON, contend

from evalwright.daemon.listener import DaemonRunningError, DaemonStartError, bind_listener


@pytest.fixture
def path(short_tmp):
    return short_tmp / "evalwright.sock"


def _leave_stale_socket(path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(path))
    assert path.is_socket()


def _assert_reaches(path, listener):
    """A new client of ``path`` gets a connection that ``listener`` accepts."""
    listener.settimeout(WAIT_SECONDS)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(WAIT_SECONDS)
        client.connect(str(path))
        client.sendall(b"ping")
        server_end, _ = listener.accept()
        with server_end:
            server_end.settimeout(WAIT_SECONDS)
            assert server_end.recv(4) == b"ping"


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_a_new_path_gets_a_listening_private_unix_socket(path):
    with bind_listener(path) as listener:
        assert listener.family == socket.AF_UNIX
        assert listener.type == socket.SOCK_STREAM
        assert _mode(path) == 0o600
        _assert_reaches(path, listener)


def test_the_mode_does_not_depend_on_the_umask(path):
    before = os.umask(0)
    try:
        listener = bind_listener(path)
    finally:
        os.umask(before)
    with listener:
        assert _mode(path) == 0o600


def test_the_file_is_private_before_the_socket_listens(path, monkeypatch):
    modes = []
    real_listen = socket.socket.listen

    def listen(self, *args):
        modes.append(_mode(path))
        real_listen(self, *args)

    monkeypatch.setattr(socket.socket, "listen", listen)
    bind_listener(path).close()
    assert modes == [0o600]


def test_a_stale_socket_is_replaced(path):
    _leave_stale_socket(path)
    with bind_listener(path) as listener:
        assert _mode(path) == 0o600
        _assert_reaches(path, listener)


def test_a_live_socket_is_left_alone(path):
    with bind_listener(path) as first:
        inode = path.stat().st_ino
        with pytest.raises(DaemonRunningError, match="already running"):
            bind_listener(path)
        assert path.stat().st_ino == inode
        first.settimeout(WAIT_SECONDS)
        first.accept()[0].close()  # the probe's own connection
        _assert_reaches(path, first)


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(errno.EACCES, "Permission denied"),
        BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),  # a full backlog
        TimeoutError("timed out"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_any_other_probe_error_keeps_the_file(path, monkeypatch, error):
    _leave_stale_socket(path)
    inode = path.stat().st_ino
    timeouts = []

    def connect(self, address):
        timeouts.append(self.gettimeout())
        raise error

    monkeypatch.setattr(socket.socket, "connect", connect)
    with pytest.raises(DaemonStartError) as caught:
        bind_listener(path)
    assert not isinstance(caught.value, DaemonRunningError)
    assert str(error.strerror or error) in str(caught.value)
    assert path.stat().st_ino == inode
    [timeout] = timeouts
    assert timeout  # neither blocking forever (None) nor giving up at once (0)


def test_a_regular_file_is_left_alone(path):
    path.write_text("keep me")
    with pytest.raises(DaemonStartError) as caught:
        bind_listener(path)
    assert not isinstance(caught.value, DaemonRunningError)
    assert path.read_text() == "keep me"


def test_a_symlink_is_not_followed(path, short_tmp):
    target = short_tmp / "other.sock"
    _leave_stale_socket(target)
    path.symlink_to(target)
    with pytest.raises(DaemonStartError):
        bind_listener(path)
    assert path.is_symlink()
    assert target.is_socket()


@pytest.mark.parametrize(("platform", "limit"), [("darwin", 103), ("linux", 107)])
def test_a_too_long_path_is_refused_before_any_socket(short_tmp, monkeypatch, platform, limit):
    def no_socket(*args, **kwargs):
        raise AssertionError("a socket was created")

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(socket, "socket", no_socket)
    length = limit + 1
    path = short_tmp / ("s" * (length - len(str(short_tmp)) - 1))
    with pytest.raises(DaemonStartError) as caught:
        bind_listener(path)
    message = str(caught.value)
    assert len(message.splitlines()) == 1
    # Without the path, whose random folder name may hold the same digits.
    rest = message.replace(str(path), "", 1)
    assert rest != message
    assert f"{length} bytes" in rest
    assert f"limit of {limit}" in rest
    assert "socket:" in rest
    assert not os.path.lexists(path)


def test_a_missing_folder_is_a_start_error(short_tmp):
    path = short_tmp / "missing" / "evalwright.sock"
    with pytest.raises(DaemonStartError) as caught:
        bind_listener(path)
    assert str(path) in str(caught.value)


def test_daemons_that_start_together_get_one_listener(short_tmp):
    workers, rounds = 4, 40
    paths = [short_tmp / f"{n}.sock" for n in range(rounds)]
    for path in paths:
        _leave_stale_socket(path)
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(workers)
    checked = context.Event()
    processes, receivers = [], []
    try:
        for _ in range(workers):
            receiver, sender = context.Pipe(duplex=False)
            receivers.append(receiver)
            process = context.Process(target=contend, args=(paths, barrier, sender, checked))
            process.start()
            processes.append(process)
            sender.close()  # so that a worker that dies ends the wait below
        outcomes = []
        for receiver in receivers:
            assert receiver.poll(WAIT_SECONDS), "a worker did not finish"
            outcomes.append(receiver.recv())
        for path, *results in zip(paths, *outcomes, strict=True):
            assert sorted(results) == sorted([WON] + [RUNNING] * (workers - 1)), path.name
            # The winner still holds the only listener, so a connection can only reach that one.
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(WAIT_SECONDS)
                client.connect(str(path))
    finally:
        checked.set()
        for process in processes:
            process.join(WAIT_SECONDS)
            if process.is_alive():
                process.kill()
                process.join(WAIT_SECONDS)
        for receiver in receivers:
            receiver.close()


def test_the_lock_file_is_private_and_stays(path, short_tmp):
    lock = short_tmp / "evalwright.sock.lock"
    with bind_listener(path):
        assert stat.S_ISREG(lock.lstat().st_mode)
        assert _mode(lock) == 0o600


@pytest.mark.parametrize("target_exists", [True, False], ids=["file", "dangling"])
def test_a_symlink_as_the_lock_file_is_refused(path, short_tmp, target_exists):
    target = short_tmp / "target"
    if target_exists:
        target.write_text("keep me")
        target.chmod(0o644)
    lock = short_tmp / "evalwright.sock.lock"
    lock.symlink_to(target)
    with pytest.raises(DaemonStartError) as caught:
        bind_listener(path)
    assert not isinstance(caught.value, DaemonRunningError)
    assert str(lock) in str(caught.value)
    assert len(str(caught.value).splitlines()) == 1
    assert lock.is_symlink()
    if target_exists:
        assert target.read_text() == "keep me"
        assert _mode(target) == 0o644
    else:
        assert not target.exists()
    assert not os.path.lexists(path)


@pytest.mark.parametrize("stale", [False, True], ids=["fresh", "stale"])
def test_only_unix_sockets_are_created(path, monkeypatch, stale):
    if stale:
        _leave_stale_socket(path)
    families = []

    class UnixOnly(socket.socket):
        def __init__(self, family=-1, *args, **kwargs):
            assert family == socket.AF_UNIX
            families.append(family)
            super().__init__(family, *args, **kwargs)

    monkeypatch.setattr(socket, "socket", UnixOnly)
    bind_listener(path).close()
    assert len(families) == (2 if stale else 1)  # the probe is one of them
