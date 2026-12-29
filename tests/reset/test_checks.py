"""The reset's safety checks: what each refuses, what it lets pass, and that it changes nothing."""

import os
import shutil
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from evalwright.cli.launch import process_start_time
from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.daemon.leases import FakeSpawner
from evalwright.reset.checks import check_containment, check_leases, check_tasks_without_rows
from evalwright.reset.plan import ResetRefused
from evalwright.reset.snapshot import read_snapshots
from evalwright.store import db

TASK = 41
RUNNER, RUNNER_STARTED = 7001, 500
GROUP, GROUP_STARTED = 7002, 600
ATTEMPT_STARTED = 1000
QUESTIONS = (
    "process_started_at",
    "process_alive",
    "group_gone",
    "group_has_tmpdir",
    "restarted_since",
)


class Processes(FakeSpawner):
    """A fake process check that records each question. A question in ``broken`` raises.

    There are no processes and no restart since the attempts started, until a test changes that.
    """

    def __init__(self) -> None:
        super().__init__(FakeClock(0))
        self.asked: list[tuple] = []
        self.broken: set[str] = set()

    def _note(self, question: str, *args: object) -> None:
        self.asked.append((question, *args))
        if question in self.broken:
            raise PermissionError("not\nallowed")

    def process_started_at(self, pid):
        self._note("process_started_at", pid)
        return super().process_started_at(pid)

    def process_alive(self, pid, started_at):
        self._note("process_alive", pid)
        return super().process_alive(pid, started_at)

    def group_gone(self, pgid):
        self._note("group_gone", pgid)
        return self.groups_gone.get(pgid, True)

    def group_has_tmpdir(self, pgid, tmpdir):
        self._note("group_has_tmpdir", pgid)
        return super().group_has_tmpdir(pgid, tmpdir)

    def restarted_since(self, at):
        self._note("restarted_since", at)
        return super().restarted_since(at)


@pytest.fixture
def processes() -> Processes:
    return Processes()


