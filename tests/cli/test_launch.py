"""``evalwright launch`` (FR-8a): the process group is on disk before the harness runs."""

import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from evalwright.cli import launch as launch_module
from evalwright.cli.launch import RUNNER_VARIABLE, launch, process_start_time
from evalwright.cli.main import build_parser, main

LAUNCH = [sys.executable, "-m", "evalwright.cli.main", "launch"]


class Exec(BaseException):
    """Raised by the fake ``os.execvp``, which like the real one never returns on success.

    Not an ``Exception``, so the error handler in ``main`` doesn't take it for a failure.
    """


@pytest.fixture
def calls(monkeypatch):
    """Fake the calls that would change or replace the test process. Returns those made."""
    made = []

    def execvp(file, argv):
        made.append(("execvp", file, list(argv)))
        raise Exec

    monkeypatch.setattr(launch_module.os, "setsid", lambda: made.append(("setsid",)))
    monkeypatch.setattr(launch_module.os, "fsync", lambda fd: made.append(("fsync",)))
    monkeypatch.setattr(launch_module.os, "execvp", execvp)
    return made


@pytest.fixture
def eastern_time():
    # A POSIX rule, so the test doesn't need the machine's time zone database.
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", "EST5EDT,M3.2.0,M11.1.0")
        time.tzset()
        yield
    time.tzset()


def expected_content():
    return f"{os.getpid()} {process_start_time(os.getpid())}"


def assert_one_error_line(err):
    assert err.endswith("\n")
    assert len(err.splitlines()) == 1
    assert "Traceback" not in err


