"""The sweep: what it reads, what it deletes, and what it writes down before."""

import errno
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from pathlib import Path

import pytest
from open_files import open_files

from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.types import TERMINAL_STATES, TaskLabel, TaskState
from evalwright.retention import sweep as sweep_module
from evalwright.retention.plan import Deletion, Snapshot, TaskFolders
from evalwright.retention.remove import remove_entry, size_of
from evalwright.retention.sweep import Sweep, SweepResult, Swept, read_snapshot
from evalwright.store import db
from evalwright.store.repo import SqliteStore, append_audit, apply_transition, transaction

DAY = 86_400
NOW = 1_000 * DAY + 17
GB = 2**30
TOO_LARGE = (
    "evalwright: over total_cap_gb: nothing is deleted for that: unpin, decide or cancel tasks\n"
)
MARKER = "marker-from-a-task"
WAIT_S = 30

ACTIVE = [state for state in TaskState if state not in TERMINAL_STATES]
TASK_FILES = ("spec.md", "artifacts/plan.md", "work/files/a.txt", "run/x", "source.git/x")

# A sweep that is killed when it wants to remove a path after ``survives`` others. The child ends
# itself if it hangs, so that a test fails and doesn't wait for ever.
KILLED_CHILD = """
import os, signal, sys
from pathlib import Path
from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.retention import sweep
from evalwright.store import db
signal.alarm(60)
home, now, survives = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
real, calls = sweep.remove_entry, 0
def remove_entry(*args):
    global calls
    if calls == survives:
        os.kill(os.getpid(), signal.SIGKILL)
    calls += 1
    real(*args)
sweep.remove_entry = remove_entry
config = load(home)
sweep.Sweep(config, FakeClock(now)).run(db.connect(config.db_path()))
"""


class Home:
    """A home with its database, and a sweep on it whose time is ``clock``."""

    def __init__(self, path: Path, conn: sqlite3.Connection) -> None:
        self.path = path
        self.conn = conn
        self.clock = FakeClock(NOW)
        self.config = load(path)
        self.sweep = Sweep(self.config, self.clock)

    def connect(self) -> sqlite3.Connection:
        return db.connect(self.config.db_path())

    def run(self) -> SweepResult:
        return self.sweep.run(self.conn)

    def add(
        self,
        *,
        days: int = 31,
        label: TaskLabel = TaskLabel.WORK_CONFIDENTIAL,
        state: TaskState = TaskState.FAILED,
        attempts: int = 2,
        folder: bool = True,
    ) -> int:
        """A task that finished ``days`` ago, with an evidence folder for each attempt."""
        task_id = SqliteStore(self.conn, self.clock).insert_task(
            owner="user",
            class_="research",
            template="research",
            spec_path="spec.md",
            spec_sha256="ab" * 32,
            label=label,
        )
        finished_at = NOW - days * DAY if state in TERMINAL_STATES else None
        self.set(task_id, state=state, finished_at=finished_at)
        for n in range(1, attempts + 1):
            add_attempt(self.conn, task_id, n, uid(task_id, n))
            write(self.path / "evidence" / uid(task_id, n) / "run.json")
        if folder:
            for name in TASK_FILES:
                write(self.path / "tasks" / str(task_id) / name)
        return task_id

    def add_to_cache(self, name: str, mtime: int) -> Path:
        """An entry of ``cache/``, a folder with a file in it."""
        entry = self.path / "cache" / name
        write(entry / "x")
        os.utime(entry, (mtime, mtime))
        return entry

    def set(self, task_id: int, **columns: object) -> None:
        with closing(self.connect()) as conn, transaction(conn):
            names = ", ".join(f"{name} = ?" for name in columns)
            conn.execute(f"UPDATE tasks SET {names} WHERE id = ?", (*columns.values(), task_id))

    def add_lease(self, task_id: int) -> None:
        with closing(self.connect()) as conn, transaction(conn):
            conn.execute(
                "INSERT INTO leases (attempt_id, task_id, holder_pid, holder_started_at, "
                "expires_at, heartbeat_at) SELECT id, task_id, 1, 0, 0, 0 FROM attempts "
                "WHERE task_id = ? AND n = 1",
                (task_id,),
            )

    def reopen(self, task_id: int) -> None:
        """As a decision that fails verification does."""
        with closing(self.connect()) as conn, transaction(conn):
            apply_transition(
                conn,
                at=NOW,
                task_id=task_id,
                expected=TaskState.DONE,
                new=TaskState.WAITING_GATE,
                actor="core",
                action="gate_tampered",
                meta={},
            )

    def purged_at(self, task_id: int) -> int | None:
        (at,) = self.conn.execute("SELECT purged_at FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return at

    def deleted(self) -> list[tuple[int, int | None, str, dict]]:
        """Every ``deleted`` audit row, as (at, task_id, actor, meta)."""
        rows = self.conn.execute(
            "SELECT at, task_id, actor, meta FROM audit WHERE action = 'deleted' ORDER BY seq"
        )
        return [(*row[:3], json.loads(row[3])) for row in rows]

    def kinds(self) -> list[tuple[int | None, str]]:
        return [(task_id, meta["kind"]) for _, task_id, _, meta in self.deleted()]

    def files(self) -> dict[str, tuple[int, str | None]]:
        """Everything in ``tasks/`` and ``evidence/``."""
        return {
            f"{top}/{path}": entry
            for top in ("tasks", "evidence")
            for path, entry in tree(self.path / top).items()
        }

    def rows(self) -> list[str]:
        """The whole database."""
        return list(self.conn.iterdump())

    def left(self, folder: str) -> list[str]:
        return sorted(os.listdir(self.path / folder))


def tree(folder: Path) -> dict[str, tuple[int, str | None]]:
    """Everything in a folder, with its mode and its content."""
    return {
        str(path.relative_to(folder)): (
            path.lstat().st_mode,
            path.read_text() if path.is_file() else None,
        )
        for path in folder.rglob("*")
    }


def uid(task_id: int, n: int) -> str:
    return f"uid-{task_id}-{n}"


def write(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"content of {path.name}\n" * 100)


def add_attempt(conn: sqlite3.Connection, task_id: int, n: int, name: str) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) VALUES (?, ?, ?, 'fake', 'fake', '1.0.0', 'ok', 0, 'e')",
            (name, task_id, n),
        )


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Home]:
    path = tmp_path / "home"
    for name in ("tasks", "evidence"):
        (path / name).mkdir(parents=True)
    with closing(db.connect(path / "evalwright.db")) as conn:
        db.migrate(conn)
        yield Home(path, conn)


