"""The daemon's log on stderr and in ``logs/daemon.log`` (FR-6a)."""

import contextlib
import errno
import os
import stat
import sys
import threading

import pytest
from fake_tokens import FAKE_TOKENS

from evalwright.core.clock import FakeClock
from evalwright.daemon import log as log_module
from evalwright.daemon.log import close_log, log, open_log

NOW = 1_000_000_000  # 2001-09-09, 01:46:40 in UTC
AT = "2001-09-09T01:46:40Z"
MAX_BYTES = 1024 * 1024  # written out, so that a change of the module's limit fails here
WAIT_SECONDS = 30


@pytest.fixture
def home(tmp_path):
    (tmp_path / "logs").mkdir()
    return tmp_path


@pytest.fixture
def path(home):
    return home / "logs/daemon.log"


@pytest.fixture
def clock():
    return FakeClock(NOW)


@pytest.fixture(autouse=True)
def _closed():
    """The log file isn't open in the next test."""
    yield
    close_log("the test ended")


def _report(number: int) -> str:
    reason = os.strerror(number)
    return f"evalwright: cannot write logs/daemon.log: {reason}: check it and its folder\n"


def _fill(path, size=MAX_BYTES) -> bytes:
    """Make a log file of ``size`` bytes, and return them."""
    data = b"x" * (size - 1) + b"\n"
    path.write_bytes(data)
    return data


def _open_files() -> int:
    """How many file descriptors this process has open."""
    return len(os.listdir("/dev/fd"))


@pytest.fixture
def small_disk(monkeypatch):
    """A context manager in which only the given number of bytes can still be written."""

    @contextlib.contextmanager
    def run(left):
        real = os.write

        def write(fd, data):
            nonlocal left
            if not left:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            written = real(fd, data[:left])
            left -= written
            return written

        with monkeypatch.context() as patch:
            patch.setattr(log_module.os, "write", write)
            yield

    return run


def test_a_line_is_on_stderr_and_in_the_file_which_adds_the_time(home, path, clock, capsys):
    open_log(home, clock)
    log("one")
    clock.advance(61)
    log("two")
    assert capsys.readouterr() == ("", "evalwright: one\nevalwright: two\n")
    assert path.read_text() == f"{AT} evalwright: one\n2001-09-09T01:47:41Z evalwright: two\n"


def test_only_lines_logged_while_it_is_open_are_in_the_file(home, path, clock, capsys):
    log("before")
    assert os.listdir(home / "logs") == []
    open_log(home, clock)
    print("not from log", file=sys.stderr)
    close_log("last")
    log("after")
    assert path.read_text() == f"{AT} evalwright: last\n"
    logged = ["evalwright: before", "not from log", "evalwright: last", "evalwright: after"]
    assert capsys.readouterr().err.splitlines() == logged


@pytest.mark.parametrize("token", [token for _, token in FAKE_TOKENS])
def test_a_token_is_redacted_in_the_file(home, path, clock, token):
    open_log(home, clock)
    log(f"found {token}")
    log("next")
    text = path.read_text()
    assert text == f"{AT} evalwright: found [REDACTED]\n{AT} evalwright: next\n"


def test_text_that_is_not_valid_unicode_is_escaped(home, path, clock):
    open_log(home, clock)
    log("a\udcffb")
    assert path.read_text() == f"{AT} evalwright: a\\udcffb\n"


def test_a_new_run_adds_to_the_file(home, path, clock):
    path.write_text("old\n")
    open_log(home, clock)
    log("new")
    assert path.read_text() == f"old\n{AT} evalwright: new\n"


@pytest.mark.parametrize("before", [None, 0o644], ids=["new", "there"])
def test_both_files_have_mode_0600_whatever_the_umask(home, path, clock, before):
    if before is not None:
        path.touch()
        path.chmod(before)
    umask = os.umask(0)
    try:
        open_log(home, clock)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        _fill(path)
        log("in a new file")
    finally:
        os.umask(umask)
    for file in (path, home / "logs/daemon.log.1"):
        assert stat.S_IMODE(file.stat().st_mode) == 0o600


def test_a_line_that_just_fits_stays_and_the_next_one_starts_a_new_file(home, path, clock):
    line = f"{AT} evalwright: one\n"
    old = _fill(path, MAX_BYTES - len(line))
    open_log(home, clock)
    log("one")
    assert os.listdir(home / "logs") == ["daemon.log"]
    assert path.stat().st_size == MAX_BYTES
    log("two")
    assert (home / "logs/daemon.log.1").read_bytes() == old + line.encode()
    assert path.read_text() == f"{AT} evalwright: two\n"


def test_a_line_that_is_one_byte_too_long_starts_a_new_file(home, path, clock):
    line = f"{AT} evalwright: one\n"
    old = _fill(path, MAX_BYTES - len(line) + 1)
    open_log(home, clock)
    log("one")
    assert (home / "logs/daemon.log.1").read_bytes() == old
    assert path.read_text() == line


def test_only_one_older_file_is_kept(home, path, clock):
    (home / "logs/daemon.log.1").write_text("oldest\n")
    old = _fill(path)
    open_log(home, clock)
    log("new")
    assert sorted(os.listdir(home / "logs")) == ["daemon.log", "daemon.log.1"]
    assert (home / "logs/daemon.log.1").read_bytes() == old