@pytest.fixture
def add_lease(db_path: Path) -> Callable[..., None]:
    """Add a task with a running attempt and its lease. Keywords replace columns of the lease."""

    def add(task_id: int = TASK, **columns: int | None) -> None:
        lease = {
            "attempt_id": task_id + 100,
            "task_id": task_id,
            "holder_pid": RUNNER,
            "holder_started_at": RUNNER_STARTED,
            "harness_pgid": GROUP,
            "harness_started_at": GROUP_STARTED,
            "expires_at": 0,
            "heartbeat_at": 0,
        } | columns
        with closing(db.connect(db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks (id, owner, class, template, spec_path, spec_sha256, label, "
                "state, created_at) VALUES (?, 'o', 'research', 'research', 'p', 'h', 'public', "
                "'running', 0)",
                (task_id,),
            )
            conn.execute(
                "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, "
                "state, started_at, evidence_dir) "
                "VALUES (?, ?, ?, 1, 'e', 'h', '1', 'running', ?, 'e')",
                (task_id + 100, f"u{task_id}", task_id, ATTEMPT_STARTED),
            )
            names, marks = ", ".join(lease), ", ".join("?" for _ in lease)
            conn.execute(f"INSERT INTO leases ({names}) VALUES ({marks})", [*lease.values()])

    return add


def state(folder: Path) -> dict[str, tuple]:
    """Every entry below the folder, the database included: mode, mtime, and bytes or target."""
    found = {}
    for path in [folder, *folder.rglob("*")]:
        status = path.lstat()
        content: object = None
        if stat.S_ISLNK(status.st_mode):
            content = os.readlink(path)
        elif stat.S_ISREG(status.st_mode):
            content = path.read_bytes()
        found[str(path)] = (status.st_mode, status.st_mtime_ns, content)
    return found


def refusal(check: Callable[[], None], folder: Path) -> str | None:
    """The message of the refusal, one line, or None. Nothing below ``folder`` may change."""
    before = state(folder)
    message = None
    try:
        assert check() is None
    except ResetRefused as error:
        message = str(error)
        assert message.isprintable()
    assert state(folder) == before
    return message


@pytest.fixture
def leases(home: Path, short_tmp: Path, processes: Processes) -> Callable[[], str | None]:
    """Run ``check_leases`` on what is in the home, and return the message of its refusal."""

    def run() -> str | None:
        rows, _ = read_snapshots(load(home))
        message = refusal(lambda: check_leases(rows, home, processes), short_tmp)
        assert processes.signals == []
        return message

    return run


@pytest.fixture
def without_rows(home: Path, short_tmp: Path, processes: Processes) -> Callable[..., str | None]:
    """Run ``check_tasks_without_rows`` on planned paths, and return the message of its refusal."""

    def run(*paths: str) -> str | None:
        (home / "config.yaml").touch()  # the home may have no database
        rows, _ = read_snapshots(load(home))
        message = refusal(lambda: check_tasks_without_rows(rows, paths, home, processes), short_tmp)
        assert processes.signals == []
        return message

    return run


@pytest.fixture
def containment(home: Path, short_tmp: Path) -> Callable[..., str | None]:
    """Run ``check_containment`` on planned paths, and return the message of its refusal."""

    def run(*paths: str, home: Path = home) -> str | None:
        config = load(home)
        return refusal(lambda: check_containment(config, paths), short_tmp)

    return run


@pytest.fixture
def outside(short_tmp: Path) -> Path:
    """A folder next to the home, with a file and a folder."""
    outside = short_tmp / "outside"
    (outside / "folder").mkdir(parents=True)
    (outside / "file").write_text("Fictitious.\n", encoding="utf-8")
    return outside


def write_pgid_file(home: Path, text: str, task_id: int = TASK) -> Path:
    path = home / f"tasks/{task_id}/run/harness.pgid"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    return path


# Leases: the runner


def test_no_leases_pass(leases, processes):
    assert leases() is None
    assert processes.asked == []


def test_a_live_runner_is_refused(leases, processes, add_lease):
    add_lease()
    processes.processes[RUNNER] = RUNNER_STARTED
    message = leases()
    assert f"task {TASK} " in message
    assert f"PID {RUNNER}" in message
    assert "is alive" in message


def test_a_lease_whose_runner_and_group_are_gone_passes(leases, processes, add_lease):
    add_lease()
    assert leases() is None
    assert ("process_alive", RUNNER) in processes.asked
    assert ("group_gone", GROUP) in processes.asked


def test_a_reused_runner_pid_does_not_block(leases, processes, add_lease):
    add_lease()
    processes.processes[RUNNER] = RUNNER_STARTED + 1
    assert leases() is None


@pytest.mark.parametrize("live", [1, 2, 3])
def test_the_one_live_lease_of_several_is_named(leases, processes, add_lease, live):
    for task_id in (1, 2, 3):
        add_lease(task_id, holder_pid=RUNNER + 10 * task_id, harness_pgid=GROUP + 10 * task_id)
    processes.processes[GROUP + 10 * live] = GROUP_STARTED
    message = leases()
    assert f"task {live} " in message
    assert str(GROUP + 10 * live) in message


# Leases: the harness group


def test_a_group_whose_leader_has_the_recorded_start_time_is_refused(leases, processes, add_lease):
    add_lease()
    processes.processes[GROUP] = GROUP_STARTED
    processes.booted_at = ATTEMPT_STARTED + 1  # doesn't matter with a leader
    message = leases()
    assert f"task {TASK} " in message
    assert f"process group {GROUP}" in message


def test_a_group_whose_leader_has_another_start_time_passes(leases, processes, add_lease):
    add_lease()
    processes.processes[GROUP] = GROUP_STARTED + 1
    processes.groups_gone[GROUP] = False
    assert leases() is None


def test_a_leader_without_a_recorded_start_time_is_refused(leases, processes, add_lease):
    add_lease(harness_started_at=None)
    processes.processes[GROUP] = GROUP_STARTED
    assert f"process group {GROUP}" in leases()


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("tmpdir", [None, "own", "other"])
def test_a_group_without_a_leader(leases, processes, add_lease, home, restarted, tmpdir):
    add_lease()
    processes.groups_gone[GROUP] = False
    processes.booted_at = ATTEMPT_STARTED + restarted
    if tmpdir:
        task_id = TASK if tmpdir == "own" else TASK + 1
        processes.tmpdirs[GROUP] = [home / f"tasks/{task_id}/work/tmp"]
    message = leases()
    if restarted and tmpdir != "own":
        assert message is None
    else:
        assert f"task {TASK} " in message
        assert f"process group {GROUP}" in message


@pytest.mark.parametrize("question", QUESTIONS)
def test_a_question_that_cannot_be_answered_blocks(leases, processes, add_lease, question):
    add_lease()
    processes.groups_gone[GROUP] = False
    processes.booted_at = ATTEMPT_STARTED + 1
    assert leases() is None  # and every question was asked
    assert {name for name, *_ in processes.asked} == set(QUESTIONS)
    processes.broken = {question}
    message = leases()
    assert "can't tell" in message
    assert f"task {TASK} " in message
    assert str(RUNNER if question == "process_alive" else GROUP) in message


def test_a_lease_without_its_attempt_is_refused(leases, processes, add_lease, db_path):
    add_lease()
    with closing(sqlite3.connect(db_path)) as conn, conn:  # enforces no foreign key
        conn.execute("DELETE FROM attempts")
    message = leases()
    assert "can't tell" in message
    assert f"task {TASK} " in message
    assert str(GROUP) in message


def test_a_group_that_was_seen_gone_is_not_looked_at(leases, processes, add_lease, home):
    add_lease(harness_gone_at=1)
    write_pgid_file(home, f"{GROUP} {GROUP_STARTED}")
    processes.processes[GROUP] = GROUP_STARTED
    assert leases() is None
    assert processes.asked == [("process_alive", RUNNER)]


def test_a_live_runner_is_refused_although_its_group_was_seen_gone(leases, processes, add_lease):
    add_lease(harness_gone_at=1)
    processes.processes[RUNNER] = RUNNER_STARTED
    assert f"PID {RUNNER}" in leases()


# Leases: the group from run/harness.pgid


def test_the_group_comes_from_the_file_if_the_lease_has_none(leases, processes, add_lease, home):
    add_lease(harness_pgid=None, harness_started_at=None)
    write_pgid_file(home, "7003 700")
    processes.processes[7003] = 700
    message = leases()
    assert f"task {TASK} " in message
    assert "process group 7003" in message
    processes.processes[7003] = 701
    assert leases() is None


def test_the_file_does_not_count_if_the_lease_has_a_group(leases, processes, add_lease, home):
    add_lease()
    write_pgid_file(home, "7003 700")
    processes.processes[7003] = 700
    assert leases() is None


def test_without_a_file_the_harness_never_started(leases, processes, add_lease):
    add_lease(harness_pgid=None, harness_started_at=None)
    assert leases() is None
    assert processes.asked == [("process_alive", RUNNER)]


@pytest.mark.parametrize("kind", ["empty", "text", "too-long", "not-utf-8", "link", "fifo"])
def test_a_file_that_names_no_group_blocks(leases, add_lease, home, no_hang, kind):
    add_lease(harness_pgid=None, harness_started_at=None)
    path = write_pgid_file(home, "")
    match kind:
        case "text":
            path.write_text("no group")
        case "too-long":
            path.write_text(f"{GROUP} {GROUP_STARTED}" + " " * 5000)
        case "not-utf-8":
            path.write_bytes(b"\xff")
        case "link":
            path.unlink()
            path.symlink_to(home / "nothing")
        case "fifo":
            path.unlink()
            os.mkfifo(path)
    message = leases()
    assert "can't tell" in message
    assert f"task {TASK} " in message


# Leases: the default process check


@pytest.mark.parametrize("reused", [False, True])
def test_by_default_the_real_processes_are_looked_at(home, short_tmp, add_lease, reused):
    """The test's own process stands for the runner."""
    add_lease(
        holder_pid=os.getpid(),
        holder_started_at=process_start_time(os.getpid()) + reused,
        harness_gone_at=1,
    )
    rows, _ = read_snapshots(load(home))
    message = refusal(lambda: check_leases(rows, home), short_tmp)
    if reused:
        assert message is None
    else:
        assert f"PID {os.getpid()}" in message


def test_by_default_the_own_group_is_not_gone(home, short_tmp, add_lease):
    """As if the harness itself had started the reset."""
    leader = os.getpgrp()
    try:
        started_at = process_start_time(leader)
    except OSError:  # it has ended
        started_at = 1
    add_lease(
        holder_pid=os.getpid(),
        holder_started_at=process_start_time(os.getpid()) + 1,
        harness_pgid=leader,
        harness_started_at=started_at,
    )
    with closing(db.connect(home / "evalwright.db")) as conn, conn:
        conn.execute("UPDATE attempts SET started_at = ?", (2**40,))  # later than any restart
    rows, _ = read_snapshots(load(home))
    message = refusal(lambda: check_leases(rows, home), short_tmp)
    assert f"process group {leader}" in message


# Task folders without a row


@pytest.fixture
def lost(home: Path, db_path: Path) -> Path:
    """The pgid file of task 7, in a home that has lost its database."""
    db_path.unlink()
    return write_pgid_file(home, f"{GROUP} {GROUP_STARTED}\n", 7)


def test_a_harness_without_a_lease_is_refused(lost, without_rows, processes):
    processes.processes[GROUP] = GROUP_STARTED
    message = without_rows("tasks/7")
    assert "task 7 " in message
    assert f"process group {GROUP}" in message
    assert processes.asked == [("process_started_at", GROUP)]


def test_without_a_row_a_leader_with_another_start_time_passes(lost, without_rows, processes, home):
    processes.processes[GROUP] = GROUP_STARTED + 1
    processes.tmpdirs[GROUP] = [home / "tasks/7/work/tmp"]  # doesn't matter with a leader
    assert without_rows("tasks/7") is None


@pytest.mark.parametrize("tmpdir", [None, 7, 8])
def test_without_a_row_a_group_without_a_leader_blocks_by_its_tmpdir(
    lost, without_rows, processes, home, tmpdir
):
    processes.groups_gone[GROUP] = False
    if tmpdir:
        processes.tmpdirs[GROUP] = [home / f"tasks/{tmpdir}/work/tmp"]
    message = without_rows("tasks/7")
    if tmpdir == 7:
        assert "task 7 " in message
        assert f"process group {GROUP}" in message
    else:
        assert message is None
    # Nothing about a restart.
    assert processes.asked == [("process_started_at", GROUP), ("group_has_tmpdir", GROUP)]


def test_without_a_row_a_group_that_is_gone_passes(lost, without_rows):
    assert without_rows("tasks/7") is None


@pytest.mark.parametrize("missing", ["run/harness.pgid", "run", ""])
def test_without_a_row_and_a_file_the_harness_never_started(
    lost, without_rows, processes, home, missing
):
    path = home / "tasks/7" / missing
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    assert without_rows("tasks/7") is None
    assert processes.asked == []


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"no group",
        b"7002",
        b"\xff",
        b"7002 600" + b" " * 5000,
        b"-7002 600",
        b"0 600",
        b"1 600",
        b"2147483648 600",
    ],
    ids=["empty", "text", "one", "not-ascii", "too-long", "negative", "zero", "init", "too-big"],
)
def test_without_a_row_a_file_that_names_no_group_passes(lost, without_rows, processes, content):
    lost.write_bytes(content)
    processes.processes = dict.fromkeys((-GROUP, 0, 1, GROUP, 2**31), GROUP_STARTED)
    assert without_rows("tasks/7") is None
    assert processes.asked == []