def before_the_transaction(monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]) -> None:
    """Call ``change`` once, when the plan is made and its first path is about to be measured."""
    pending = [change]

    def measure(parent: int, name: str) -> int:
        if pending:
            pending.pop()()
        return size_of(parent, name)

    monkeypatch.setattr(sweep_module, "size_of", measure)


def before_the_deletion(monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]) -> None:
    """Call ``change`` when a deletion is written down, and nothing of it has been removed."""

    def append(*args: object, **values: object) -> None:
        append_audit(*args, **values)
        change()

    monkeypatch.setattr(sweep_module, "append_audit", append)


def set_sizes(monkeypatch: pytest.MonkeyPatch, **sizes: int) -> None:
    """Let ``size_of`` give these numbers of GB by name, and 0 for any other name."""
    monkeypatch.setattr(sweep_module, "size_of", lambda parent, name: sizes.get(name, 0) * GB)


def refuse(monkeypatch: pytest.MonkeyPatch, refused: str, code: int) -> None:
    """Let ``remove_entry`` fail for this name."""

    def remove(parent: int, name: str) -> None:
        if name == refused:
            raise OSError(code, MARKER, MARKER)
        remove_entry(parent, name)

    monkeypatch.setattr(sweep_module, "remove_entry", remove)


# read_snapshot


def test_the_snapshot_has_every_task_with_what_is_left_of_its_folders(home):
    first = home.add()
    second = home.add(state=TaskState.RUNNING, label=TaskLabel.PUBLIC, folder=False)
    home.add_lease(second)
    third = home.add(state=TaskState.DONE, label=TaskLabel.PRIVATE, attempts=0, folder=False)
    home.set(third, pinned=1, purged_at=NOW - 5)
    (home.path / "evidence" / uid(second, 1)).rename(home.path / "evidence/of-no-attempt")
    write(home.path / "tasks/99/spec.md")
    write(home.path / f"tasks/0{second}/spec.md")

    assert read_snapshot(home.conn, home.path) == Snapshot(
        tasks=(
            TaskFolders(
                id=first,
                label=TaskLabel.WORK_CONFIDENTIAL,
                state=TaskState.FAILED,
                pinned=False,
                has_lease=False,
                finished_at=NOW - 31 * DAY,
                purged_at=None,
                entries=frozenset({"spec.md", "artifacts", "work", "run", "source.git"}),
                folder=True,
                evidence=(uid(first, 1), uid(first, 2)),
            ),
            TaskFolders(
                id=second,
                label=TaskLabel.PUBLIC,
                state=TaskState.RUNNING,
                pinned=False,
                has_lease=True,
                finished_at=None,
                purged_at=None,
                entries=frozenset(),
                folder=False,
                evidence=(uid(second, 2),),
            ),
            TaskFolders(
                id=third,
                label=TaskLabel.PRIVATE,
                state=TaskState.DONE,
                pinned=True,
                has_lease=False,
                finished_at=NOW - 31 * DAY,
                purged_at=NOW - 5,
                entries=frozenset(),
                folder=False,
                evidence=(),
            ),
        ),
        leases=True,
    )