def test_child_keeps_the_pid_recorded_in_the_pgid_file(tmp_path):
    pgid_file = tmp_path / "harness.pgid"
    child = "import os, sys; print(os.getpid(), flush=True); sys.stdin.read()"
    with subprocess.Popen(
        [*LAUNCH, str(pgid_file), "--", sys.executable, "-c", child],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        child_pid = int(proc.stdout.readline())  # then it blocks until stdin closes
        pid, start_time = map(int, pgid_file.read_text().split(" "))
        assert pid == child_pid == proc.pid
        assert os.getpgid(pid) == os.getsid(pid) == pid
        assert start_time == process_start_time(pid)
    assert proc.returncode == 0


def test_order_is_setsid_then_fsync_of_the_whole_file_then_exec(tmp_path, monkeypatch, calls):
    pgid_file = tmp_path / "harness.pgid"
    pgid_file.write_text("old")
    temporary = tmp_path / f"harness.pgid.{os.getpid()}.tmp"
    real_replace = os.replace

    def fsync(fd):
        synced = os.fstat(fd)
        if stat.S_ISDIR(synced.st_mode):
            assert synced.st_ino == tmp_path.stat().st_ino
            calls.append(("fsync folder", pgid_file.read_text()))
        else:
            assert synced.st_ino == temporary.stat().st_ino
            calls.append(("fsync file", temporary.read_text(), pgid_file.read_text()))

    def replace(source, target):
        calls.append(("replace", source, target))
        real_replace(source, target)

    monkeypatch.setattr(launch_module.os, "fsync", fsync)
    monkeypatch.setattr(launch_module.os, "replace", replace)
    with pytest.raises(Exec):
        launch(pgid_file, ["prog", "arg"])
    assert calls == [
        ("setsid",),
        ("fsync file", expected_content(), "old"),
        ("replace", temporary, pgid_file),
        ("fsync folder", expected_content()),
        ("execvp", "prog", ["prog", "arg"]),
    ]


def test_old_content_is_replaced(tmp_path, calls):
    pgid_file = tmp_path / "harness.pgid"
    pgid_file.write_text("9" * 200 + "\nold\n")
    with pytest.raises(Exec):
        launch(pgid_file, ["prog"])
    assert pgid_file.read_text() == expected_content()


def test_missing_parent_folder_fails_without_exec(tmp_path, calls, capsys):
    assert launch(tmp_path / "absent" / "harness.pgid", ["prog"]) == 1
    assert_one_error_line(capsys.readouterr().err)
    assert calls == [("setsid",)]


@pytest.mark.parametrize(
    ("owner", "name", "error"),
    [
        (launch_module.os, "setsid", PermissionError(1, "Operation not permitted")),
        (launch_module, "process_start_time", FileNotFoundError(2, "No such file or directory")),
        (launch_module, "process_start_time", ValueError("unexpected /proc stat line")),
        (launch_module, "process_start_time", subprocess.CalledProcessError(1, ["ps"])),
        (launch_module.os, "fsync", OSError(5, "Input/output error")),
    ],
)
def test_a_failed_step_fails_without_exec(tmp_path, monkeypatch, calls, capsys, owner, name, error):
    def fail(*args):
        raise error

    monkeypatch.setattr(owner, name, fail)
    assert launch(tmp_path / "harness.pgid", ["prog"]) == 1
    assert_one_error_line(capsys.readouterr().err)
    assert "execvp" not in [call[0] for call in calls]


def test_a_failed_write_fails_without_exec(tmp_path, monkeypatch, calls, capsys):
    class FullDisk:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def write(self, text):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(launch_module, "open", lambda *a, **k: FullDisk(), raising=False)
    assert launch(tmp_path / "harness.pgid", ["prog"]) == 1
    assert_one_error_line(capsys.readouterr().err)
    assert calls == [("setsid",)]


@pytest.mark.parametrize("step", ["write", "fsync", "replace"])
def test_a_failure_after_the_temporary_file_exists_leaves_the_folder_as_it_was(
    tmp_path, monkeypatch, calls, capsys, step
):
    pgid_file = tmp_path / "harness.pgid"
    pgid_file.write_text("old")
    temporary = tmp_path / f"harness.pgid.{os.getpid()}.tmp"
    seen = []

    def fail(*args):
        seen.append(temporary.exists())
        raise OSError(28, "No space left on device")

    def open_with_failing_write(*args, **kwargs):
        file = open(*args, **kwargs)
        file.write = fail
        return file

    if step == "write":
        monkeypatch.setattr(launch_module, "open", open_with_failing_write, raising=False)
    else:
        monkeypatch.setattr(launch_module.os, step, fail)
    assert launch(pgid_file, ["prog"]) == 1
    assert_one_error_line(capsys.readouterr().err)
    assert seen == [True]
    assert "execvp" not in [call[0] for call in calls]
    assert list(tmp_path.iterdir()) == [pgid_file]
    assert pgid_file.read_text() == "old"


def test_a_failed_folder_sync_fails_without_exec(tmp_path, monkeypatch, calls, capsys):
    pgid_file = tmp_path / "harness.pgid"

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(launch_module.os, "fsync", fsync)
    assert launch(pgid_file, ["prog"]) == 1
    assert_one_error_line(capsys.readouterr().err)
    assert calls == [("setsid",)]
    assert list(tmp_path.iterdir()) == [pgid_file]  # no temporary file


def test_a_reader_never_sees_an_empty_or_partial_file(tmp_path, monkeypatch, calls):
    pgid_file = tmp_path / "harness.pgid"
    polled = threading.Condition()
    polls = 0
    seen = set()
    done = threading.Event()

    def read_in_a_loop():
        nonlocal polls
        while not done.is_set():
            try:
                content = pgid_file.read_text()
            except FileNotFoundError:
                content = None
            with polled:
                seen.add(content)
                polls += 1
                polled.notify_all()

    def wait_for_a_poll():
        with polled:
            target = polls + 2  # the next one may have started before this call
            assert polled.wait_for(lambda: polls >= target, timeout=30)

    def open_then_wait(*args, **kwargs):
        file = open(*args, **kwargs)
        wait_for_a_poll()  # while the file being written is still empty
        return file

    monkeypatch.setattr(launch_module, "open", open_then_wait, raising=False)
    reader = threading.Thread(target=read_in_a_loop)
    reader.start()
    try:
        for _ in range(50):
            with pytest.raises(Exec):
                launch(pgid_file, ["prog"])
        wait_for_a_poll()
    finally:
        done.set()
        reader.join()
    assert seen == {None, expected_content()}  # None: before the first launch wrote it


def test_a_symlink_at_the_final_path_is_replaced_not_followed(tmp_path, calls):
    target = tmp_path / "target"
    target.write_text("untouched")
    pgid_file = tmp_path / "harness.pgid"
    pgid_file.symlink_to(target)
    with pytest.raises(Exec):
        launch(pgid_file, ["prog"])
    assert stat.S_ISREG(pgid_file.lstat().st_mode)
    assert pgid_file.read_text() == expected_content()
    assert target.read_text() == "untouched"


def test_a_symlink_at_the_temporary_name_fails_without_exec(tmp_path, calls, capsys):
    target = tmp_path / "target"
    target.write_text("untouched")
    planted = tmp_path / f"harness.pgid.{os.getpid()}.tmp"
    planted.symlink_to(target)
    assert launch(tmp_path / "harness.pgid", ["prog"]) == 1
    assert_one_error_line(capsys.readouterr().err)
    assert calls == [("setsid",)]
    assert target.read_text() == "untouched"
    # The launcher didn't create the symlink, so it doesn't remove it.
    assert set(tmp_path.iterdir()) == {planted, target}


def test_the_file_has_mode_0600_and_is_the_only_new_one(tmp_path, calls):
    pgid_file = tmp_path / "harness.pgid"
    umask = os.umask(0)
    try:
        with pytest.raises(Exec):
            launch(pgid_file, ["prog"])
    finally:
        os.umask(umask)
    assert stat.S_IMODE(pgid_file.stat().st_mode) == 0o600
    assert list(tmp_path.iterdir()) == [pgid_file]


def test_the_program_can_read_its_finished_file_at_once(tmp_path):
    pgid_file = tmp_path / "harness.pgid"
    with subprocess.Popen(
        [*LAUNCH, str(pgid_file), "--", "cat", str(pgid_file)], stdout=subprocess.PIPE, text=True
    ) as proc:
        content = proc.stdout.read()
    assert proc.returncode == 0
    assert re.fullmatch(rf"{proc.pid} \d+", content)


@pytest.fixture
def runner():
    """A process that stands in for the runner. It runs until it is killed."""
    with subprocess.Popen(["cat"], stdin=subprocess.PIPE) as process:
        yield process
        process.kill()


def kill_without_reaping(process):
    process.kill()
    os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)