@pytest.mark.parametrize("kind", ["link", "dangling", "fifo", "folder", "run-is-a-file"])
def test_without_a_row_a_file_that_cannot_be_read_blocks(
    lost, without_rows, processes, no_hang, kind
):
    target = lost.rename(lost.with_name("target"))
    match kind:
        case "link":
            lost.symlink_to(target)
        case "dangling":
            lost.symlink_to(lost.with_name("nothing"))
        case "fifo":
            os.mkfifo(lost)
        case "folder":
            lost.mkdir()
        case "run-is-a-file":
            shutil.rmtree(lost.parent)
            lost.parent.touch()
    message = without_rows("tasks/7")
    assert "can't tell" in message
    assert "task 7 " in message
    assert str(lost) in message
    assert processes.asked == []


@pytest.mark.parametrize("question", ["process_started_at", "group_has_tmpdir"])
def test_without_a_row_a_question_that_cannot_be_answered_blocks(
    lost, without_rows, processes, question
):
    processes.broken = {question}
    message = without_rows("tasks/7")
    assert "can't tell" in message
    assert "task 7 " in message
    assert f"process group {GROUP}" in message


def test_nothing_is_asked_about_a_task_with_a_row(home, without_rows, processes, add_lease):
    add_lease(7)
    write_pgid_file(home, f"{GROUP} {GROUP_STARTED}", 7)
    processes.processes[GROUP] = GROUP_STARTED
    assert without_rows("tasks/7") is None
    assert processes.asked == []