def test_the_snapshot_has_every_entry_of_the_cache(home, tmp_path):
    folder = home.add_to_cache("folder", NOW - 5)
    link = home.path / "cache/link"
    link.symlink_to(tmp_path)
    os.utime(link, (NOW - 7, NOW - 7), follow_symlinks=False)
    (home.path / "cache/empty").touch()
    os.utime(home.path / "cache/empty", ns=(0, NOW * 10**9 + 999_999_999))

    snapshot = read_snapshot(home.conn, home.path)

    parent = home.path / "cache"
    assert sorted(snapshot.cache) == [
        ("empty", NOW, 0),
        ("folder", NOW - 5, size_of(parent, folder.name)),
        ("link", NOW - 7, size_of(parent, link.name)),
    ]
    assert not snapshot.leases


def test_a_cache_entry_that_vanishes_meanwhile_is_left_out(home, monkeypatch):
    for name in ("vanishes", "stays"):
        home.add_to_cache(name, NOW)

    def measure(parent: int, name: str) -> int:
        if name == "vanishes":
            shutil.rmtree(home.path / "cache" / name)
        return size_of(parent, name)

    monkeypatch.setattr(sweep_module, "size_of", measure)
    assert [name for name, *_ in read_snapshot(home.conn, home.path).cache] == ["stays"]


def test_missing_folders_are_empty(home):
    home.add(attempts=0, folder=False)
    (home.path / "tasks").rmdir()
    (home.path / "evidence").rmdir()
    assert not (home.path / "cache").exists()

    snapshot = read_snapshot(home.conn, home.path)
    (task,) = snapshot.tasks
    assert (task.folder, task.entries, task.evidence) == (False, frozenset(), ())
    assert snapshot.cache == ()
    assert home.run() == SweepResult(swept=())


def test_a_missing_home_is_empty(home, tmp_path, monkeypatch):
    home.add()
    home.path.rename(tmp_path / "moved")
    monkeypatch.chdir(tmp_path / "moved")  # so that names looked up from here would be found

    (task,) = read_snapshot(home.conn, home.path).tasks
    assert (task.folder, task.entries, task.evidence) == (False, frozenset(), ())
    assert home.sweep.planned(home.conn) == SweepResult(swept=())
    assert home.run() == SweepResult(swept=())


@pytest.mark.parametrize("name", ["tasks", "evidence", "cache"])
@pytest.mark.parametrize("kind", ["link", "file"])
def test_a_top_folder_that_is_no_real_folder_stops_the_sweep(home, name, kind):
    home.add()
    home.add_to_cache("x", NOW)
    folder, moved = home.path / name, home.path / "moved"
    folder.rename(moved)
    if kind == "link":
        folder.symlink_to(moved)
    else:
        folder.touch()
    before = home.rows(), tree(home.path / "tasks"), tree(home.path / "evidence"), tree(moved)

    for call in (lambda: read_snapshot(home.conn, home.path), home.run):
        with pytest.raises(OSError):
            call()
        assert not home.conn.in_transaction
    after = home.rows(), tree(home.path / "tasks"), tree(home.path / "evidence"), tree(moved)
    assert after == before


@pytest.mark.parametrize("kind", ["unreadable", "link", "file"])
def test_a_task_folder_that_cannot_be_read_has_no_entries(home, kind):
    task_id = home.add(attempts=0)
    folder = home.path / "tasks" / str(task_id)
    if kind == "unreadable":
        folder.chmod(0o000)
    else:
        folder.rename(home.path / "moved")
        if kind == "link":
            folder.symlink_to(home.path / "moved")
        else:
            folder.touch()
    try:
        (task,) = read_snapshot(home.conn, home.path).tasks
    finally:
        folder.chmod(0o700)
    assert (task.folder, task.entries) == (True, frozenset())


def test_the_rows_are_all_of_the_same_moment(home):
    task_id = home.add(attempts=1)
    write(home.path / "evidence/late/run.json")
    added = []

    def add_during_the_reading(statement: str) -> None:
        if "FROM attempts" in statement and not added:
            with closing(home.connect()) as other:
                add_attempt(other, task_id, 2, "late")
            added.append(True)

    home.conn.set_trace_callback(add_during_the_reading)
    (task,) = read_snapshot(home.conn, home.path).tasks
    home.conn.set_trace_callback(None)

    assert added
    assert task.evidence == (uid(task_id, 1),)
    (task,) = read_snapshot(home.conn, home.path).tasks
    assert set(task.evidence) == {uid(task_id, 1), "late"}


# run and planned


def test_a_purge_removes_the_folders_and_keeps_the_rows(home):
    task_id = home.add()
    paths = (f"evidence/{uid(task_id, 1)}", f"evidence/{uid(task_id, 2)}", f"tasks/{task_id}")
    sizes = tuple(size_of((home.path / path).parent, Path(path).name) for path in paths)
    assert min(sizes) > 0

    deletion = Deletion("purge", task_id, paths, NOW - DAY)
    assert home.run() == SweepResult((Swept(deletion, sizes, (False,) * 3),))

    assert home.files() == {}
    assert home.purged_at(task_id) == NOW
    assert home.deleted() == [(NOW, task_id, "sweep", {"kind": "purge", "bytes": sum(sizes)})]
    assert home.conn.execute("SELECT count(*) FROM attempts").fetchone() == (2,)

    before = home.rows()
    home.clock.advance(DAY)
    assert home.run() == SweepResult(swept=())
    assert home.rows() == before


