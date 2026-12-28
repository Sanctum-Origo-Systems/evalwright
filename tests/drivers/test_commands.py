"""``Commands`` with real child processes: git itself, and a stand-in for ``ssh``."""

import os
import random
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from drivers.git_host import HOST, GitHost

from evalwright.core.clock import FakeClock
from evalwright.drivers.commands import Budget, CommandError, Commands

PROJECT = "fox-team/brown-fox"
URL = f"ssh://git@{HOST}/{PROJECT}.git"
MARKER = "the-lazy-dog-said-this"
SECONDS = 30
POLL_S = 0.01

SSH_OPTIONS = [
    *("-o", "BatchMode=yes"),
    *("-o", "StrictHostKeyChecking=yes"),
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
    deadline = time.monotonic() + 10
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

    threads = threading.active_count()
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", Popen)
        patch.setattr(os, "killpg", killpg)
        yield processes
    assert too_late == []
    assert threading.active_count() == threads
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
    host.wait()
    with (
        host.once_up(lambda: os.kill(started[-1].pid, signal.SIGKILL)),
        _raises("exit", -signal.SIGKILL),
    ):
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


# Output


def test_output_up_to_the_limit_is_returned(commands, budget):
    assert commands.git(_sh("printf 12345"), budget, max_output=5) == b"12345"


def test_more_output_than_the_limit_ends_the_command(host, commands, budget, no_hang):
    with _raises("output"):
        commands.git(_sh(f"printf 123456; read -r _ <{host.gate}"), budget, max_output=5)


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
