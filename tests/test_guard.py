"""The conftest guard itself (BT-18)."""

import os
import socket
import subprocess
import sys

import pytest
from guard import GUARDED_PROGRAMS, GuardError, guarded_program, no_live_calls


@pytest.mark.parametrize("program", sorted(GUARDED_PROGRAMS))
def test_subprocess_of_a_guarded_program_fails(program):
    with pytest.raises(GuardError):
        subprocess.run([program, "--version"], check=False)


def test_a_guarded_program_by_full_path_fails():
    with pytest.raises(GuardError):
        subprocess.run(["/usr/local/bin/claude", "-p", "hi"], check=False)


def test_a_guarded_program_in_a_shell_line_fails():
    with pytest.raises(GuardError):
        subprocess.run("cd /tmp && gh api user", shell=True, check=False)


def test_os_system_of_a_guarded_program_fails():
    with pytest.raises(GuardError):
        os.system("glab auth status")


def test_posix_spawnp_of_a_guarded_program_fails():
    with pytest.raises(GuardError):
        os.posix_spawnp("claude", ["claude", "--version"], os.environ)


def test_an_unguarded_program_still_runs():
    done = subprocess.run([sys.executable, "-c", "print('ok')"], capture_output=True, text=True)
    assert done.stdout.strip() == "ok"


@pytest.mark.parametrize("family", [socket.AF_INET, socket.AF_INET6])
def test_an_internet_socket_connection_fails(family):
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        with pytest.raises(GuardError):
            sock.connect(("localhost", 9))
        with pytest.raises(GuardError):
            sock.connect_ex(("localhost", 9))


def test_a_unix_socket_still_works(tmp_path):
    path = str(tmp_path / "s.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(path)
        server.listen(1)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(path)


@pytest.mark.parametrize(
    ("command", "shell", "expected"),
    [
        (["claude", "-p"], False, "claude"),
        (["/opt/homebrew/bin/gh"], False, "gh"),
        ("security find-generic-password", True, "security"),
        ("echo hi; secret-tool lookup a b", True, "secret-tool"),
        ("/usr/bin/glab", False, "glab"),
        (["git", "log"], False, None),
        (["claude-helper"], False, None),
        ("echo claude", True, "claude"),
        ([], False, None),
    ],
)
def test_guarded_program(command, shell, expected):
    assert guarded_program(command, shell=shell) == expected


class _Node:
    def __init__(self, live: bool):
        self.live = live

    def get_closest_marker(self, name):
        return object() if (name == "live" and self.live) else None


class _Request:
    def __init__(self, live: bool):
        self.node = _Node(live)


def test_a_live_test_is_not_guarded():
    # The autouse guard is active here, so step out of it first to see the bare behavior.
    active = subprocess.Popen.__init__
    gen = no_live_calls(_Request(live=True))
    next(gen)
    assert subprocess.Popen.__init__ is active
    with pytest.raises(StopIteration):
        next(gen)


def test_the_guard_is_undone_after_the_test():
    before = subprocess.Popen.__init__
    gen = no_live_calls(_Request(live=False))
    next(gen)
    assert subprocess.Popen.__init__ is not before
    with pytest.raises(StopIteration):
        next(gen)
    assert subprocess.Popen.__init__ is before
