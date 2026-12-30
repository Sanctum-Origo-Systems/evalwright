"""``Commands`` with real child processes: git itself, and a stand-in for ``ssh``."""

import contextlib
import os
import random
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from drivers.git_host import HOST, GitHost, HttpsHost

from evalwright.core.clock import FakeClock
from evalwright.drivers import commands as commands_module
from evalwright.drivers.commands import Budget, CommandError, Commands

PROJECT = "fox-team/brown-fox"
URL = f"ssh://git@{HOST}/{PROJECT}.git"
MARKER = "the-lazy-dog-said-this"
SECONDS = 30
POLL_S = 0.01
WAIT_S = 15  # far longer than anything here takes, but ``no_hang`` waits longer

SSH_OPTIONS = [
    *("-o", "BatchMode=yes"),
    *("-o", "StrictHostKeyChecking=yes"),
    *("-o", "UpdateHostKeys=no"),
    *("-o", "ControlMaster=no"),
    *("-o", "ConnectTimeout=15"),
    *("-o", "ForwardAgent=no"),
    *("-o", "ClearAllForwardings=yes"),
]
GIT_CONFIG = [
    *("-c", "core.attributesFile=/dev/null"),
    *("-c", "core.hooksPath=/dev/null"),
    *("-c", "credential.helper="),
    *("-c", "gc.auto=0"),
    *("-c", "maintenance.auto=false"),
    *("-c", "submodule.recurse=false"),
]


@dataclass
class Started:
    """One process that ``Commands`` has started."""

    argv: list[str]
    options: dict
    pid: int


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # macOS, for a group whose processes have all ended
        return True
    return True


