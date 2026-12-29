"""The reset reader: exact rows and entries, consistent ones, and a home that stays as it is."""

import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import fields
from itertools import count
from pathlib import Path

import pytest
from reset.test_plan import CORE_TYPES, TABLE_ORDER, key_columns, key_of, store_rows

from evalwright import SCHEMA_VERSION
from evalwright.config.load import Config, load
from evalwright.core.types import (
    ApprovalKind,
    AttemptState,
    DecisionKind,
    GateStatus,
    IdentityKind,
    LabelReason,
    TaskLabel,
    TaskState,
    TerminalReason,
)
from evalwright.reset.plan import FolderSnapshot, OwnedRow, ResetFlags, ResetRefused, plan
from evalwright.reset.snapshot import read_snapshots
from evalwright.store import db

ENUMS = {
    ("identities", "kind"): IdentityKind,
    ("gates", "status"): GateStatus,
    ("labels", "from_label"): TaskLabel,
    ("labels", "to_label"): TaskLabel,
    ("labels", "reason"): LabelReason,
    ("attempts", "state"): AttemptState,
    ("attempts", "terminal_reason"): TerminalReason,
    ("tasks", "label"): TaskLabel,
    ("tasks", "state"): TaskState,
    ("approvals", "kind"): ApprovalKind,
    ("approvals", "decision"): DecisionKind,
}
# Values for the nullable columns that don't take just any.
CHOICES = {
    "from_label": "private",
    "terminal_reason": "timeout",
    "worker_kind": "local_cli",
    "credential_mode": "none",
    "decision": "edited",
}
ADD_RUN = (
    "INSERT INTO eval_runs (mode, suite, k, endpoint, harness_version, started_at) "
    "VALUES ('replay', 's', 1, 'e', '1', 0)"
)
ADD_IDENTITY = "INSERT INTO identities (kind, owner, created_at) VALUES ('user', 'o', 0)"

# Every child ends itself if it hangs, so that a test fails and doesn't wait for ever.
CHILD = f"""
import signal, sys
from evalwright.store import db
signal.alarm(60)
conn = db.connect(sys.argv[1])
conn.isolation_level = None
ADD_RUN, ADD_IDENTITY = {ADD_RUN!r}, {ADD_IDENTITY!r}
"""

type State = dict[str, tuple]
type Change = Callable[[Path], object]


def make_database(path: Path) -> None:
    """A migrated database, closed cleanly, with rows in every table.

    The first row of a table has only what ``store_rows`` gives it. The others have a value in
    every column but the foreign keys.
    """
    numbers = count(1000)
    with closing(db.connect(path)) as conn:
        db.migrate(conn)
        rows = store_rows()
        for table in ["selftests", "audit", *reversed(TABLE_ORDER)]:
            links = {row[3] for row in conn.execute(f"PRAGMA foreign_key_list({table})")}
            for place, row in enumerate(rows[table]):
                for _, name, type_, _, default, _ in conn.execute(f"PRAGMA table_info({table})"):
                    if place == 0 or name in row or name in links or default is not None:
                        continue
                    number = next(numbers)
                    value = {"INTEGER": number, "REAL": number / 8, "TEXT": f"{name} {number}"}
                    row[name] = CHOICES.get(name, value[type_])
                names, marks = ", ".join(row), ", ".join("?" for _ in row)
                conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", [*row.values()])
        conn.commit()


def expected_rows(path: Path) -> dict[str, list]:
    """What the snapshot has to hold, from a plain read of every column."""
    expected = {}
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        for table in TABLE_ORDER:
            rows = [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]
            expected[table] = [expected_row(table, row) for row in rows]
    return expected


def expected_row(table: str, row: dict) -> object:
    if table == "eval_runs":
        return row["id"]
    if table not in CORE_TYPES:
        return OwnedRow(key_of(table, row), row.get("task_id"), row.get("attempt_id"))
    for name, value in row.items():
        if (table, name) in ENUMS and value is not None:
            row[name] = ENUMS[table, name](value)
    type_ = CORE_TYPES[table]
    return type_(**{f.name: row[f.name.removesuffix("_")] for f in fields(type_)})