def test_a_workspace_goes_without_the_rest(home):
    task_id = home.add(days=4)
    parent = home.path / "tasks" / str(task_id)
    size = sum(size_of(parent, name) for name in ("run", "source.git", "work"))

    (swept,) = home.run().swept

    assert (swept.deletion.kind, sum(swept.sizes)) == ("workspace", size)
    assert home.left(f"tasks/{task_id}") == ["artifacts", "spec.md"]
    assert len(home.left("evidence")) == 2
    assert home.purged_at(task_id) is None
    assert home.deleted() == [(NOW, task_id, "sweep", {"kind": "workspace", "bytes": size})]


@pytest.mark.parametrize("purged_at", [None, NOW - DAY])
@pytest.mark.parametrize("keep", ["pinned", "lease", *ACTIVE])
def test_a_pinned_or_active_task_is_left_alone(home, keep, purged_at):
    task_id = home.add()
    home.set(task_id, purged_at=purged_at)
    if keep == "pinned":
        home.set(task_id, pinned=1)
    elif keep == "lease":
        home.add_lease(task_id)
    else:
        home.set(task_id, state=keep)
    before = home.files(), home.rows()

    assert home.sweep.planned(home.conn) == SweepResult(swept=())
    assert home.run() == SweepResult(swept=())
    assert (home.files(), home.rows()) == before


def test_planned_is_what_run_does_and_changes_nothing(home):
    home.add()
    home.add(days=4)
    home.add(days=4, state=TaskState.DONE, label=TaskLabel.PUBLIC)
    home.add(days=1)
    home.set(home.add(), purged_at=NOW - DAY)
    before = home.files(), home.rows()

    planned = home.sweep.planned(home.conn)

    kinds = [swept.deletion.kind for swept in planned.swept]
    assert kinds == ["purge", "workspace", "workspace", "purge"]
    assert all(min(swept.sizes) > 0 for swept in planned.swept)
    assert (home.files(), home.rows()) == before
    assert home.run() == planned


@pytest.mark.parametrize("change", ["pin", "lease", "reopen"])
@pytest.mark.parametrize("days", [4, 31])
@pytest.mark.parametrize("begun", [False, True])
def test_a_task_that_changes_after_the_plan_keeps_everything(
    home, monkeypatch, change, days, begun
):
    # The task has no decision. ``test_sweep_decisions.py`` has the cases of that check.
    monkeypatch.setattr(sweep_module, "decision_status", lambda *args, home: "decided")
    task_id = home.add(state=TaskState.DONE, days=days)
    other = home.add()
    if begun:
        home.set(task_id, purged_at=NOW - DAY)
    before = home.files()
    changes = {
        "pin": lambda: home.set(task_id, pinned=1),
        "lease": lambda: home.add_lease(task_id),
        "reopen": lambda: home.reopen(task_id),
    }
    before_the_transaction(monkeypatch, changes[change])

    result = home.run()

    assert [swept.deletion.task_id for swept in result.swept] == [other]
    assert home.kinds() == [(other, "purge")]
    of_other = {f"tasks/{other}", f"evidence/{uid(other, 1)}", f"evidence/{uid(other, 2)}"}
    assert home.files() == {
        path: entry
        for path, entry in before.items()
        if "/".join(path.split("/")[:2]) not in of_other
    }
    assert home.purged_at(task_id) == (NOW - DAY if begun else None)


@pytest.mark.parametrize(
    ("label", "changed", "then"),
    [
        (TaskLabel.WORK_CONFIDENTIAL, TaskLabel.PRIVATE, "purge"),
        (TaskLabel.PRIVATE, TaskLabel.WORK_CONFIDENTIAL, "workspace"),
    ],
)
def test_a_deletion_whose_kind_changes_waits_for_the_next_sweep(
    home, monkeypatch, label, changed, then
):
    task_id = home.add(days=10, label=label)
    before = home.files()
    before_the_transaction(monkeypatch, lambda: home.set(task_id, label=changed))

    assert home.run() == SweepResult(swept=())
    assert home.files() == before
    assert (home.deleted(), home.purged_at(task_id)) == ([], None)

    home.run()
    assert home.kinds() == [(task_id, then)]


def test_a_task_whose_row_is_gone_is_skipped(home, monkeypatch):
    task_id = home.add(attempts=0)

    def delete_the_row() -> None:
        with closing(home.connect()) as conn, transaction(conn):
            conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))

    before_the_transaction(monkeypatch, delete_the_row)
    assert home.run() == SweepResult(swept=())
    assert home.left("tasks") == [str(task_id)]
    assert home.deleted() == []