def test_only_planned_folders_with_a_task_id_are_looked_at(lost, without_rows, processes, home):
    processes.processes[GROUP] = GROUP_STARTED
    names = ("007", "old", "0", "-7", "+7", "7 ", "7\n", "\N{ARABIC-INDIC DIGIT SEVEN}")
    for name in names:
        shutil.copytree(home / "tasks/7", home / "tasks" / name)
    for folder in ("evidence", "evals"):
        shutil.copytree(home / "tasks/7", home / folder / "7")
    planned = [f"tasks/{name}" for name in names]
    assert without_rows(*planned, "evidence/7", "evals/7", "config.yaml") is None
    assert processes.asked == []


@pytest.mark.parametrize("kind", ["link", "file"])
def test_an_entry_that_is_no_real_folder_is_not_looked_at(
    lost, without_rows, processes, home, short_tmp, kind
):
    processes.processes[GROUP] = GROUP_STARTED
    (home / "tasks/7").rename(short_tmp / "target")
    if kind == "link":
        (home / "tasks/7").symlink_to(short_tmp / "target")
    else:
        (home / "tasks/7").touch()
    assert without_rows("tasks/7") is None
    assert processes.asked == []


def test_the_one_live_harness_of_two_folders_is_named(lost, without_rows, processes, home):
    write_pgid_file(home, f"{GROUP + 1} {GROUP_STARTED}", 12)
    processes.processes[GROUP + 1] = GROUP_STARTED
    message = without_rows("tasks/7", "tasks/12")
    assert "task 12 " in message
    assert f"process group {GROUP + 1}" in message