def state(home: Path) -> State:
    """Every entry of the home and the home itself: type and mode, mtime and bytes."""
    found = {}
    for path in [home, *home.rglob("*")]:
        status = path.lstat()
        content = path.read_bytes() if stat.S_ISREG(status.st_mode) else b""
        found[str(path.relative_to(home))] = (status.st_mode, status.st_mtime_ns, content)
    return found


def without_shm(found: State) -> State:
    """Without the ``-shm`` and the home folder, whose mtime shows that a file was made in it."""
    return {name: value for name, value in found.items() if name not in (".", "evalwright.db-shm")}


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """A home folder with ``make_database``'s database and nothing else."""
    home = tmp_path / "home"
    home.mkdir()
    make_database(home / "evalwright.db")
    return home


@pytest.fixture
def connects(monkeypatch) -> Callable[..., list[tuple[str, float]]]:
    """Call it with changes, the n-th of which is made right after the reader's n-th connect.

    It returns a list that gets the options and the timeout of each such connect.
    """

    def install(*changes: Callable[[], object]) -> list[tuple[str, float]]:
        calls: list[tuple[str, float]] = []
        real = sqlite3.connect

        def connect(database, *args, uri=False, **options):
            conn = real(database, *args, uri=uri, **options)
            if uri:  # db.connect, which the changes use, gives a plain path
                calls.append((database.partition("?")[2], options["timeout"]))
                if len(calls) <= len(changes):
                    changes[len(calls) - 1]()
            return conn

        monkeypatch.setattr(sqlite3, "connect", connect)
        return calls

    return install