def test_a_clock_that_is_set_during_a_sweep_makes_nothing_else_due(home, monkeypatch):
    first, second = home.add(days=4), home.add(days=4)
    before_the_transaction(monkeypatch, lambda: home.clock.advance(1000 * DAY))

    home.run()

    assert home.kinds() == [(first, "workspace"), (second, "workspace")]
    assert [at for at, *_ in home.deleted()] == [NOW, NOW]


@pytest.mark.parametrize("survives", [0, 1])
def test_the_next_sweep_finishes_what_a_killed_one_left(home, survives):
    task_id = home.add()
    child = subprocess.run(
        [sys.executable, "-c", KILLED_CHILD, str(home.path), str(NOW), str(survives)]
    )
    assert child.returncode == -signal.SIGKILL
    assert len(home.left("evidence")) == 2 - survives
    assert home.left("tasks") == [str(task_id)]
    assert (home.purged_at(task_id), home.kinds()) == (NOW, [(task_id, "purge")])
    before = home.rows()

    home.clock.advance(DAY)
    (swept,) = home.run().swept

    assert (swept.deletion.kind, swept.deletion.due_at) == ("purge", NOW)
    assert len(swept.deletion.paths) == 3 - survives
    assert home.files() == {}
    assert home.rows() == before  # no second row, and ``purged_at`` as it was


# The cache and the total. By default the cache may have 10 GB, and everything together 20 GB.


def test_a_cache_over_its_limit_loses_its_oldest_entries(home, tmp_path, monkeypatch, capsys):
    outside = tmp_path / "outside"
    write(outside / "a.txt")
    kept = tree(outside)
    home.add_to_cache("new", NOW - 1)
    home.add_to_cache("middle", NOW - 2)
    home.add_to_cache("old", NOW - 3)
    link = home.path / "cache/link"
    link.symlink_to(outside)
    os.utime(link, (NOW - 4, NOW - 4), follow_symlinks=False)
    set_sizes(monkeypatch, link=1, old=5, middle=5, new=5)

    planned = home.sweep.planned(home.conn)
    assert (home.left("cache"), home.deleted()) == (["link", "middle", "new", "old"], [])
    assert home.run() == planned

    assert planned.swept == (
        Swept(Deletion("cache", None, ("cache/link",), NOW - 4), (GB,), (False,)),
        Swept(Deletion("cache", None, ("cache/old",), NOW - 3), (5 * GB,), (False,)),
    )
    assert home.left("cache") == ["middle", "new"]  # exactly at the limit
    assert tree(outside) == kept
    assert home.deleted() == [
        (NOW, None, "sweep", {"kind": "cache", "bytes": GB}),
        (NOW, None, "sweep", {"kind": "cache", "bytes": 5 * GB}),
    ]
    before = home.rows()
    assert home.run() == SweepResult(swept=())
    assert home.rows() == before
    assert capsys.readouterr().err == ""


def test_the_folder_of_the_cache_stays(home, monkeypatch):
    home.add_to_cache("only", NOW)
    set_sizes(monkeypatch, only=11)

    home.run()

    assert home.left("cache") == []


def test_with_a_lease_anywhere_the_cache_loses_nothing(home, monkeypatch):
    home.add_lease(home.add(state=TaskState.RUNNING))
    due = home.add()
    home.add_to_cache("x", 0)
    set_sizes(monkeypatch, x=11)

    home.run()

    assert home.left("cache") == ["x"]
    assert home.kinds() == [(due, "purge")]


@pytest.mark.parametrize(
    ("call", "gone"),
    [(1, []), (4, []), (5, ["a"])],
    ids=["during the snapshot", "after the plan", "after the first entry"],
)
def test_a_lease_that_is_added_after_the_plan_keeps_the_cache(home, monkeypatch, call, gone):
    task_id = home.add(state=TaskState.RUNNING)
    for name in ("a", "b", "c"):  # the plan has a and b
        home.add_to_cache(name, 0)
    calls = []

    def measure(parent: int, name: str) -> int:
        calls.append(name)
        if len(calls) == call:
            home.add_lease(task_id)
        return 6 * GB if name in ("a", "b", "c") else 0

    monkeypatch.setattr(sweep_module, "size_of", measure)
    result = home.run()

    assert sorted(calls[:3]) == ["a", "b", "c"]
    assert calls[3:5] == ["a", "b"]
    assert [swept.deletion.paths for swept in result.swept] == [(f"cache/{name}",) for name in gone]
    assert home.left("cache") == [name for name in ("a", "b", "c") if name not in gone]
    assert home.kinds() == [(None, "cache")] * len(gone)