@pytest.mark.parametrize("reused", [False, True])
def test_without_a_row_the_real_processes_are_looked_at_by_default(lost, home, short_tmp, reused):
    """The test's own process stands for the leader."""
    lost.write_text(f"{os.getpid()} {process_start_time(os.getpid()) + reused}")
    (home / "config.yaml").touch()
    rows, _ = read_snapshots(load(home))
    message = refusal(lambda: check_tasks_without_rows(rows, ["tasks/7"], home), short_tmp)
    if reused:
        assert message is None
    else:
        assert f"process group {os.getpid()}" in message


# Containment: the database


def test_a_home_with_everything_inside_passes(containment):
    assert containment() is None
    assert containment("tasks/1", "evidence/attempt-1", "evals/9", "config.yaml") is None


def test_a_home_behind_a_link_passes(containment, home, short_tmp):
    link = short_tmp / "link"
    link.symlink_to(home)
    assert containment("tasks/1", "keys/user.key", home=link) is None
    # Each of the two spelled in the other way.
    (home / "config.yaml").write_text(f"db: {link}/evalwright.db\n")
    assert containment("tasks/1") is None
    (home / "config.yaml").write_text(f"db: {home}/evalwright.db\n")
    assert containment("tasks/1", home=link) is None


def test_a_relative_home_passes(containment, home, monkeypatch):
    monkeypatch.chdir(home)
    assert containment("tasks/1", home=Path()) is None
    assert containment("", home=Path()) is not None


