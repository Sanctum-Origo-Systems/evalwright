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


def test_popen_executable_keyword_is_checked():
    with pytest.raises(GuardError):
        subprocess.Popen(["harmless"], executable="/usr/bin/gh")


@pytest.mark.parametrize(
    "call",
    [
        lambda: os.execv("/usr/bin/claude", ["claude"]),
        lambda: os.execvp("gh", ["gh", "auth"]),
        lambda: os.execl("/usr/bin/glab", "glab"),
        lambda: os.spawnvp(os.P_WAIT, "claude", ["claude", "-p"]),
        lambda: os.spawnlp(os.P_WAIT, "gh", "gh", "auth"),
    ],
)
def test_os_exec_and_spawn_of_a_guarded_program_fail(call):
    with pytest.raises(GuardError):
        call()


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


def test_a_unix_socket_still_works(short_tmp):
    path = str(short_tmp / "s.sock")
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
        (["sh", "-c", "gh api user"], False, "gh"),
        (["bash", "-lc", "cd /tmp && claude -p hi"], False, "claude"),
        (["env", "A=1", "-i", "gh", "auth"], False, "gh"),
        (["/usr/bin/time", "-v", "claude"], False, "claude"),
        (["timeout", "5", "glab", "mr"], False, "glab"),
        (["timeout", "5s", "gh"], False, "gh"),
        (["env", "-u", "HOME", "gh"], False, "gh"),
        (["sudo", "-u", "someone", "claude"], False, "claude"),
        (["gh auth status"], True, "gh"),
        (["echo ok", "claude"], True, "claude"),
        (["env", "sh", "-c", "gh api"], False, "gh"),
        (["timeout", "5", "bash", "-c", "claude -p"], False, "claude"),
        (["sudo", "/bin/sh", "-c", "security dump"], False, "security"),
        (["python3", "-c", "import os; os.system('gh api')"], False, "gh"),
        (["/usr/bin/python3.13", "-c", "print('ok')"], False, None),
        (["env", "python3", "-V"], False, None),
        (["sh", "-c", "echo ok"], False, None),
        ("cd /tmp&&gh api", True, "gh"),
        ("true;gh api", True, "gh"),
        ("(gh api)", True, "gh"),
        ("x $(claude -p)", True, "claude"),
        ("echo `security dump`", True, "security"),
        ("echo 'unbalanced; gh", True, "gh"),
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
    # The autouse guard is already active here: a live request must leave Popen as it is.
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


@pytest.fixture(scope="class")  # so it's set up before what conftest.py does for each test
def shell_with_a_home():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("EVALWRIGHT_HOME", "/nonexistent/home")
        yield


def test_the_home_of_the_shell_does_not_reach_a_test(shell_with_a_home):
    assert "EVALWRIGHT_HOME" not in os.environ


def test_short_tmp_fits_a_socket_path_on_every_platform(short_tmp):
    # 104 bytes is macOS's sun_path, the smaller of the two supported platforms.
    assert len(str(short_tmp / "evalwright.sock").encode()) < 104


def test_popen_positional_executable_is_checked():
    with pytest.raises(GuardError):
        subprocess.Popen(["harmless"], -1, "/usr/bin/gh")


def test_a_broad_except_exception_cannot_swallow_the_guard():
    with pytest.raises(GuardError):
        try:
            subprocess.run(["claude", "-p", "hi"], check=False)
        except Exception:  # what product code might do
            pass


@pytest.mark.parametrize("family", [socket.AF_INET, socket.AF_INET6])
def test_a_datagram_to_the_network_fails(family):
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        with pytest.raises(GuardError):
            sock.sendto(b"x", ("localhost", 9))
        with pytest.raises(GuardError):
            sock.sendmsg([b"x"], [], 0, ("localhost", 9))


def test_popen_positional_shell_is_checked():
    with pytest.raises(GuardError):
        subprocess.Popen("gh api", -1, None, None, None, None, None, True, True)