def test_lines_of_two_threads_are_whole_and_none_is_lost_at_the_change(home, path, clock):
    # So that the change comes in the middle of what the threads log.
    _fill(path, MAX_BYTES - 10_000)
    open_log(home, clock)
    names, count = "ab", 200
    start = threading.Barrier(len(names))

    def write(name):
        start.wait(WAIT_SECONDS)
        for number in range(count):
            log(f"{name * 40} {number}")

    threads = [threading.Thread(target=write, args=(name,)) for name in names]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT_SECONDS)
        assert not thread.is_alive()

    assert sorted(os.listdir(home / "logs")) == ["daemon.log", "daemon.log.1"]
    _, *older = (home / "logs/daemon.log.1").read_text().splitlines()
    newer = path.read_text().splitlines()
    assert older
    assert newer
    for name in names:
        lines = [line for line in older + newer if name * 40 in line]
        assert lines == [f"{AT} evalwright: {name * 40} {number}" for number in range(count)]
    assert len(older + newer) == len(names) * count


def test_a_file_that_was_rotated_or_deleted_by_another_is_left_alone(home, path, clock):
    # A daemon gives up its socket before its last line, so a new one may already have the file.
    open_log(home, clock)
    log("one")
    os.replace(path, home / "logs/daemon.log.1")
    path.write_text("of the new daemon\n")
    log("two")
    assert (home / "logs/daemon.log.1").read_text() == f"{AT} evalwright: one\n"
    assert path.read_text() == f"of the new daemon\n{AT} evalwright: two\n"
    path.unlink()
    log("three")
    assert path.read_text() == f"{AT} evalwright: three\n"


def test_a_file_that_cannot_be_opened_is_reported_once_and_tried_again(
    tmp_path, path, clock, capsys
):
    (tmp_path / "logs").rmdir()
    open_log(tmp_path, clock)
    log("one")
    log("two")
    expected = _report(errno.ENOENT) + "evalwright: one\nevalwright: two\n"
    assert capsys.readouterr().err == expected
    (tmp_path / "logs").mkdir()
    log("three")
    assert capsys.readouterr().err == "evalwright: three\n"
    assert path.read_text() == f"{AT} evalwright: three\n"


def test_an_older_file_that_cannot_be_replaced_is_reported(home, path, clock, capsys):
    (home / "logs/daemon.log.1").mkdir()
    old = _fill(path)
    open_log(home, clock)
    log("one")
    log("two")
    assert capsys.readouterr().err == f"evalwright: one\n{_report(errno.EISDIR)}evalwright: two\n"
    assert path.read_bytes() == old


def test_a_file_that_fails_again_after_it_worked_is_reported_again(home, path, clock, capsys):
    report = _report(errno.ENOENT)
    open_log(home, clock)
    path.unlink()
    path.parent.rmdir()
    log("one")
    path.parent.mkdir()
    log("two")
    path.unlink()
    path.parent.rmdir()
    log("three")
    lines = ["evalwright: one\n", report, "evalwright: two\n", "evalwright: three\n", report]
    assert capsys.readouterr().err == "".join(lines)


def test_a_fifo_that_has_a_reader_is_refused_and_closed(home, path, clock, capsys):
    # Without a reader, opening it for writing fails already.
    os.mkfifo(path)
    reader = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        before = _open_files()
        open_log(home, clock)
        log("one")
        assert _open_files() == before
        assert os.read(reader, 100) == b""
    finally:
        os.close(reader)
    report = "cannot write logs/daemon.log: not a regular file: check it and its folder"
    assert capsys.readouterr().err == f"evalwright: {report}\nevalwright: one\n"


def test_a_full_disk_leaves_no_part_of_a_line(home, path, clock, small_disk, capsys):
    open_log(home, clock)
    with small_disk(5):
        log("one")
        log("two")
    log("three")
    err = f"evalwright: one\n{_report(errno.ENOSPC)}evalwright: two\nevalwright: three\n"
    assert capsys.readouterr().err == err
    assert path.read_text() == f"{AT} evalwright: three\n"


def test_a_full_disk_at_the_change_leaves_the_new_file_empty(home, path, clock, small_disk):
    old = _fill(path)
    open_log(home, clock)
    with small_disk(5):
        log("one")
    assert (home / "logs/daemon.log.1").read_bytes() == old
    assert path.read_bytes() == b""


def test_one_file_is_open_at_a_time_and_none_after_the_close(home, path, clock):
    before = _open_files()
    open_log(home, clock)
    assert _open_files() == before + 1
    path.unlink()
    log("in a file made again")
    assert _open_files() == before + 1
    _fill(path)
    log("in a new file after the change")
    assert _open_files() == before + 1
    close_log("last")
    assert _open_files() == before


def test_a_line_about_a_lack_of_file_descriptors_is_in_the_file(
    home, path, clock, monkeypatch, capsys
):
    def fail(*args, **options):
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    open_log(home, clock)
    with monkeypatch.context() as patch:
        patch.setattr(log_module.os, "open", fail)
        log("too many open files")
    assert path.read_text() == f"{AT} evalwright: too many open files\n"
    assert capsys.readouterr().err == "evalwright: too many open files\n"


def test_a_child_process_does_not_get_the_file(home, clock):
    open_log(home, clock)
    assert not os.get_inheritable(log_module._file._fd)