@pytest.mark.parametrize("name", ["store/my.db", "missing/my.db"])
def test_a_configured_database_inside_passes(containment, home, name):
    (home / "store").mkdir()
    (home / "store/my.db").touch()
    (home / "config.yaml").write_text(f"db: {home / name}\n")
    assert containment("tasks/1") is None


@pytest.mark.parametrize("kind", ["direct", "missing", "link", "dangling", "folder-link", "dots"])
def test_a_configured_database_outside_is_refused(containment, home, outside, kind):
    path = home / "my.db"
    match kind:
        case "direct":
            path = outside / "file"
        case "missing":
            path = outside / "nothing"
        case "link":
            path.symlink_to(outside / "file")
        case "dangling":
            path.symlink_to(outside / "nothing")
        case "folder-link":
            (home / "store").symlink_to(outside)
            path = home / "store/file"
        case "dots":
            path = home / "../outside/file"
    (home / "config.yaml").write_text(f"db: {path}\n")
    message = containment("tasks/1")
    assert f"{path} is really outside" in message


def test_the_default_database_is_refused_if_it_is_a_link_to_outside(containment, home, outside):
    path = home / "evalwright.db"
    path.rename(outside / "real.db")
    path.symlink_to(outside / "real.db")
    assert str(path) in containment()


def test_a_path_that_cannot_be_resolved_is_refused(containment, home):
    (home / "loop").symlink_to(home / "loop")
    assert str(home / "loop") in containment("loop/1")
    (home / "config.yaml").write_text(f"db: {home}/loop\n")
    assert str(home / "loop") in containment()


# Containment: the planned paths


def test_a_folder_that_is_a_link_to_outside_is_refused(containment, home, outside):
    (home / "evals").symlink_to(outside)
    assert containment("tasks/1") is None
    message = containment("tasks/1", "evals/folder", "evidence/attempt-1")
    assert str(home / "evals/folder") in message


def test_a_folder_that_is_a_link_to_inside_passes(containment, home):
    (home / "evals").symlink_to(home / "tasks")
    assert containment("evals/1") is None


@pytest.mark.parametrize(
    "path", ["../outside/file", "tasks/../../outside/file", "..", "tasks/..", "tasks/../..", "."]
)
def test_a_path_that_leaves_the_home_or_is_the_home_is_refused(containment, home, outside, path):
    assert str(home / path) in containment("tasks/1", path)


def test_an_absolute_path_outside_is_refused(containment, outside):
    assert str(outside / "file") in containment(str(outside / "file"))


def test_dots_that_stay_in_the_home_pass(containment):
    assert containment("tasks/../evidence/attempt-1", "tasks/1/..") is None


def test_a_sibling_whose_name_starts_with_that_of_the_home_is_refused(containment, home):
    sibling = home.with_name(f"{home.name}-other")
    (sibling / "tasks").mkdir(parents=True)
    (sibling / "my.db").touch()
    assert f"{sibling.name}/tasks" in containment(f"../{sibling.name}/tasks")
    (home / "config.yaml").write_text(f"db: {sibling}/my.db\n")
    assert str(sibling / "my.db") in containment()


@pytest.mark.parametrize("target", ["file", "folder", "nothing"])
def test_a_planned_entry_that_is_a_link_passes(containment, home, outside, target):
    paths = ("tasks/old", "evidence/uid", "config.local.yaml")
    for path in paths[:2]:
        (home / path).symlink_to(outside / target)
    assert containment(*paths) is None


def test_a_link_inside_a_planned_folder_passes(containment, home, outside):
    (home / "tasks/1/artifacts/file").symlink_to(outside / "file")
    (home / "tasks/1/artifacts/folder").symlink_to(outside / "folder")
    assert containment("tasks/1") is None


def test_a_refusal_is_one_line_whatever_the_path(containment):
    assert r"a\nb" in containment("../a\nb")