def test_a_step_of_the_clock_holds_the_cache_too(home, monkeypatch):
    with transaction(home.conn):
        at = NOW - 15 * DAY
        append_audit(home.conn, at=at, task_id=None, actor="user", action="pinned", meta={})
    home.add_to_cache("x", 0)
    set_sizes(monkeypatch, x=11)
    until = NOW + 20 * 3_600

    planned = home.sweep.planned(home.conn)
    assert ([swept.deletion.kind for swept in planned.swept], planned.held_until) == (
        ["cache"],
        until,
    )
    assert home.run() == SweepResult(swept=(), held_until=until)
    assert (home.left("cache"), home.deleted()) == (["x"], [])

    home.clock.advance(20 * 3_600)
    home.run()
    assert home.left("cache") == []


def test_a_cache_entry_that_fails_stops_nothing_else(home, monkeypatch, capsys):
    for name in (MARKER, "x"):
        home.add_to_cache(name, 0)
    set_sizes(monkeypatch, **{MARKER: 11, "x": 11})
    calls = []

    def remove(parent: int, name: str) -> None:
        calls.append(name)
        if len(calls) == 1:
            raise OSError(errno.EIO, MARKER, MARKER)
        remove_entry(parent, name)

    monkeypatch.setattr(sweep_module, "remove_entry", remove)

    result = home.run()

    assert [swept.failed for swept in result.swept] == [(True,), (False,)]
    assert home.left("cache") == calls[:1]
    assert capsys.readouterr().err == "evalwright: cache failed: EIO: will try again\n"


@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError(errno.EIO, "", MARKER)])
def test_the_next_sweep_ends_the_removal_of_a_cache_entry(home, monkeypatch, error):
    """The removal ends halfway, once like a daemon that dies and once at a file that can't go."""
    for name, mtime in (("old", 1), ("new", 2)):
        home.add_to_cache(name, mtime)
    cache = home.path / "cache"

    def remove(parent: int, name: str) -> None:
        write(cache / name / "y")  # what is half deleted has a new mtime
        raise error

    with monkeypatch.context() as patch:
        set_sizes(patch, old=6, new=6)
        patch.setattr(sweep_module, "remove_entry", remove)
        with suppress(KeyboardInterrupt):
            home.run()
    assert not (cache / "old").exists()  # nobody finds half of it
    assert len(home.left("cache")) == 2

    home.run()  # by now the cache is far below its limit

    assert home.left("cache") == ["new"]


@pytest.mark.parametrize(("tasks", "lines"), [(8, 0), (9, 1)])
def test_over_the_total_there_is_a_line_and_nothing_is_deleted(
    home, monkeypatch, capsys, tasks, lines
):
    home.add(days=1)
    home.set(home.add(), pinned=1)
    home.add(state=TaskState.WAITING_GATE)
    home.add_lease(home.add(state=TaskState.RUNNING))
    home.add_to_cache("x", 0)
    set_sizes(monkeypatch, tasks=tasks, evidence=8, cache=4, x=4)
    before = home.files(), home.rows()

    assert home.sweep.planned(home.conn) == SweepResult(swept=())
    assert capsys.readouterr().err == ""
    for _ in range(2):
        assert home.run() == SweepResult(swept=())
        assert capsys.readouterr().err == TOO_LARGE * lines

    assert (home.files(), home.rows()) == before
    assert home.left("cache") == ["x"]


@pytest.mark.parametrize("name", ["tasks", "evidence", "cache"])
def test_the_total_is_measured_after_the_deletions(home, monkeypatch, capsys, name):
    due, stays = home.add(attempts=1), home.add(days=1, attempts=1)
    for entry in ("old", "stays"):
        home.add_to_cache(entry, 0)
    gone = {"tasks": str(due), "evidence": uid(due, 1), "cache": "old"}[name]

    def measure(parent: int, measured: str) -> int:
        if measured == name:
            return (21 if gone in home.left(name) else 20) * GB
        return 11 * GB if measured == "old" else 0

    monkeypatch.setattr(sweep_module, "size_of", measure)
    home.run()

    assert (home.left("tasks"), home.left("cache")) == ([str(stays)], ["stays"])
    assert capsys.readouterr().err == ""


def test_a_held_sweep_warns_of_the_total_too(home, monkeypatch, capsys):
    with transaction(home.conn):
        at = NOW - 15 * DAY
        append_audit(home.conn, at=at, task_id=None, actor="user", action="pinned", meta={})
    home.add()
    set_sizes(monkeypatch, tasks=21)

    assert home.run().held_until is not None

    held, line = capsys.readouterr().err.splitlines(keepends=True)
    assert "nothing is deleted before" in held
    assert line == TOO_LARGE


def test_a_sweep_that_is_stopped_does_not_measure_the_total(home, monkeypatch, capsys):
    home.add()
    set_sizes(monkeypatch, tasks=21)

    Sweep(home.config, home.clock, stopping=lambda: True).run(home.conn)

    assert capsys.readouterr().err == ""


# Links and errors


def test_a_task_folder_that_is_a_link_is_removed_as_one(home, tmp_path):
    task_id = home.add()
    outside = tmp_path / "outside"
    folder = home.path / "tasks" / str(task_id)
    folder.rename(outside)
    folder.symlink_to(outside)
    kept = tree(outside)

    (swept,) = home.run().swept

    assert swept.failed == (False,) * 3
    assert home.files() == {}
    assert tree(outside) == kept