@contextmanager
def child(code: str, path: Path) -> Iterator[subprocess.Popen]:
    """A process with ``conn`` open on the database at ``path``. It's killed in the end."""
    with subprocess.Popen(
        [sys.executable, "-c", CHILD + code, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            yield process
        finally:
            process.kill()


def refusal(config: Config, **options: float) -> str:
    """The message of the refusal, which must be one line with a hint."""
    with pytest.raises(ResetRefused) as refused:
        read_snapshots(config, **options)
    message = str(refused.value)
    assert message.isprintable()
    assert ": " in message
    return message


def execute(path: Path, *statements: str) -> None:
    with closing(db.connect(path)) as conn, conn:
        for statement in statements:
            conn.execute(statement)


# The rows


def test_the_snapshot_has_exactly_the_rows_with_their_types_and_keys(home):
    store, _ = read_snapshots(load(home))
    expected = expected_rows(home / "evalwright.db")
    assert all(expected.values())
    for table, rows in expected.items():
        # By repr: an enum equals its string.
        assert sorted(map(repr, getattr(store, table))) == sorted(map(repr, rows)), table


@pytest.mark.parametrize("keep_fixtures", [False, True])
def test_the_planned_rows_can_be_deleted_in_order(home, keep_fixtures):
    flags = ResetFlags(all=True, keep_fixtures=keep_fixtures)
    planned = plan(*read_snapshots(load(home)), flags)
    assert {row.table for row in planned.rows} >= set(TABLE_ORDER) - {"eval_runs"}
    with closing(db.connect(home / "evalwright.db")) as conn, conn:
        for row in planned.rows:
            where = " AND ".join(f"{column} = ?" for column in key_columns(row.table))
            assert conn.execute(f"DELETE FROM {row.table} WHERE {where}", row.key).rowcount == 1
    assert plan(*read_snapshots(load(home)), flags).empty


def test_a_new_column_of_a_typed_table_changes_nothing(home):
    before = read_snapshots(load(home))
    execute(home / "evalwright.db", "ALTER TABLE attempts ADD COLUMN extra INTEGER")
    assert read_snapshots(load(home)) == before


def test_the_endpoint_labels_are_those_of_all_endpoints(home):
    assert read_snapshots(load(home))[0].endpoint_labels == {TaskLabel.PUBLIC}
    endpoint = "{id: %s, harness: claude_code, auth: subscription_login, labels: [%s]}"
    one, two = endpoint % ("one", "public, private"), endpoint % ("two", "work_confidential")
    (home / "config.yaml").write_text(f"endpoints: [{one}, {two}]\n")
    labels = read_snapshots(load(home))[0].endpoint_labels
    assert labels == set(TaskLabel)
    assert all(isinstance(label, TaskLabel) for label in labels)


def test_a_home_without_a_database_has_no_rows_and_gets_none(tmp_path):
    before = state(tmp_path)
    store, folders = read_snapshots(load(tmp_path))
    assert {getattr(store, table) for table in TABLE_ORDER} == {()}
    assert store.endpoint_labels == {TaskLabel.PUBLIC}
    assert folders == FolderSnapshot(())
    assert state(tmp_path) == before
    read_snapshots(load(tmp_path / "missing"))
    assert state(tmp_path) == before


def test_the_tables_of_sqlite_itself_do_not_count(home):
    execute(home / "evalwright.db", "ANALYZE")
    with closing(sqlite3.connect(home / "evalwright.db")) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchone()
    assert read_snapshots(load(home))[0].eval_runs == (1, 2)


# What stays behind


@pytest.mark.parametrize("name", ["home", "a ?mode=rwc#b%41&c \N{SNOWMAN}"])
def test_reading_a_cleanly_closed_database_changes_nothing(tmp_path, connects, name):
    home = tmp_path / name
    (home / "tasks/1").mkdir(parents=True)
    make_database(home / "evalwright.db")
    calls, before = connects(), state(tmp_path)
    assert not any(path.endswith(("-wal", "-shm")) for path in before)
    store, _ = read_snapshots(load(home))
    assert store.eval_runs == (1, 2)
    assert state(tmp_path) == before
    assert calls == [("mode=ro&immutable=1", 5)]


def test_a_relative_home_works(home, monkeypatch):
    monkeypatch.chdir(home.parent)
    assert read_snapshots(load(Path("home")))[0].eval_runs == (1, 2)


@pytest.mark.parametrize("shm", ["kept", "removed"])
def test_the_commit_of_a_killed_writer_is_read_and_only_the_shm_changes(home, connects, shm):
    path = home / "evalwright.db"
    with child("conn.execute(ADD_RUN)\nprint('done', flush=True)\nsignal.pause()", path) as writer:
        assert writer.stdout.readline() == "done\n"
        writer.kill()
        assert writer.wait() == -signal.SIGKILL
    if shm == "removed":
        (home / "evalwright.db-shm").unlink()
    calls, before = connects(), state(home)
    assert before["evalwright.db-wal"][2]

    assert read_snapshots(load(home))[0].eval_runs == (1, 2, 3)
    assert without_shm(state(home)) == without_shm(before)
    assert [options for options, _ in calls] == ["mode=ro"]


def test_the_wal_is_looked_for_next_to_the_real_database(home, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (home / "evalwright.db").rename(other / "real.db")
    (home / "evalwright.db").symlink_to(other / "real.db")
    with closing(db.connect(other / "real.db")) as conn:
        conn.execute(ADD_RUN)
        conn.commit()
        assert read_snapshots(load(home))[0].eval_runs == (1, 2, 3)


def test_no_snapshot_has_half_a_transaction_of_another_process(home):
    burst = 200  # takes about as long as a snapshot
    code = f"""
print("ready", flush=True)
for _ in sys.stdin:
    for _ in range({burst}):
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(ADD_IDENTITY)
        conn.execute(ADD_RUN)
        conn.execute("COMMIT")
"""
    config = load(home)
    store, _ = read_snapshots(config)
    identities, runs = len(store.identities), len(store.eval_runs)
    within_a_burst = 0
    with child(code, home / "evalwright.db") as writer:
        assert writer.stdout.readline() == "ready\n"
        # One burst for each snapshot, so that the database stays small.
        while within_a_burst < 10:
            print(file=writer.stdin, flush=True)
            store, _ = read_snapshots(config)
            added = len(store.eval_runs) - runs
            assert len(store.identities) - identities == added
            within_a_burst += added % burst != 0


# A database that changes while it is read


def touch(path: Path) -> None:
    os.utime(path, ns=(0, path.stat().st_mtime_ns + 1))


def grow(path: Path) -> None:
    """Another size, with the same inode and mtime."""
    before = path.stat()
    with path.open("ab") as file:
        file.write(bytes(4096))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


def replace_file(path: Path) -> None:
    """Another inode, with the same size and mtime."""
    shutil.copy2(path, path.with_name("copy"))
    path.with_name("copy").replace(path)


def add_run(path: Path) -> None:
    execute(path, ADD_RUN)


@pytest.mark.parametrize("change", [touch, grow, replace_file, add_run])
def test_a_file_that_changes_during_the_read_is_read_again(home, connects, change):
    path = home / "evalwright.db"
    calls = connects(lambda: change(path), lambda: change(path))
    runs = len(read_snapshots(load(home))[0].eval_runs)
    assert runs == (4 if change is add_run else 2)
    assert len(calls) == 3


@pytest.mark.parametrize("change", [touch, grow, replace_file, add_run])
def test_a_file_that_changes_each_time_is_refused_after_the_third_read(home, connects, change):
    path = home / "evalwright.db"
    calls = connects(*[lambda: change(path)] * 5)
    message = refusal(load(home))
    assert "in use" in message
    assert "stop the program" in message
    assert len(calls) == 3


def test_a_writer_that_starts_during_the_read_is_seen(home, connects):
    path = home / "evalwright.db"
    writers = []

    def start() -> None:
        writers.append(db.connect(path))
        writers[0].execute(ADD_RUN)
        writers[0].commit()

    calls = connects(start)
    try:
        assert read_snapshots(load(home))[0].eval_runs == (1, 2, 3)
    finally:
        writers[0].close()
    assert [options for options, _ in calls] == ["mode=ro&immutable=1", "mode=ro"]


def test_an_error_of_a_read_during_which_the_file_changed_is_dropped(home, connects):
    path, good = home / "evalwright.db", home / "good"
    path.rename(good)
    path.write_bytes(b"not a database" * 1000)
    calls = connects(lambda: good.replace(path))
    assert read_snapshots(load(home))[0].eval_runs == (1, 2)
    assert len(calls) == 2


def test_a_database_that_goes_away_during_the_read_has_no_rows(home, connects):
    connects((home / "evalwright.db").unlink)
    assert read_snapshots(load(home))[0].eval_runs == ()


# Refusals


def set_version(version: int) -> Change:
    return lambda path: execute(path, f"UPDATE schema_version SET version = {version}")


def cut_off(path: Path) -> None:
    os.truncate(path, path.stat().st_size // 2)


def break_a_page(path: Path) -> None:
    """Damage that only quick_check sees: the planner gets no rows of ``selftests``."""
    with closing(sqlite3.connect(path)) as conn:
        [page] = conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE name = 'selftests'"
        ).fetchone()
        [size] = conn.execute("PRAGMA page_size").fetchone()
    with path.open("r+b") as file:
        file.seek((page - 1) * size)
        file.write(b"\xff" * size)


def make_other(make: Change) -> Change:
    """Put something else in the place of the database."""

    def change(path: Path) -> None:
        path.unlink()
        make(path)

    return change


BROKEN = {
    "older": (set_version(SCHEMA_VERSION - 1), "run evalwright init"),
    "newer": (set_version(SCHEMA_VERSION + 1), "upgrade evalwright"),
    "empty": (lambda path: os.truncate(path, 0), "run evalwright init"),
    "no-tables": (make_other(lambda path: db.connect(path).close()), "run evalwright init"),
    "cut-off": (cut_off, "restore it"),
    "cut-off-header": (lambda path: os.truncate(path, 50), "restore it"),
    "no-database": (lambda path: path.write_bytes(b"not a database" * 1000), "restore it"),
    "quick-check": (break_a_page, "quick_check found damage"),
    "no-table": (lambda path: execute(path, "DROP TABLE quota_ledger"), "no table quota_ledger"),
    "no-column": (lambda path: execute(path, "ALTER TABLE leases DROP heartbeat_at"), "restore it"),
    "no-version": (lambda path: execute(path, "DELETE FROM schema_version"), "restore it"),
    "no-version-table": (lambda path: execute(path, "DROP TABLE schema_version"), "restore it"),
    "no-label": (lambda path: execute(path, "UPDATE labels SET from_label = 'x'"), "restore it"),
    "folder": (make_other(Path.mkdir), "restore it"),
    "fifo": (make_other(os.mkfifo), "restore it"),
    "link-loop": (make_other(lambda path: path.symlink_to(path)), "restore it"),
    "notes": (lambda path: execute(path, "CREATE TABLE notes (id INTEGER)"), "know: notes:"),
    "two-lines": (lambda path: execute(path, 'CREATE TABLE "a\nb" (id INTEGER)'), r"a\nb"),
}


@pytest.mark.parametrize("case", BROKEN)
def test_a_database_that_the_reset_cannot_use_is_refused(home, no_hang, case):
    change, hint = BROKEN[case]
    change(home / "evalwright.db")
    before = state(home)
    assert hint in refusal(load(home))
    assert state(home) == before


def test_a_database_that_stays_locked_is_refused(home, connects):
    with closing(sqlite3.connect(home / "evalwright.db")) as conn:
        conn.execute("PRAGMA locking_mode = EXCLUSIVE")
        conn.execute(ADD_RUN)
        conn.commit()
        calls, before = connects(), state(home)
        message = refusal(load(home), timeout=0.01)
        assert "is locked" in message
        assert "stop the program" in message
        assert state(home) == before
        assert calls == [("mode=ro", 0.01)]


def test_a_refusal_is_one_line_whatever_the_path(tmp_path):
    home = tmp_path / "a\nb"
    home.mkdir()
    (home / "evalwright.db").touch()
    assert r"a\nb" in refusal(load(home))


# The folders


def fill_home(home: Path, outside: Path) -> set[str]:
    """Entries of every kind, and the paths that the snapshot must have for them."""
    outside.mkdir()
    (outside / "file").touch()
    for folder in ("tasks", "evidence", "evals"):
        (home / folder / "1/below").mkdir(parents=True)
        (home / folder / ".x").mkdir()
        (home / folder / " a b ").mkdir()
        (home / folder / "file").touch()
        (home / folder / "link").symlink_to(outside)
        (home / folder / "dangling").symlink_to(home / "nothing")
    (home / "keys").mkdir()
    (home / "keys/other").touch()
    (home / "keys/user.key").symlink_to(outside / "file")
    (home / "config.yaml").touch()
    (home / "config.local.yaml").symlink_to(outside / "nothing")
    (home / "logs").mkdir()
    names = ("1", ".x", " a b ", "file", "link", "dangling")
    entries = {f"{folder}/{name}" for folder in ("tasks", "evidence", "evals") for name in names}
    return entries | {"config.yaml", "config.local.yaml", "keys/user.key"}


def test_every_entry_is_listed_as_itself_and_planned(home, tmp_path):
    expected, config = fill_home(home, tmp_path / "outside"), load(home)
    before = state(tmp_path)
    store, folders = read_snapshots(config)
    assert sorted(folders.paths) == sorted(expected)
    assert set(plan(store, folders, ResetFlags(all=True)).paths) == expected
    assert state(tmp_path) == before


def test_no_folder_is_opened_but_the_four_of_the_home(home, tmp_path, monkeypatch):
    fill_home(home, tmp_path / "outside")
    config, opened, listed = load(home), [], []
    real_open, real_listdir = os.open, os.listdir

    def record_open(path, flags, *args, **options):
        assert flags & os.O_NOFOLLOW and flags & os.O_DIRECTORY
        opened.append(Path(path))
        return real_open(path, flags, *args, **options)

    def record_listdir(folder):
        listed.append(folder)
        return real_listdir(folder)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", record_open)
        patch.setattr(os, "listdir", record_listdir)
        patch.setattr(os, "scandir", None)
        read_snapshots(config)
    assert opened == [home / name for name in ("tasks", "evidence", "evals", "keys")]
    assert len(listed) == 4
    assert all(isinstance(folder, int) for folder in listed)


def test_missing_folders_have_no_entries(home):
    (home / "keys").mkdir()
    assert read_snapshots(load(home))[1].paths == ()
    (home / "keys").rmdir()
    assert read_snapshots(load(home))[1].paths == ()


@pytest.mark.parametrize("folder", ["tasks", "evidence", "evals", "keys"])
@pytest.mark.parametrize("kind", ["link", "dangling", "file", "fifo", "unreadable"])
def test_a_folder_that_is_none_or_cannot_be_read_is_refused(home, no_hang, folder, kind):
    (home / "elsewhere").mkdir()
    path = home / folder
    match kind:
        case "link":
            path.symlink_to(home / "elsewhere")
        case "dangling":
            path.symlink_to(home / "nothing")
        case "file":
            path.touch()
        case "fifo":
            os.mkfifo(path)
        case "unreadable":
            if os.geteuid() == 0:
                return  # root can read it anyway
            path.mkdir(mode=0o300)
    before = state(home)
    message = refusal(load(home))
    assert str(path) in message
    assert "make it a folder" in message
    assert state(home) == before


# A database in a folder that the reset empties


@pytest.mark.parametrize("folder", ["tasks", "tasks/2", "evidence", "evals", "evals/1/below"])
@pytest.mark.parametrize("kind", ["direct", "link", "missing"])
def test_a_database_in_a_folder_that_is_emptied_is_refused(home, folder, kind):
    path = home / folder / "my.db"
    if kind != "missing":
        path.parent.mkdir(parents=True)
        (home / "evalwright.db").rename(path)
    if kind == "link":
        (home / "link.db").symlink_to(path)
        path = home / "link.db"
    (home / "config.yaml").write_text(f"db: {path}\n")
    before = state(home)
    message = refusal(load(home))
    assert f"the database {path} " in message
    assert "move it" in message
    assert "change db:" in message
    assert state(home) == before


def test_the_default_database_is_refused_if_it_is_a_link_to_such_a_folder(home):
    path = home / "evalwright.db"
    (home / "tasks").mkdir()
    path.rename(home / "tasks/my.db")
    path.symlink_to(home / "tasks/my.db")
    assert f"the database {path} " in refusal(load(home))


def test_a_database_in_such_a_folder_is_refused_behind_a_link_to_the_home(home, tmp_path):
    (home / "tasks").mkdir()
    (home / "evalwright.db").rename(home / "tasks/my.db")
    link = tmp_path / "link"
    link.symlink_to(home)
    # Each of the two spelled in the other way.
    (home / "config.yaml").write_text(f"db: {link}/tasks/my.db\n")
    assert f"the database {link}/tasks/my.db " in refusal(load(home))
    (home / "config.yaml").write_text(f"db: {home}/tasks/my.db\n")
    assert f"the database {home}/tasks/my.db " in refusal(load(link))


def test_a_folder_name_in_another_case_counts_if_the_system_ignores_case(home):
    (home / "tasks").mkdir()
    ignores_case = (home / "TASKS").exists()  # as on macOS
    (home / "TASKS").mkdir(exist_ok=True)
    (home / "evalwright.db").rename(home / "TASKS/my.db")
    (home / "config.yaml").write_text(f"db: {home}/TASKS/my.db\n")
    if ignores_case:
        assert f"the database {home}/TASKS/my.db " in refusal(load(home))
    else:
        assert read_snapshots(load(home))[0].eval_runs == (1, 2)


@pytest.mark.parametrize("folder", ["store", "tasks-old", "store/tasks"])
def test_a_database_in_another_folder_of_the_home_is_read(home, folder):
    (home / "tasks/1").mkdir(parents=True)
    (home / folder).mkdir(parents=True)
    (home / "evalwright.db").rename(home / folder / "my.db")
    (home / "config.yaml").write_text(f"db: {home / folder}/my.db\n")
    before = state(home)
    assert read_snapshots(load(home))[0].eval_runs == (1, 2)
    assert state(home) == before


# A folder that is no home


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """An ordinary folder, which has never been a home."""
    project = tmp_path / "project"
    project.mkdir()
    return project


@pytest.mark.parametrize("path", ["tasks/a", "evals/b", "evidence/c", "config.local.yaml"])
def test_something_to_delete_in_a_folder_that_is_no_home_is_refused(project, path):
    if path == "config.local.yaml":
        (project / path).write_text(f"db: {project}/nothing.db\n")
    else:
        (project / path).mkdir(parents=True)
    before = state(project)
    message = refusal(load(project))
    assert f"the folder {project} " in message
    assert "check --home" in message
    assert state(project) == before


@pytest.mark.parametrize("text", ["", "version: 1\n"])
def test_a_folder_with_a_config_is_a_home(project, text):
    (project / "tasks/a").mkdir(parents=True)
    (project / "config.yaml").write_text(text)
    before = state(project)
    store, folders = read_snapshots(load(project))
    assert store.tasks == ()
    assert set(folders.paths) == {"tasks/a", "config.yaml"}
    assert state(project) == before


def test_a_config_that_is_a_link_to_nothing_makes_no_home(project):
    (project / "tasks/a").mkdir(parents=True)
    (project / "config.yaml").symlink_to(project / "nothing.yaml")
    before = state(project)
    assert f"the folder {project} " in refusal(load(project))
    assert state(project) == before
    (project / "nothing.yaml").write_text("")
    assert "tasks/a" in read_snapshots(load(project))[1].paths


def test_a_folder_with_the_configured_database_is_a_home(project):
    (project / "evals/b").mkdir(parents=True)
    (project / "store").mkdir()
    make_database(project / "store/my.db")
    (project / "config.local.yaml").write_text(f"db: {project}/store/my.db\n")
    before = state(project)
    store, folders = read_snapshots(load(project))
    assert store.eval_runs == (1, 2)
    assert set(folders.paths) == {"evals/b", "config.local.yaml"}
    assert state(project) == before


@pytest.mark.parametrize("exists", [False, True])
def test_nothing_to_delete_is_fine_in_a_folder_that_is_no_home(project, exists):
    if exists:
        for folder in ("tasks", "evidence", "evals"):
            (project / folder).mkdir()
    else:
        project.rmdir()
    before = state(project.parent)
    store, folders = read_snapshots(load(project))
    assert folders.paths == ()
    assert {getattr(store, table) for table in TABLE_ORDER} == {()}
    assert state(project.parent) == before


# The order of the reads


def test_the_folders_are_read_before_the_store(home, connects):
    (home / "tasks/1").mkdir(parents=True)

    def add_task() -> None:
        (home / "tasks/2").mkdir()

    connects(add_task)
    assert read_snapshots(load(home))[1].paths == ("tasks/1",)