def launch_for(runner, pgid_file, *argv):
    """Run the real launcher. ``runner`` is the value of the variable that names the runner."""
    return subprocess.run(
        [*LAUNCH, str(pgid_file), "--", *argv],
        env={**os.environ, RUNNER_VARIABLE: runner},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("state", ["not-reaped", "reaped", "reused-pid"])
def test_no_program_starts_if_the_runner_is_not_alive(tmp_path, runner, state):
    started_at = process_start_time(runner.pid)
    if state == "reused-pid":  # another process, which is alive, has the runner's PID
        started_at += 1
    else:
        kill_without_reaping(runner)
        if state == "reaped":
            runner.wait()
    marker = tmp_path / "marker"
    done = launch_for(f"{runner.pid} {started_at}", tmp_path / "harness.pgid", "touch", str(marker))
    assert done.returncode == 1
    assert_one_error_line(done.stderr)
    assert "the runner has ended" in done.stderr
    assert not marker.exists()


def test_with_a_live_runner_the_program_finds_the_file_but_not_the_variable(tmp_path, runner):
    pgid_file = tmp_path / "harness.pgid"
    child = (
        "import json, os, sys\n"
        "print(json.dumps([os.getpid(), open(sys.argv[1]).read(), dict(os.environ)]))"
    )
    value = f"{runner.pid} {process_start_time(runner.pid)}"
    done = launch_for(value, pgid_file, sys.executable, "-c", child, str(pgid_file))
    assert (done.returncode, done.stderr) == (0, "")
    pid, content, env = json.loads(done.stdout)
    assert re.fullmatch(rf"{pid} \d+", content)
    assert "PATH" in env
    assert RUNNER_VARIABLE not in env


def test_a_runner_that_dies_while_the_file_is_written_is_noticed(
    tmp_path, monkeypatch, calls, capsys, runner
):
    pgid_file = tmp_path / "harness.pgid"

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):  # the last step of writing the file
            assert pgid_file.read_text() == expected_content()
            kill_without_reaping(runner)

    monkeypatch.setattr(launch_module.os, "fsync", fsync)
    monkeypatch.setenv(RUNNER_VARIABLE, f"{runner.pid} {process_start_time(runner.pid)}")
    assert launch(pgid_file, ["prog"]) == 1
    assert_one_error_line(capsys.readouterr().err)
    assert calls == [("setsid",)]