@pytest.mark.parametrize(
    ("days", "replaced", "failed"),
    [
        (4, "tasks", (True, True, True)),
        (4, "tasks/1", (True, True, True)),
        (31, "tasks", (False, False, True)),
        (31, "evidence", (True, True, False)),
    ],
)
def test_nothing_is_deleted_through_a_link_that_comes_after_the_plan(
    home, tmp_path, monkeypatch, capsys, days, replaced, failed
):
    assert home.add(days=days) == 1
    folder, outside = home.path / replaced, tmp_path / "outside"
    kept = tree(folder)

    def replace_the_folder() -> None:
        folder.rename(outside)
        folder.symlink_to(outside)

    before_the_deletion(monkeypatch, replace_the_folder)
    (swept,) = home.run().swept

    assert min(swept.sizes) > 0
    assert swept.failed == failed
    assert tree(outside) == kept
    log = capsys.readouterr().err
    assert log.count(f"evalwright: {swept.deletion.kind} of task 1 failed: ") == sum(failed)


def test_a_home_that_is_a_link_from_the_start_is_swept(home, tmp_path):
    home.add()
    home.path.rename(tmp_path / "moved")
    home.path.symlink_to(tmp_path / "moved")

    (swept,) = home.run().swept

    assert swept.failed == (False,) * 3
    assert home.files() == {}


@pytest.mark.parametrize("kind", ["link", "folder"])
@pytest.mark.parametrize("days", [4, 31])
@pytest.mark.parametrize("moment", [before_the_transaction, before_the_deletion])
def test_a_home_that_is_replaced_after_the_plan_loses_nothing(
    home, tmp_path, monkeypatch, moment, days, kind
):
    task_id = home.add(days=days)
    other, moved = tmp_path / "other", tmp_path / "moved"
    for name in TASK_FILES:
        write(other / "tasks" / str(task_id) / name)
    for n in (1, 2):
        write(other / "evidence" / uid(task_id, n) / "run.json")
    kept = tree(other)

    def replace_the_home() -> None:
        home.path.rename(moved)
        if kind == "link":
            home.path.symlink_to(other)
        else:
            other.rename(home.path)

    moment(monkeypatch, replace_the_home)
    (swept,) = home.run().swept

    assert tree(home.path) == kept
    # The sweep has gone on in the home that it planned for.
    assert swept.failed == (False,) * 3
    assert not any(os.path.lexists(moved / path) for path in swept.deletion.paths)


def test_planned_measures_the_home_that_it_has_read(home, tmp_path, monkeypatch):
    home.add()
    expected = home.sweep.planned(home.conn)

    def replace_the_home() -> None:
        home.path.rename(tmp_path / "moved")
        home.path.mkdir()

    before_the_transaction(monkeypatch, replace_the_home)
    assert home.sweep.planned(home.conn) == expected


def test_nothing_is_measured_through_a_link(home, tmp_path, monkeypatch):
    first, second = home.add(days=4), home.add(days=4)
    folder = home.path / "tasks"

    def replace_the_folder() -> None:
        folder.rename(tmp_path / "outside")
        folder.symlink_to(tmp_path / "outside")

    before_the_transaction(monkeypatch, replace_the_folder)
    result = home.run()

    # The first path was already open.
    assert [swept.deletion.task_id for swept in result.swept] == [first, second]
    assert result.swept[0].sizes[1:] == (0, 0)
    assert result.swept[1].sizes == (0, 0, 0)


def test_a_folder_that_has_gone_by_itself_is_no_failure(home, monkeypatch, capsys):
    task_id = home.add(days=4)
    before_the_deletion(monkeypatch, lambda: shutil.rmtree(home.path / "tasks" / str(task_id)))

    (swept,) = home.run().swept

    assert swept.failed == (False,) * 3
    assert capsys.readouterr().err == ""


def test_no_folder_stays_open(home):
    """Also not when a folder can't be opened."""
    home.add()
    home.add(days=4)
    linked = home.path / "tasks" / str(home.add(days=4))
    linked.rename(home.path / "moved")
    linked.symlink_to(home.path / "moved")
    home.add_to_cache("x", NOW)
    read_snapshot(home.conn, home.path)  # SQLite opens its files at the first query
    before = open_files()

    assert len(home.run().swept) == 2

    assert open_files() <= before


def test_a_purge_that_fails_for_one_task_is_finished_by_the_next_sweep(home, monkeypatch, capsys):
    first, stuck, last = home.add(), home.add(), home.add()
    with monkeypatch.context() as patch:
        refuse(patch, uid(stuck, 1), errno.EIO)
        result = home.run()

    assert [(swept.deletion.task_id, swept.failed) for swept in result.swept] == [
        (first, (False, False, False)),
        (stuck, (True, False, False)),  # the paths after it are deleted
        (last, (False, False, False)),
    ]
    assert home.left("evidence") == [uid(stuck, 1)]
    assert home.left("tasks") == []
    log = capsys.readouterr().err
    assert log == f"evalwright: purge of task {stuck} failed: EIO: will try again\n"
    assert MARKER not in log

    (swept,) = home.run().swept
    assert (swept.deletion.paths, swept.failed) == ((f"evidence/{uid(stuck, 1)}",), (False,))
    assert home.files() == {}
    assert home.kinds() == [(first, "purge"), (stuck, "purge"), (last, "purge")]