def _eventually(condition: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + WAIT_S
    while not condition():
        if time.monotonic() > deadline:
            return False
        threading.Event().wait(0.01)
    return True


@pytest.fixture(autouse=True)
def started(monkeypatch) -> Iterator[list[Started]]:
    """What was started. Afterwards nothing of it is left, and no reaped group was signalled."""
    processes: list[Started] = []
    too_late: list[int] = []
    real_popen, real_killpg = subprocess.Popen, os.killpg

    class Popen(real_popen):
        def __init__(self, argv, **options):
            super().__init__(argv, **options)
            if options.get("process_group") == 0:  # the helper's own git has no group
                processes.append(Started(argv, options, self.pid))

    def killpg(pgid, number):
        try:
            os.waitid(os.P_PID, pgid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            too_late.append(pgid)
        real_killpg(pgid, number)

    threads = set(threading.enumerate())
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", Popen)
        patch.setattr(os, "killpg", killpg)
        yield processes
    assert too_late == []
    # Not how many: one that an earlier test has left may end meanwhile.
    assert set(threading.enumerate()) <= threads
    for process in processes:
        # init may take a moment to reap a killed grandchild.
        assert _eventually(lambda pid=process.pid: not _group_exists(pid))


@pytest.fixture
def host(tmp_path) -> GitHost:
    return GitHost(tmp_path / "host")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(1000)


@pytest.fixture
def budget(clock) -> Budget:
    return Budget(clock, SECONDS)


@pytest.fixture
def commands(host) -> Commands:
    return Commands(host.environ, poll_s=POLL_S)


def _login(commands, budget):
    commands.ssh_login(HOST, budget)


def _git(commands, budget):
    commands.git(["ls-remote", URL], budget, max_output=1000)


def _stream(commands, budget):
    with commands.git_stream(["ls-remote", URL], budget) as stream:
        stream.read()


every_way = pytest.mark.parametrize("run", [_login, _git, _stream])


def _sh(line: str) -> list[str]:
    """Arguments that make git run a shell line. It has the stdout and the group of git."""
    return ["-c", f"alias.line=!{line}", "line"]


def _raises(kind: str, exit_code: int | None = None):
    def matches(error: CommandError) -> bool:
        return (error.kind, error.exit_code) == (kind, exit_code)

    return pytest.raises(CommandError, check=matches)


# Arguments and environment


def test_git_lists_the_refs_of_the_host(host, commands, budget):
    commit = host.commit(PROJECT, {"a.txt": b"one\n"})
    host.commit(PROJECT, {"a.txt": b"two\n"}, parents=(commit,), ref="refs/merge-requests/1/head")
    listed = commands.git(["ls-remote", URL, "refs/heads/main"], budget, max_output=1000)
    assert listed.decode() == f"{commit}\trefs/heads/main\n"
    listed = commands.git(["ls-remote", URL], budget, max_output=1000)
    assert b"refs/merge-requests/1/head" in listed
    assert host.url(PROJECT) == URL
    for call in host.calls:
        assert call.args[: len(SSH_OPTIONS)] == SSH_OPTIONS
        assert call.args[-2:] == [f"git@{HOST}", f"git-upload-pack '/{PROJECT}.git'"]


def test_the_login_has_the_same_options(host, commands, budget):
    commands.ssh_login(HOST, budget)
    (call,) = host.calls
    assert call.args == [*SSH_OPTIONS, "-T", f"git@{HOST}"]


def test_git_gets_its_config_before_the_arguments(host, commands, budget, started):
    repo = host.repository(PROJECT)
    commands.git(["rev-parse", "--is-bare-repository"], budget, repo=repo, max_output=100)
    commands.git(["version"], budget, max_output=100)
    with commands.git_stream(["version"], budget, repo=repo) as stream:
        stream.read()
    inside, outside, streamed = started
    # The folder is only named by the working folder, never in an argument.
    assert inside.argv == [
        *("git", "--git-dir=.", *GIT_CONFIG),
        *("rev-parse", "--is-bare-repository"),
    ]
    assert outside.argv == ["git", *GIT_CONFIG, "version"]
    assert streamed.argv == ["git", "--git-dir=.", *GIT_CONFIG, "version"]
    assert [process.options["cwd"] for process in started] == [repo, "/", repo]


def test_the_environment_holds_only_the_listed_names(host, budget, started):
    kept = host.environ | {
        "USER": "fox",
        "LOGNAME": "fox",
        "LANG": "C",
        "TMPDIR": "/tmp",
        "SSH_AUTH_SOCK": "/tmp/agent",
    }
    dropped = {
        "GITLAB_TOKEN": "ab" * 10,
        "GIT_DIR": "/nowhere",
        "GIT_SSH": "/nowhere/ssh",
        "GIT_CONFIG_COUNT": "nonsense",
        "LD_PRELOAD": "/nowhere/lib.so",
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_SSH_COMMAND": "false",
        "BROWN_FOX": "jumps",
    }
    host.commit(PROJECT, {"a.txt": b"one\n"})
    commands = Commands(kept | dropped, poll_s=POLL_S)
    _login(commands, budget)
    _git(commands, budget)
    fixed = {
        "GIT_ALLOW_PROTOCOL": "ssh",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_SSH_COMMAND": " ".join(["ssh", *SSH_OPTIONS]),
    }
    assert [process.options["env"] for process in started] == [kept | fixed] * 2
    assert len(host.calls) == 2
    for call in host.calls:
        # git puts a folder of its own in front.
        assert call.env["PATH"].endswith(kept["PATH"])
        assert call.env | {"PATH": kept["PATH"]} == call.env | kept | fixed
        assert not call.env.keys() & (dropped.keys() - fixed.keys())


def test_a_missing_variable_stays_missing(host, commands, budget, started):
    commands.ssh_login(HOST, budget)
    assert "SSH_AUTH_SOCK" not in started[0].options["env"]


@pytest.mark.parametrize("scheme", ["https", "file"])
def test_only_ssh_is_allowed(host, commands, budget, scheme):
    host.commit(PROJECT, {"a.txt": b"one\n"})
    place = HOST + "/fox.git" if scheme == "https" else str(host.repository(PROJECT))
    with _raises("exit", 128):
        commands.git(["ls-remote", f"{scheme}://{place}"], budget, max_output=1000)
    assert host.calls == []


# Over HTTPS, without a login


HTTPS_CONFIG = [*GIT_CONFIG, "-c", "http.followRedirects=false"]
HTTPS_URL = f"https://github.com/{PROJECT}.git"


@pytest.fixture
def github(tmp_path) -> HttpsHost:
    return HttpsHost(tmp_path / "github")


def test_over_https_git_gets_no_login_and_no_proxy(github, budget, started):
    kept = {"PATH": github.environ["PATH"], "LANG": "C", "TMPDIR": "/tmp"}
    dropped = {
        "HOME": str(github.home),
        "USER": "fox",
        "LOGNAME": "fox",
        "SSH_AUTH_SOCK": "/tmp/agent",
        "GITHUB_TOKEN": "ab" * 10,
        "GH_TOKEN": "ab" * 10,
        "GIT_ASKPASS": "/nowhere/askpass",
        "GIT_SSH_COMMAND": "false",
        "GIT_ALLOW_PROTOCOL": "ssh",
        "http_proxy": "http://proxy.example.test",
        "https_proxy": "http://proxy.example.test",
        "HTTPS_PROXY": "http://proxy.example.test",
        "ALL_PROXY": "http://proxy.example.test",
    }
    commit = github.commit(PROJECT, {"a.txt": b"one\n"})
    commands = Commands(kept | dropped, poll_s=POLL_S, transport="https")
    listed = commands.git(["ls-remote", HTTPS_URL, "HEAD"], budget, max_output=1000)
    assert listed.decode() == f"{commit}\tHEAD\n"
    assert github.url(PROJECT) == HTTPS_URL

    (process,) = started
    assert process.argv == ["git", *HTTPS_CONFIG, "ls-remote", HTTPS_URL, "HEAD"]
    assert process.options["env"] == kept | {
        "HOME": "/nonexistent",
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_LAZY_FETCH": "1",
    }


def test_over_https_there_is_no_ssh_login(github, budget, started):
    commands = Commands(github.environ, poll_s=POLL_S, transport="https")
    with pytest.raises(ValueError, match="only the transport ssh"):
        commands.ssh_login(HOST, budget)
    assert started == []


@pytest.mark.parametrize("scheme", ["ssh", "git", "http", "file"])
def test_only_https_is_allowed(github, budget, scheme):
    github.commit(PROJECT, {"a.txt": b"one\n"})
    github.leave_the_protocols()
    commands = Commands(github.environ, poll_s=POLL_S, transport="https")
    place = str(github.repository(PROJECT)) if scheme == "file" else f"{HOST}/fox.git"
    with _raises("exit", 128):
        commands.git(["ls-remote", f"{scheme}://{place}"], budget, max_output=1000)
    # git itself refuses it, before anything is asked.
    assert github.errors == [f"fatal: transport '{scheme}' not allowed\n"]


def test_the_users_git_files_change_no_diff(host, commands, budget):
    base = host.commit(PROJECT, {"a.txt": b"one\n"})
    head = host.commit(PROJECT, {"a.txt": b"two\n"}, parents=(base,))

    def diff():
        repo = host.repository(PROJECT)
        return commands.git(["diff", base, head], budget, repo=repo, max_output=1000)

    before = diff()
    assert b"--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-one\n+two\n" in before
    (host.home / ".gitconfig").write_text("[diff]\n\tnoprefix = true\n")
    attributes = host.home / ".config/git/attributes"
    attributes.parent.mkdir(parents=True)
    attributes.write_text("* -diff\n")
    assert diff() == before


# How a command ends


@pytest.mark.parametrize("code", [0, 1, 254])
def test_a_host_may_refuse_a_shell(host, commands, budget, code):
    host.exit_with(code)
    commands.ssh_login(HOST, budget)
    assert len(host.calls) == 1


def test_a_failed_login_raises(host, commands, budget):
    host.exit_with(255)
    with _raises("exit", 255):
        commands.ssh_login(HOST, budget)
    assert len(host.calls) == 1  # not retried


@every_way
def test_a_killed_program_has_failed(host, commands, budget, started, no_hang, run):
    def kill():
        assert _eventually(lambda: started)  # it may be up before Popen() has returned
        os.kill(started[-1].pid, signal.SIGKILL)

    host.wait()
    with host.once_up(kill), _raises("exit", -signal.SIGKILL):
        run(commands, budget)


@every_way
def test_a_missing_program_raises(tmp_path, budget, run):
    with _raises("missing"):
        run(Commands({"PATH": str(tmp_path)}), budget)


def test_a_missing_repository_is_no_missing_program(tmp_path, commands, budget):
    with pytest.raises(FileNotFoundError):
        commands.git(["version"], budget, repo=tmp_path / "gone", max_output=100)


@every_way
def test_a_waiting_command_is_killed_with_its_child(host, clock, commands, budget, no_hang, run):
    host.start_child()
    host.wait()
    with host.once_up(lambda: clock.advance(SECONDS)), _raises("timeout"):
        run(commands, budget)


def test_a_command_that_ignores_sigterm_ends_at_the_time_limit(
    host, clock, commands, budget, no_hang
):
    # It ends by itself, but only after ``no_hang`` has failed the test.
    code = """import signal, threading
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("up", flush=True)
threading.Event().wait(60)"""
    _stand_in_for_git(host, code)
    with _raises("timeout"), commands.git_stream([], budget) as stream:
        assert stream.readline() == b"up\n"
        clock.advance(SECONDS)
        assert stream.read() == b""


def test_a_child_that_is_left_behind_is_killed(host, commands, budget, no_hang):
    host.start_child()
    with host.once_up():
        commands.ssh_login(HOST, budget)


def test_a_child_that_holds_the_output_open_is_killed(host, commands, budget, no_hang):
    line = f"(read -r _ <{host.gate}) & echo done"
    assert commands.git(_sh(line), budget, max_output=100) == b"done\n"


def test_commands_share_the_time_of_their_budget(host, clock, commands, budget, no_hang):
    clock.advance(SECONDS - 10)
    commands.ssh_login(HOST, budget)
    host.wait()
    with host.once_up(lambda: clock.advance(10)), _raises("timeout"):
        commands.ssh_login(HOST, budget)


def test_nothing_starts_once_the_time_is_up(clock, commands, budget, started):
    clock.advance(SECONDS)
    with _raises("timeout"):
        commands.ssh_login(HOST, budget)
    assert started == []


def test_a_command_that_ends_before_the_limit_passes(host, clock, commands, budget):
    clock.advance(SECONDS - 1)
    commands.ssh_login(HOST, budget)
    assert len(host.calls) == 1


# The folder


@pytest.mark.parametrize("poll_s", [POLL_S, 60])
def test_a_fetch_that_is_too_large_raises(host, clock, budget, tmp_path, poll_s):
    host.commit(PROJECT, {"noise.bin": random.Random(1).randbytes(1_000_000)})
    commands = Commands(host.environ, poll_s=poll_s)
    repo = tmp_path / "scratch"
    commands.git(["init", "--bare", "--template=", str(repo)], budget, max_output=1000)

    def fetch(max_bytes):
        limited = Budget(clock, SECONDS, folder=repo, max_bytes=max_bytes)
        commands.git(["fetch", URL, "refs/heads/main"], limited, repo=repo, max_output=1000)

    with _raises("folder"):
        fetch(900_000)
    fetch(9_000_000)


def test_a_folder_that_fills_up_ends_the_command(host, clock, commands, tmp_path, no_hang):
    folder = tmp_path / "scratch"  # it may not exist yet
    budget = Budget(clock, SECONDS, folder=folder, max_bytes=50_000)

    def fill():
        (folder / "deep").mkdir(parents=True)
        (folder / "deep/file").write_bytes(b"x" * 50_001)

    host.wait()
    with host.once_up(fill), _raises("folder"):
        commands.ssh_login(HOST, budget)


def test_the_size_of_a_folder_leaves_out_what_links_point_to(clock, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "large").write_bytes(b"x" * 500_000)
    folder = tmp_path / "scratch"
    folder.mkdir()
    (folder / "folder").symlink_to(outside)
    (folder / "file").symlink_to(outside / "large")
    assert Budget(clock, SECONDS, folder=folder, max_bytes=100_000).exceeded() is None
    assert Budget(clock, SECONDS, folder=outside, max_bytes=100_000).exceeded() == "folder"


def test_the_size_of_a_folder_leaves_out_what_vanishes(clock, tmp_path, monkeypatch):
    for name in ("one", "two", "three"):
        (tmp_path / name).mkdir()
    real, looks = os.scandir, []

    def scandir(path):
        """The first folder that is found is a file when it's looked into, the others are gone."""
        looks.append(path)
        if len(looks) == 2:
            for name in ("one", "two", "three"):
                (tmp_path / name).rmdir()
            Path(path).touch()
        return real(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scandir)
        assert Budget(clock, SECONDS, folder=tmp_path, max_bytes=100_000).exceeded() is None
    assert len(looks) == 4


def test_a_file_that_vanishes_before_it_is_measured_is_left_out(clock, tmp_path, monkeypatch):
    class Gone:
        def stat(self, *, follow_symlinks):
            raise FileNotFoundError

    class Entries(list):
        def __enter__(self):
            return self

        def __exit__(self, *error):
            pass

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", lambda path: Entries([Gone()]))
        assert Budget(clock, SECONDS, folder=tmp_path).exceeded() is None


def test_a_folder_that_cannot_be_measured_is_full(clock, tmp_path, monkeypatch):
    def refuse(path):
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", refuse)
        assert Budget(clock, SECONDS, folder=tmp_path, max_bytes=100).exceeded() == "folder"


# Memory

MAX_MEMORY = 100_000_000
# With what Python itself needs it's 200 MB. Zeros wouldn't do: they take no memory until written.
TAKE_MEMORY = "taken = b'x' * 185_000_000"


def _stand_in_for_git(host, code: str, *, in_a_child: bool = False) -> None:
    """Make ``git`` run some Python, either itself or in a child that it waits for."""
    python = shlex.join([sys.executable, "-I", "-c", code])
    line = f"{python}; exit $?" if in_a_child else f"exec {python}"
    git = host.bin / "git"
    git.write_text(f"#!/bin/sh\n{line}\n")
    git.chmod(0o755)


@pytest.fixture
def small(clock) -> Budget:
    return Budget(clock, SECONDS, max_memory=MAX_MEMORY)


@pytest.fixture
def watcher_kills(monkeypatch) -> list[int]:
    """The groups that were killed by the thread that watches them."""
    killed: list[int] = []
    real = os.killpg

    def killpg(pgid, number):
        if threading.current_thread() is not threading.main_thread():
            killed.append(pgid)
        real(pgid, number)

    monkeypatch.setattr(os, "killpg", killpg)
    return killed


def test_the_memory_limit_is_3_gib_by_default(clock):
    assert Budget(clock, SECONDS).max_memory == 3 * 1024**3


@pytest.mark.parametrize("in_a_child", [False, True])
def test_a_command_that_takes_too_much_memory_is_killed(
    host, commands, small, started, watcher_kills, no_hang, in_a_child
):
    _stand_in_for_git(host, f"{TAKE_MEMORY}; open({str(host.gate)!r})", in_a_child=in_a_child)
    with _raises("memory"):
        commands.git([], small, max_output=100)
    assert watcher_kills == [started[0].pid]  # ``started`` checks that nothing of it is left


@pytest.mark.parametrize("part", [b"", b"part\n"])
def test_a_stream_that_takes_too_much_memory_is_killed(host, commands, small, no_hang, part):
    code = f"print({part.decode()!r}, end='', flush=True); {TAKE_MEMORY}; open({str(host.gate)!r})"
    _stand_in_for_git(host, code)
    with _raises("memory"), commands.git_stream([], small) as stream:
        assert stream.read(len(part)) == part
        assert stream.read() == b""


@pytest.mark.parametrize("code", [0, 3])
def test_a_command_under_the_memory_limit_ends_normally(
    host, commands, small, started, monkeypatch, no_hang, code
):
    _stand_in_for_git(host, f"import sys; sys.stdin.read(); print('done'); sys.exit({code})")
    real, looks, looked = commands_module._group_memory, [], threading.Event()

    def group_memory(pgid, env):
        looks.append((pgid, env, real(pgid, env)))
        looked.set()
        return looks[-1][-1]

    monkeypatch.setattr(commands_module, "_group_memory", group_memory)
    read_end, write_end = os.pipe()
    with (
        open(read_end, "rb") as stdin,
        open(write_end, "wb") as hold,
        _raises("exit", code) if code else contextlib.nullcontext(),
        commands.git_stream([], small, stdin=stdin) as stream,
    ):
        assert looked.wait(WAIT_S)
        hold.close()
        assert stream.read() == b"done\n"
    pgid, env, size = looks[0]
    assert pgid == started[0].pid
    assert env == started[0].options["env"]
    assert 0 < size < MAX_MEMORY


@every_way
@pytest.mark.parametrize("error", [PermissionError(MARKER), MemoryError(MARKER)])
def test_memory_that_cannot_be_read_ends_the_command(
    host, commands, budget, monkeypatch, capfd, caplog, no_hang, run, error
):
    up = threading.Event()

    def group_memory(pgid, env):
        if up.is_set():
            raise error
        return 0

    monkeypatch.setattr(commands_module, "_group_memory", group_memory)
    host.wait()
    with host.once_up(up.set), pytest.raises(CommandError) as raised:
        run(commands, budget)
    assert (str(raised.value), repr(raised.value)) == ("memory", "CommandError('memory', None)")
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    out, err = capfd.readouterr()
    assert MARKER not in out + err + caplog.text


def test_a_command_that_ends_while_its_memory_is_read_has_not_failed(
    host, commands, small, monkeypatch, no_hang
):
    _stand_in_for_git(host, "import sys; sys.stdin.read(); print('done')")
    read_end, write_end = os.pipe()
    watchers, looked = [], threading.Event()

    def group_memory(pgid, env):
        watchers.append(threading.current_thread())
        looked.set()
        os.close(write_end)
        os.waitid(os.P_PID, pgid, os.WEXITED | os.WNOWAIT)
        raise LookupError

    monkeypatch.setattr(commands_module, "_group_memory", group_memory)
    with open(read_end, "rb") as stdin, commands.git_stream([], small, stdin=stdin) as stream:
        assert looked.wait(WAIT_S)
        watchers[0].join(WAIT_S)  # its verdict comes before the end of the stream is read
        assert not watchers[0].is_alive()
        assert stream.read() == b"done\n"


@pytest.mark.parametrize(
    ("sizes", "kind"), [([MAX_MEMORY + 1], "memory"), ([MAX_MEMORY, MAX_MEMORY + 1], "timeout")]
)
def test_time_and_memory_that_are_both_exceeded_are_one_error(
    host, clock, small, monkeypatch, started, watcher_kills, no_hang, sizes, kind
):
    """The time is up during the first look. The second one, if any, finds both exceeded."""
    left = iter(sizes)

    def group_memory(pgid, env):
        clock.advance(SECONDS)
        return next(left)

    monkeypatch.setattr("sys.platform", "linux")  # which reads the memory at every look
    monkeypatch.setattr(commands_module, "_group_memory", group_memory)
    commands = Commands(host.environ, poll_s=POLL_S)
    with _raises(kind):
        commands.git(_sh(f"read -r _ <{host.gate}"), small, max_output=100)
    assert watcher_kills == [started[0].pid]


@pytest.mark.parametrize(("platform", "reads"), [("linux", [1, 2, 3, 4, 5, 6]), ("darwin", [1, 6])])
def test_macos_reads_the_memory_at_most_twice_a_second(
    host, clock, monkeypatch, no_hang, platform, reads
):
    looks = 0
    read_at: list[int] = []

    class Counting(Budget):
        def exceeded(self):
            nonlocal looks
            looks += 1
            if looks > 7:  # the first one is before the start
                clock.advance(SECONDS)
            return super().exceeded()

    def group_memory(pgid, env):
        read_at.append(looks - 1)
        return 0

    monkeypatch.setattr("sys.platform", platform)
    monkeypatch.setattr(commands_module, "_group_memory", group_memory)
    with _raises("timeout"):
        Commands(host.environ, poll_s=0.1).git(
            _sh(f"read -r _ <{host.gate}"), Counting(clock, SECONDS), max_output=100
        )
    assert read_at == reads


def test_the_memory_of_a_group_is_added_up_from_proc(tmp_path, monkeypatch):
    def process(pid: int, stat: str | None, statm: str | None) -> None:
        (tmp_path / str(pid)).mkdir()
        for name, text in (("stat", stat), ("statm", statm)):
            if text is not None:
                (tmp_path / str(pid) / name).write_text(text)

    process(10, "10 (git) S 1 10 10 0 -1 0", "900 30 20 1 0 5 0")
    process(11, "11 (a) R 7 7) S 10 10 10 0 -1 0", "800 4 3 1 0 5 0")
    process(12, "12 (git) S 1 12 10 0 -1 0", "700 1000 3 1 0 5 0")  # another group
    process(13, None, None)  # it has just ended
    process(14, "14 (git) S 10 10 10 0 -1 0", None)  # and this one in between
    process(15, "15 (git) S 10 10 10 0 -1 0", "600 2000 3 1 0 5 0")  # so has this one
    (tmp_path / "uptime").write_text("1.0 1.0")
    real = Path.read_bytes

    def read_bytes(path):
        if path.parent.name == "15":
            raise ProcessLookupError
        return real(path)

    with monkeypatch.context() as patch:
        patch.setattr("sys.platform", "linux")
        patch.setattr(commands_module, "_PROC", str(tmp_path))
        patch.setattr(Path, "read_bytes", read_bytes)
        assert commands_module._group_memory(10, {}) == 34 * os.sysconf("SC_PAGE_SIZE")
        with pytest.raises(LookupError):
            commands_module._group_memory(99, {})
        patch.setattr(commands_module, "_PROC", str(tmp_path / "gone"))
        with pytest.raises(FileNotFoundError):
            commands_module._group_memory(10, {})


def test_a_process_of_another_group_that_cannot_be_read_does_not_count(tmp_path, monkeypatch):
    """Linux can hide the processes of other users (``hidepid=1``): listed, not readable."""
    own = os.getpgid(0)
    with subprocess.Popen(["sleep", "60"], process_group=0) as other:
        try:
            for pid, stat in ((os.getpid(), f"1 (git) S 1 {own} 1"), (other.pid, "")):
                (tmp_path / str(pid)).mkdir()
                (tmp_path / str(pid) / "stat").write_text(stat)
                (tmp_path / str(pid) / "statm").write_text("900 30 20 1 0 5 0")
            real = Path.read_bytes

            def read_bytes(path):
                if path.parent.name == str(other.pid):
                    raise PermissionError
                return real(path)

            with monkeypatch.context() as patch:
                patch.setattr("sys.platform", "linux")
                patch.setattr(commands_module, "_PROC", str(tmp_path))
                patch.setattr(Path, "read_bytes", read_bytes)
                assert commands_module._group_memory(own, {}) == 30 * os.sysconf("SC_PAGE_SIZE")
                with pytest.raises(PermissionError):  # one of the group itself does count
                    commands_module._group_memory(other.pid, {})
        finally:
            other.kill()


def _stand_in_for_ps(folder: Path, monkeypatch, script: str) -> None:
    ps = folder / "ps"
    ps.write_text(f"#!/bin/sh\n{script}\n")
    ps.chmod(0o755)
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(commands_module, "_PS", str(ps))


def test_the_memory_of_a_group_is_added_up_from_ps(tmp_path, monkeypatch):
    monkeypatch.setenv("BROWN_FOX", "jumps")
    folder = shlex.quote(str(tmp_path))
    script = f"""printf '%s\\n' "$@" >{folder}/args; env >{folder}/env
printf '   10   300\\n   12 90000\\n   10      4\\n  110  7000\\n   10     0\\n'"""
    _stand_in_for_ps(tmp_path, monkeypatch, script)
    env = {"PATH": os.environ["PATH"], "LANG": "C"}
    assert commands_module._group_memory(10, env) == 304 * 1024
    assert (tmp_path / "args").read_text() == "-axo\npgid=,rss=\n"
    seen = (tmp_path / "env").read_text().splitlines()
    assert "LANG=C" in seen
    assert "BROWN_FOX=jumps" not in seen


@pytest.mark.parametrize(
    ("script", "error"),
    [
        ("echo '10 300'; exit 1", subprocess.CalledProcessError),
        ("echo '12 300'", LookupError),
        ("echo '10 fox'", ValueError),
        ("read -r _ <{gate}", subprocess.TimeoutExpired),
    ],
    ids=["failed", "unlisted", "nonsense", "hangs"],
)
def test_a_ps_that_does_not_tell_raises(host, tmp_path, monkeypatch, no_hang, script, error):
    monkeypatch.setattr(commands_module, "_PS_TIMEOUT_S", WAIT_S if "echo" in script else 0.01)
    _stand_in_for_ps(tmp_path, monkeypatch, script.format(gate=shlex.quote(str(host.gate))))
    with pytest.raises(error):
        commands_module._group_memory(10, {})


# Output


def test_output_up_to_the_limit_is_returned(commands, budget):
    assert commands.git(_sh("printf 12345"), budget, max_output=5) == b"12345"


def test_more_output_than_the_limit_ends_the_command(host, commands, budget, no_hang):
    with _raises("output"):
        commands.git(_sh(f"printf 123456; read -r _ <{host.gate}"), budget, max_output=5)


def test_stderr_is_not_in_the_output(host, commands, budget):
    commit = host.commit(PROJECT, {"a.txt": b"one\n"})
    host.print_to_stderr(MARKER)
    args = ["ls-remote", URL, "refs/heads/main"]
    listed = f"{commit}\trefs/heads/main\n".encode()
    assert commands.git(args, budget, max_output=1000) == listed
    with commands.git_stream(args, budget) as stream:
        assert stream.read() == listed
    assert len(host.calls) == 2


def test_a_stream_yields_all_of_the_output(host, commands, budget):
    noise = random.Random(1).randbytes(300_000)
    host.commit(PROJECT, {"noise.bin": noise})
    repo = host.repository(PROJECT)
    with commands.git_stream(["cat-file", "blob", "main:noise.bin"], budget, repo=repo) as stream:
        assert stream.read() == noise


def test_a_stream_can_have_a_file_as_its_stdin(host, commands, budget, tmp_path):
    commit = host.commit(PROJECT, {"a.txt": b"one\n"})
    (tmp_path / "names").write_text(f"{commit}\n")
    repo = host.repository(PROJECT)
    with (
        open(tmp_path / "names", "rb") as names,
        commands.git_stream(
            ["cat-file", "--batch-check"], budget, repo=repo, stdin=names
        ) as stream,
    ):
        assert stream.read().startswith(f"{commit} commit ".encode())


def test_stdin_is_empty_otherwise(commands, budget):
    assert commands.git(_sh("cat"), budget, max_output=100) == b""


@every_way
def test_no_command_inherits_stdin(host, commands, budget, started, run):
    """Looks at the argument: pytest's own stdin may be empty too."""
    host.commit(PROJECT, {"a.txt": b"one\n"})
    run(commands, budget)
    assert [process.options["stdin"] for process in started] == [subprocess.DEVNULL]


def test_leaving_a_stream_early_is_no_error(host, commands, budget, no_hang):
    line = f"echo one; echo two; read -r _ <{host.gate}"
    with commands.git_stream(_sh(line), budget) as stream:
        assert stream.readline() == b"one\n"


def test_a_stream_that_was_read_to_the_end_raises_the_failure(commands, budget):
    with _raises("exit", 3), commands.git_stream(_sh("echo one; exit 3"), budget) as stream:
        assert list(stream) == [b"one\n"]


@pytest.mark.parametrize("line", ["echo one", "echo one; exit 3"])
def test_the_error_of_a_caller_that_left_early_is_kept(commands, budget, line):
    with pytest.raises(ValueError, match="mine"), commands.git_stream(_sh(line), budget) as stream:
        stream.readline()
        raise ValueError("mine")


def test_the_error_of_a_caller_is_kept_when_git_did_well(commands, budget):
    with (
        pytest.raises(ValueError, match="mine"),
        commands.git_stream(_sh("echo one"), budget) as stream,
    ):
        stream.read()
        raise ValueError("mine")


def test_a_caller_that_fails_on_cut_off_output_gets_the_reason(
    host, clock, commands, budget, no_hang
):
    line = f"printf half; read -r _ <{host.gate}"
    with _raises("timeout"), commands.git_stream(_sh(line), budget) as stream:
        assert stream.read(4) == b"half"
        clock.advance(SECONDS)
        assert stream.read() == b""
        raise ValueError(MARKER)


def test_an_interrupted_stream_leaves_nothing(host, commands, budget, no_hang):
    with (
        pytest.raises(KeyboardInterrupt),
        commands.git_stream(_sh(f"echo one; read -r _ <{host.gate}"), budget) as stream,
    ):
        stream.readline()
        raise KeyboardInterrupt


# close


@every_way
def test_close_ends_a_waiting_command(host, commands, budget, started, no_hang, run):
    def close():
        commands.close()
        commands.close()

    host.start_child()
    host.wait()
    with host.once_up(close), _raises("closed"):
        run(commands, budget)
    before = len(started)
    with _raises("closed"):
        run(commands, budget)
    assert len(started) == before


def test_a_closed_one_says_so_even_when_the_time_is_up(clock, commands, budget):
    commands.close()
    clock.advance(SECONDS)
    with _raises("closed"):
        commands.ssh_login(HOST, budget)


# What an error tells


@every_way
def test_nothing_tells_what_a_command_printed(host, commands, budget, capfd, caplog, run):
    host.print_to_stderr(MARKER)
    host.exit_with(255)
    with pytest.raises(CommandError) as raised:
        run(commands, budget)
    assert len(host.calls) == 1
    error = raised.value
    assert error.__cause__ is None
    assert error.__context__ is None
    code = 255 if run is _login else 128
    assert str(error) == f"exit {code}"
    assert repr(error) == f"CommandError('exit', {code})"
    out, err = capfd.readouterr()
    for secret in (MARKER, URL, HOST):
        assert secret not in out + err + caplog.text


def test_an_error_without_an_exit_code_is_only_its_kind():
    assert str(CommandError("timeout")) == "timeout"


def test_the_environment_is_not_in_the_repr(host):
    commands = Commands(host.environ | {"USER": MARKER})
    assert MARKER not in repr(commands)
    assert str(host.home) not in repr(commands)