@pytest.mark.parametrize("value", ["", "1", "1 2 3", "one two"])
def test_a_malformed_runner_fails_without_exec(tmp_path, monkeypatch, calls, capsys, value):
    monkeypatch.setenv(RUNNER_VARIABLE, value)
    assert launch(tmp_path / "harness.pgid", ["prog"]) == 1
    assert_one_error_line(capsys.readouterr().err)
    assert "execvp" not in [call[0] for call in calls]


def test_a_pipeline_in_the_program_ends_quietly(tmp_path):
    # Not a Python child: Python ignores SIGPIPE and SIGXFSZ again when it starts.
    done = subprocess.run(
        [*LAUNCH, str(tmp_path / "harness.pgid"), "--", "sh", "-c", "yes | head -1"],
        capture_output=True,
        text=True,
    )
    assert (done.returncode, done.stdout, done.stderr) == (0, "y\n", "")


@pytest.mark.parametrize("has_sigxfsz", [True, False])
def test_ignored_signals_are_default_only_for_the_exec(tmp_path, monkeypatch, calls, has_sigxfsz):
    numbers = (signal.SIGPIPE, signal.SIGXFSZ)
    before = [signal.getsignal(number) for number in numbers]
    assert before == [signal.SIG_IGN, signal.SIG_IGN]
    at_exec = []

    def execvp(file, argv):
        at_exec.extend(signal.getsignal(number) for number in numbers)
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(launch_module.os, "execvp", execvp)
    if not has_sigxfsz:
        monkeypatch.delattr(launch_module.signal, "SIGXFSZ")
    assert launch(tmp_path / "harness.pgid", ["prog"]) == 1
    assert at_exec == [signal.SIG_DFL, signal.SIG_DFL if has_sigxfsz else signal.SIG_IGN]
    assert [signal.getsignal(number) for number in numbers] == before


def test_a_program_that_does_not_exist_exits_1(tmp_path):
    done = subprocess.run(
        [*LAUNCH, str(tmp_path / "harness.pgid"), "--", "evalwright-no-such-program"],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 1
    assert done.stdout == ""
    assert_one_error_line(done.stderr)
    assert "evalwright-no-such-program" in done.stderr


def test_arguments_after_the_separator_reach_the_child_unchanged(tmp_path):
    child_args = ["--json", "a b", "--", "--home", "/x", "", "-h", "--", "launch"]
    child = "import json, sys; print(json.dumps(sys.argv[1:]))"
    done = subprocess.run(
        [*LAUNCH, str(tmp_path / "harness.pgid"), "--", sys.executable, "-c", child, *child_args],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(done.stdout) == child_args


@pytest.mark.parametrize("child_argv", [["--home", "--", "--json"], ["--", "prog"]])
def test_the_child_argv_may_start_with_a_flag_or_separator(tmp_path, calls, child_argv):
    with pytest.raises(Exec):
        main(["--json", "launch", str(tmp_path / "harness.pgid"), "--", *child_argv])
    assert calls[-1] == ("execvp", child_argv[0], child_argv)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (["--home", "/x/h", "--debug"], []),
        ([], ["--home", "/x/h", "--debug"]),
        (["--home", "/x/h"], ["--debug"]),
        (["--debug"], ["--home", "/x/h"]),
    ],
)
def test_global_flags_before_the_separator_are_evalwrights(tmp_path, calls, before, after):
    pgid_file = tmp_path / "harness.pgid"
    child_argv = ["prog", "--home", "/child", "--debug", "--", "--home=/other"]
    argv = [*before, "launch", *after, str(pgid_file), "--", *child_argv]
    args = build_parser().parse_args(argv)
    assert (args.home, args.debug, args.pgid_file) == (Path("/x/h"), True, pgid_file)
    with pytest.raises(Exec):
        main(argv)
    assert calls[-1] == ("execvp", "prog", child_argv)