def test_a_workspace_that_fails_is_planned_again_and_gets_a_row_again(home, monkeypatch, capsys):
    task_id = home.add(days=4)
    with monkeypatch.context() as patch:
        refuse(patch, "source.git", errno.EACCES)
        (swept,) = home.run().swept
    assert swept.failed == (False, True, False)
    assert home.left(f"tasks/{task_id}") == ["artifacts", "source.git", "spec.md"]
    log = capsys.readouterr().err
    assert log == f"evalwright: workspace of task {task_id} failed: EACCES: will try again\n"

    (swept,) = home.run().swept
    assert swept.deletion.paths == (f"tasks/{task_id}/source.git",)
    assert home.left(f"tasks/{task_id}") == ["artifacts", "spec.md"]
    assert home.kinds() == [(task_id, "workspace")] * 2


def test_a_write_lock_held_too_long_ends_the_sweep_with_every_file_there(home):
    task_id = home.add()
    before = home.files(), home.rows()
    home.conn.execute("PRAGMA busy_timeout = 10")

    with closing(home.connect()) as other, transaction(other):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            home.run()

    assert (home.files(), home.rows()) == before
    home.run()  # the turn was given back
    assert home.kinds() == [(task_id, "purge")]


def test_nothing_is_deleted_if_its_row_cannot_be_written(home):
    task_id = home.add()
    home.conn.execute(
        "CREATE TRIGGER broken BEFORE INSERT ON audit BEGIN SELECT RAISE(ABORT, 'broken'); END"
    )
    before = home.files()

    with pytest.raises(sqlite3.IntegrityError, match="broken"):
        home.run()

    assert home.files() == before
    assert home.purged_at(task_id) is None


# Turns


def test_a_sweep_that_is_stopped_returns_what_it_has_done(home):
    tasks = [home.add() for _ in range(3)]
    answers = [False, False, True]
    sweep = Sweep(home.config, home.clock, stopping=lambda: answers.pop(0))

    result = sweep.run(home.conn)

    assert [swept.deletion.task_id for swept in result.swept] == tasks[:2]
    assert answers == []
    assert home.kinds() == [(task_id, "purge") for task_id in tasks[:2]]
    assert home.left("tasks") == [str(tasks[2])]


def test_two_threads_at_once_give_each_task_one_row(home):
    barrier = threading.Barrier(2)

    def run() -> int:
        with closing(home.connect()) as conn:
            barrier.wait(WAIT_S)
            return len(home.sweep.run(conn).swept)

    expected = []
    with ThreadPoolExecutor(2) as pool:
        for _ in range(50):
            expected += [(home.add(), "purge"), (home.add(days=4), "workspace")]
            runs = [pool.submit(run), pool.submit(run)]
            assert sorted(future.result(WAIT_S) for future in runs) == [0, 2]
    assert home.kinds() == expected


def test_a_second_run_waits_and_then_makes_its_own_plan(home, monkeypatch):
    first, later = home.add(), home.add()
    home.set(later, finished_at=NOW - 30 * DAY + 100)  # its purge is due in 100 seconds
    results = []

    def run_second() -> None:
        with closing(home.connect()) as conn:
            results.append(home.sweep.run(conn))

    second = threading.Thread(target=run_second, daemon=True)

    def remove(parent: int, name: str) -> None:
        if second.ident is None:
            second.start()
            second.join(0.2)
            assert second.is_alive()
            home.clock.advance(100)
        remove_entry(parent, name)

    monkeypatch.setattr(sweep_module, "remove_entry", remove)
    home.run()
    second.join(WAIT_S)

    # Its time is that of its turn, not that of the call.
    ((swept,),) = [result.swept for result in results]
    assert (swept.deletion.kind, swept.deletion.task_id) == ("purge", later)
    assert home.kinds() == [(first, "purge"), (later, "workspace"), (later, "purge")]
    assert (home.purged_at(first), home.purged_at(later)) == (NOW, NOW + 100)


def test_an_entry_that_no_row_names_stays(home):
    home.add()
    for path in ("evidence/of-no-attempt/run.json", "tasks/99/work/a.txt", "tasks/01/work/a.txt"):
        write(home.path / path)
        os.utime(home.path / path, (0, 0))
        os.utime((home.path / path).parent, (0, 0))
    home.clock.advance(10_000 * DAY)

    home.run()

    assert home.left("evidence") == ["of-no-attempt"]
    assert home.left("tasks") == ["01", "99"]
