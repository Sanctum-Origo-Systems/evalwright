"""The readers of the peer's UID (SPEC.md#identities-and-scopes) and of its PID."""

import errno
import os
import socket
import struct
import sys

import pytest

from evalwright.daemon import peer

PID = 101
UID = 4242
UCRED = struct.pack("iII", PID, UID, 303)
PEERPID = struct.pack("i", PID)


def _xucred(version: int = 0) -> bytes:
    """A macOS ``struct xucred``, with its two bytes of padding before the 16 groups."""
    return struct.pack("=IIh2x16I", version, UID, 2, 501, 502, *[0] * 14)


class FakeSocket:
    """A socket whose ``getsockopt`` returns or raises ``result`` and records its calls."""

    def __init__(self, result: bytes | OSError):
        self.result = result
        self.calls = []

    def getsockopt(self, level, option, size):
        self.calls.append((level, option, size))
        if isinstance(self.result, OSError):
            raise self.result
        return self.result


def test_each_end_of_a_socket_pair_reads_this_user():
    ends = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with ends[0], ends[1]:
        assert [peer.peer_uid(end) for end in ends] == [os.getuid()] * 2


def test_a_socket_without_a_peer_is_an_error():
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock, pytest.raises(OSError):
        peer.peer_uid(sock)


def test_linux_reads_the_uid_field():
    sock = FakeSocket(UCRED)
    assert peer.linux_peer_uid(sock) == UID
    assert sock.calls == [(socket.SOL_SOCKET, peer.SO_PEERCRED, 12)]


def test_linux_no_peer_uid_is_an_error():
    with pytest.raises(OSError):
        peer.linux_peer_uid(FakeSocket(struct.pack("iII", 0, 0xFFFF_FFFF, 0xFFFF_FFFF)))


def test_macos_reads_the_uid_field():
    sock = FakeSocket(_xucred())
    assert peer.macos_peer_uid(sock) == UID
    assert sock.calls == [(0, 1, 76)]


def test_macos_unknown_version_is_an_error():
    with pytest.raises(OSError):
        peer.macos_peer_uid(FakeSocket(_xucred(version=1)))


@pytest.mark.parametrize(
    ("reader", "full"), [(peer.linux_peer_uid, UCRED), (peer.macos_peer_uid, _xucred())]
)
@pytest.mark.parametrize("keep", [0, 8, -1])  # 8 bytes hold the whole UID field in both layouts
def test_a_truncated_result_is_an_error(reader, full, keep):
    with pytest.raises(OSError):
        reader(FakeSocket(full[:keep]))


@pytest.mark.parametrize("reader", [peer.linux_peer_uid, peer.macos_peer_uid])
def test_a_getsockopt_failure_reaches_the_caller(reader):
    with pytest.raises(OSError) as caught:
        reader(FakeSocket(OSError(errno.ENOTCONN, "not connected")))
    assert caught.value.errno == errno.ENOTCONN


@pytest.mark.parametrize(
    ("platform", "result", "requested"),
    [
        ("linux", UCRED, (socket.SOL_SOCKET, peer.SO_PEERCRED)),
        ("darwin", _xucred(), (peer.SOL_LOCAL, peer.LOCAL_PEERCRED)),
    ],
)
def test_the_default_reader_follows_the_platform(monkeypatch, platform, result, requested):
    monkeypatch.setattr(sys, "platform", platform)
    sock = FakeSocket(result)
    assert peer.peer_uid(sock) == UID
    assert [call[:2] for call in sock.calls] == [requested]


def test_an_unsupported_platform_is_an_error(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    sock = FakeSocket(UCRED)
    with pytest.raises(OSError):
        peer.peer_uid(sock)
    assert sock.calls == []


# The PID


def test_each_end_of_a_socket_pair_reads_the_pid_of_this_process():
    ends = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with ends[0], ends[1]:
        assert [peer.peer_pid(end) for end in ends] == [os.getpid()] * 2


def test_a_socket_without_a_peer_has_no_pid():
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock, pytest.raises(OSError):
        peer.peer_pid(sock)


def test_linux_reads_the_pid_field():
    sock = FakeSocket(UCRED)
    assert peer.linux_peer_pid(sock) == PID
    assert sock.calls == [(socket.SOL_SOCKET, peer.SO_PEERCRED, 12)]


def test_macos_reads_the_pid():
    sock = FakeSocket(PEERPID)
    assert peer.macos_peer_pid(sock) == PID
    assert sock.calls == [(0, 2, 4)]


@pytest.mark.parametrize("pid", [0, -1])
def test_a_pid_below_1_is_an_error(pid):
    with pytest.raises(OSError):
        peer.linux_peer_pid(FakeSocket(struct.pack("iII", pid, UID, 303)))
    with pytest.raises(OSError):
        peer.macos_peer_pid(FakeSocket(struct.pack("i", pid)))


@pytest.mark.parametrize(
    ("reader", "result"),
    [
        (peer.linux_peer_pid, b""),
        (peer.linux_peer_pid, UCRED[:4]),  # holds the whole PID field
        (peer.linux_peer_pid, UCRED[:-1]),
        (peer.macos_peer_pid, b""),
        (peer.macos_peer_pid, PEERPID[:-1]),
    ],
)
def test_a_truncated_pid_result_is_an_error(reader, result):
    with pytest.raises(OSError):
        reader(FakeSocket(result))


@pytest.mark.parametrize("reader", [peer.linux_peer_pid, peer.macos_peer_pid])
def test_a_getsockopt_failure_for_the_pid_reaches_the_caller(reader):
    with pytest.raises(OSError) as caught:
        reader(FakeSocket(OSError(errno.ENOTCONN, "not connected")))
    assert caught.value.errno == errno.ENOTCONN


@pytest.mark.parametrize(
    ("platform", "result", "requested"),
    [
        ("linux", UCRED, (socket.SOL_SOCKET, peer.SO_PEERCRED)),
        ("darwin", PEERPID, (peer.SOL_LOCAL, peer.LOCAL_PEERPID)),
    ],
)
def test_the_default_pid_reader_follows_the_platform(monkeypatch, platform, result, requested):
    monkeypatch.setattr(sys, "platform", platform)
    sock = FakeSocket(result)
    assert peer.peer_pid(sock) == PID
    assert [call[:2] for call in sock.calls] == [requested]


def test_an_unsupported_platform_has_no_pid_reader(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    sock = FakeSocket(UCRED)
    with pytest.raises(OSError):
        peer.peer_pid(sock)
    assert sock.calls == []