def test_global_flags_after_the_separator_are_only_the_childs(tmp_path, monkeypatch, calls):
    monkeypatch.setenv("HOME", str(tmp_path))
    child_argv = ["prog", "--home", "/child", "--debug"]
    argv = ["launch", str(tmp_path / "harness.pgid"), "--", *child_argv]
    args = build_parser().parse_args(argv)
    assert (args.home, args.debug) == (tmp_path / "evalwright", False)
    with pytest.raises(Exec):
        main(argv)
    assert calls[-1] == ("execvp", "prog", child_argv)


def test_help_names_every_global_flag(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "200")  # so that no usage is wrapped

    def usage_flags(command):
        with pytest.raises(SystemExit) as exc:
            main([command, "--help"])
        assert exc.value.code == 0
        return re.findall(r"\[.*?\]", capsys.readouterr().out.splitlines()[0])

    # launch's usage is written by hand; argparse writes the one of version, which has no others.
    flags = usage_flags("version")
    assert {"[--json]", "[--debug]", "[--home <path>]"} <= set(flags)
    assert usage_flags("launch") == flags


@pytest.mark.parametrize("nul_in", ["program", "argument"])
def test_a_nul_byte_fails_without_exec(tmp_path, nul_in):
    # In its own process with the real exec, which would replace the test process if it worked.
    code = """if True:
        import sys
        from pathlib import Path
        from evalwright.cli.launch import launch
        argv = [sys.executable, "-c", "print('executed')", "x"]
        argv[{"program": 0, "argument": 3}[sys.argv[2]]] += "\\0"
        sys.exit(launch(Path(sys.argv[1]), argv))
    """
    done = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "harness.pgid"), nul_in],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 1
    assert done.stdout == ""
    assert_one_error_line(done.stderr)


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--", "prog"],
        ["harness.pgid"],
        ["harness.pgid", "--"],
        ["harness.pgid", "prog"],
        ["harness.pgid", "extra", "--", "prog"],
    ],
)
def test_a_missing_file_or_program_is_a_usage_error(tmp_path, monkeypatch, calls, args):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        main(["launch", *args])
    assert exc.value.code == 2
    assert calls == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("lstart", "expected"),
    [
        ("Thu Jan  1 00:00:00 2026\n", 1767243600),  # EST, UTC-5
        ("Wed Jul 15 13:30:05 2026    \n", 1784136605),  # EDT, UTC-4
    ],
)
def test_macos_start_time_comes_from_ps(
    tmp_path, monkeypatch, calls, eastern_time, lstart, expected
):
    runs = []

    def run(argv, **kwargs):
        runs.append((argv, kwargs["env"]["LC_ALL"]))
        return subprocess.CompletedProcess(argv, 0, stdout=lstart, stderr="")

    monkeypatch.setattr(launch_module.sys, "platform", "darwin")
    monkeypatch.setattr(launch_module.subprocess, "run", run)
    pgid_file = tmp_path / "harness.pgid"
    with pytest.raises(Exec):
        launch(pgid_file, ["prog"])
    assert runs == [(["ps", "-o", "lstart=", "-p", str(os.getpid())], "C")]
    assert pgid_file.read_text() == f"{os.getpid()} {expected}"


def test_linux_start_time_is_field_22_after_the_last_parenthesis():
    # Fields 4 to 52 each hold their own number.
    fields = " ".join(["S", *(str(n) for n in range(4, 53))])
    stat = f"4321 (odd) name (x) 7 8) {fields}\n".encode()
    assert launch_module._start_time_from_stat(stat) == 22


def test_a_malformed_stat_line_is_a_value_error():
    with pytest.raises(ValueError):
        launch_module._start_time_from_stat(b"4321 (prog) S 1 2\n")
