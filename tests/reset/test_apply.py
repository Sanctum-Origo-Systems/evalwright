"""The apply step: the planned folders and rows go, everything else stays as it was."""

import os
import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import pytest
from reset.test_plan import HOME_FILES, TABLE_ORDER, Rows, key_of, without
from reset.test_snapshot import make_database

from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.types import TaskLabel
from evalwright.reset import apply as apply_module
from evalwright.reset.apply import apply_plan
from evalwright.reset.plan import ResetFlags, ResetPlan, plan
from evalwright.reset.snapshot import read_snapshots
from evalwright.retention.remove import remove_entry
from evalwright.store import db
from evalwright.store.repo import SqliteStore

DEFAULT = ResetFlags()
KEEP = ResetFlags(keep_fixtures=True)
ALL = ResetFlags(all=True)
EVERY_PLAN = pytest.mark.parametrize("flags", [DEFAULT, KEEP, ALL], ids=["default", "keep", "all"])

# Task 2 with attempt u21 is the fixture task. No row names 7 and orphan.
FOLDERS = [
    *(f"tasks/{name}" for name in ("1", "2", "3", "7", "10")),
    *(f"evidence/{name}" for name in ("orphan", "u101", "u11", "u12", "u21")),
    *(f"evals/{name}" for name in ("1", "2")),
]
FIXTURE_FOLDERS = ["tasks/2", "evidence/u21", "evals/1", "evals/2"]
NEVER_PLANNED = ["selftest/1", "logs", "cache", "reset-exports"]


@pytest.fixture
def home(home: Path, db_path: Path) -> Path:
    """The shared home, with rows in every table, the folders above and the config and key files."""
    make_database(db_path)
    shutil.rmtree(home / "evidence/attempt-1")
    for folder in (*FOLDERS, *NEVER_PLANNED):
        (home / folder / "below/deep").mkdir(parents=True)
        (home / folder / "below/deep/file").write_text(f"in {folder}\n", encoding="utf-8")
    (home / "evals/1/baseline.json").write_text("{}\n", encoding="utf-8")
    (home / "keys").mkdir()
    for name in HOME_FILES:
        (home / name).write_text(f"# A fictitious {name}\n", encoding="utf-8")
    return home


def make_plan(home: Path, flags: ResetFlags = DEFAULT) -> ResetPlan:
    return plan(*read_snapshots(load(home)), flags)


def read_rows(db_path: Path) -> Rows:
    """Every column of every row, by table and in key order."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = {
            table: [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]
            for table in [*TABLE_ORDER, "selftests", "audit"]
        }
    return {table: sorted(rows[table], key=lambda row: key_of(table, row)) for table in rows}


def query(db_path: Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute(sql).fetchall()


def tree(folder: Path) -> dict[str, bytes | None]:
    """Every entry of a folder, and the bytes of its files. No link is followed."""
    return {
        str(path.relative_to(folder)): path.read_bytes()
        if stat.S_ISREG(path.lstat().st_mode)
        else None
        for path in folder.rglob("*")
    }


def database_files(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir() if "evalwright.db" in path.name)


def fail_at(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Make the removal of the entry with this name raise."""
    real = apply_module.remove_entry

    def remove(parent: int, entry: str) -> None:
        if entry == name:
            raise OSError("made to fail")
        real(parent, entry)

    monkeypatch.setattr(apply_module, "remove_entry", remove)


# The paths


@EVERY_PLAN
def test_exactly_the_planned_paths_are_removed_in_plan_order(home, db_path, monkeypatch, flags):
    planned = make_plan(home, flags)
    expected = [path for path in FOLDERS if flags != KEEP or path not in FIXTURE_FOLDERS]
    assert sorted(planned.paths) == sorted([*expected, *(HOME_FILES if flags.all else [])])
    before = tree(home)
    folders = {name: (home / name).stat() for name in ("", "tasks", "evidence", "evals", "keys")}
    removed = []
    real = apply_module.remove_entry

    def record(parent: int, name: str) -> None:
        opened = os.fstat(parent)
        [folder] = [key for key, status in folders.items() if os.path.samestat(opened, status)]
        path = os.path.join(folder, name)
        if path == HOME_FILES[0]:  # the new database is in place by now
            assert query(db_path, "SELECT * FROM audit") == []
        removed.append(path)
        real(parent, name)

    monkeypatch.setattr(apply_module, "remove_entry", record)
    apply_plan(planned, home, db_path)

    assert removed == list(planned.paths)
    kept = {
        path: content
        for path, content in before.items()
        if not any(path == gone or path.startswith(f"{gone}/") for gone in planned.paths)
    }
    after = tree(home)
    assert after.keys() == kept.keys()
    assert after | {"evalwright.db": None} == kept | {"evalwright.db": None}


@pytest.mark.parametrize("flags", [DEFAULT, KEEP], ids=["default", "keep"])
def test_the_config_and_key_files_stay_as_they_are(home, db_path, flags):
    before = [(home / name).read_bytes() for name in HOME_FILES]
    apply_plan(make_plan(home, flags), home, db_path)
    assert [(home / name).read_bytes() for name in HOME_FILES] == before


def test_all_removes_the_config_and_key_files(home, db_path):
    apply_plan(make_plan(home, ALL), home, db_path)
    assert not any(os.path.lexists(home / name) for name in HOME_FILES)
    assert query(db_path, "SELECT * FROM identities") == []


def test_a_planned_entry_that_is_a_link_is_unlinked(home, db_path, short_tmp):
    outside = short_tmp / "outside"
    shutil.copytree(home / "tasks/3", outside)
    before = tree(outside)
    (home / "tasks/link").symlink_to(outside)
    planned = make_plan(home)
    assert "tasks/link" in planned.paths
    apply_plan(planned, home, db_path)
    assert not os.path.lexists(home / "tasks/link")
    assert tree(outside) == before


@pytest.mark.parametrize("place", ["link", "below/deep/link"])
def test_a_link_to_an_outside_file_goes_and_the_file_stays(home, db_path, short_tmp, place):
    outside = short_tmp / "outside.txt"
    outside.write_text("Keep this.\n", encoding="utf-8")
    (home / "tasks/3" / place).symlink_to(outside)
    apply_plan(make_plan(home), home, db_path)
    assert not os.path.lexists(home / "tasks/3")
    assert outside.read_text(encoding="utf-8") == "Keep this.\n"


@pytest.mark.parametrize("place", ["link", "below/deep/link"])
def test_a_link_to_an_outside_folder_goes_and_the_folder_stays(home, db_path, short_tmp, place):
    outside = short_tmp / "outside"
    shutil.copytree(home / "tasks/3", outside)
    before = tree(outside)
    (home / "tasks/3" / place).symlink_to(outside)
    apply_plan(make_plan(home), home, db_path)
    assert not os.path.lexists(home / "tasks/3")
    assert tree(outside) == before


def test_a_home_that_is_a_link_raises_and_nothing_changes(home, short_tmp):
    link = short_tmp / "link"
    link.symlink_to(home)
    before, planned = tree(home), make_plan(link, ALL)
    assert planned.paths and planned.rows
    with pytest.raises(OSError):
        apply_plan(planned, link, link / "evalwright.db")
    assert tree(home) == before
    assert link.is_symlink()


def test_a_home_whose_path_is_not_utf8_works(home, db_path, short_tmp):
    odd = short_tmp / os.fsdecode(b"caf\xe9")
    try:
        home.rename(odd)
    except OSError:  # macOS has only UTF-8 names
        odd = short_tmp / "caf\N{LATIN SMALL LETTER E WITH ACUTE}"
        home.rename(odd)
    apply_plan(make_plan(odd), odd, odd / "evalwright.db")
    assert make_plan(odd).empty


@pytest.mark.parametrize("step", ["remove_entry", "_copy_kept_rows"])
@pytest.mark.parametrize("databases", [("evalwright.db", "-wal", ".new"), ()], ids=["db", "no_db"])
def test_nothing_changes_in_what_takes_the_place_of_the_home(
    home, db_path, short_tmp, monkeypatch, step, databases
):
    outside, moved = short_tmp / "outside", short_tmp / "moved"
    (outside / "tasks/2").mkdir(parents=True)
    for name in ("tasks/2/file", *databases):
        path = outside / (f"evalwright.db{name}" if name[0] in "-." else name)
        path.write_text(f"Other bytes in {name}\n", encoding="utf-8")
    before, rows, planned = tree(outside), read_rows(db_path), make_plan(home, ALL)
    real = getattr(apply_module, step)

    def then_move(*args: object) -> None:
        real(*args)
        if not moved.exists():
            home.rename(moved)
            home.symlink_to(outside)

    monkeypatch.setattr(apply_module, step, then_move)
    with pytest.raises(OSError):
        apply_plan(planned, home, db_path)
    assert tree(outside) == before
    assert rows["audit"] and read_rows(moved / "evalwright.db") == rows
    assert database_files(moved) == ["evalwright.db"]
    assert all((moved / name).exists() for name in HOME_FILES)


def test_a_folder_that_is_gone_has_nothing_to_delete(home, db_path):
    planned = make_plan(home, ALL)
    shutil.rmtree(home / "evals")
    shutil.rmtree(home / "keys")
    apply_plan(planned, home, db_path)
    assert make_plan(home, ALL).empty


def test_without_a_database_only_the_paths_go_and_none_is_made(home, db_path):
    db_path.unlink()
    planned = make_plan(home)
    assert planned.paths and not planned.rows
    apply_plan(planned, home, db_path)
    assert make_plan(home).empty
    assert database_files(home) == []


def test_a_configured_database_in_a_missing_folder_is_no_database(home):
    (home / "evalwright.db").unlink()
    apply_plan(make_plan(home, ALL), home, home / "store/my.db")
    assert make_plan(home, ALL).empty
    assert not (home / "store").exists()


# The rows


@EVERY_PLAN
def test_the_planned_rows_go_and_all_others_keep_their_values(home, db_path, flags):
    before, planned = read_rows(db_path), make_plan(home, flags)
    assert planned.rows
    apply_plan(planned, home, db_path)
    after = read_rows(db_path)
    assert after == without(before, planned) | {"audit": []}
    assert after["selftests"] == before["selftests"] != []
    kinds = [row["kind"] for row in after["identities"] if row["task_id"] is None]
    assert ("user" in kinds) is not flags.all
    assert make_plan(home, flags).empty


def test_keep_fixtures_keeps_what_belongs_to_the_fixture_task(home, db_path):
    before = {folder: tree(home / folder) for folder in FIXTURE_FOLDERS}
    apply_plan(make_plan(home, KEEP), home, db_path)

    assert {folder: tree(home / folder) for folder in FIXTURE_FOLDERS} == before
    assert (home / "evals/1/baseline.json").read_bytes() == b"{}\n"
    assert query(db_path, "SELECT id FROM tasks") == [(2,)]
    assert query(db_path, "SELECT id FROM attempts") == [(21,)]
    assert query(db_path, "SELECT attempt_id FROM grader_results") == [(21,)]
    assert query(db_path, "SELECT id FROM eval_runs ORDER BY id") == [(1,), (2,)]
    assert query(db_path, "SELECT id FROM approvals WHERE kind = 'baseline_update'") == [(7,)]
    assert sorted(path.name for path in (home / "tasks").iterdir()) == ["2"]
    assert sorted(path.name for path in (home / "evidence").iterdir()) == ["u21"]


@EVERY_PLAN
def test_audit_is_empty_and_still_append_only(home, db_path, add_audit, flags):
    assert query(db_path, "SELECT count(*) FROM audit") == [(1,)]
    apply_plan(make_plan(home, flags), home, db_path)

    assert query(db_path, "SELECT * FROM audit") == []
    triggers = query(db_path, "SELECT name FROM sqlite_master WHERE type = 'trigger'")
    assert {("audit_no_update",), ("audit_no_delete",)} <= set(triggers)
    assert query(db_path, "PRAGMA foreign_key_check") == []
    assert query(db_path, "PRAGMA integrity_check") == [("ok",)]

    add_audit((None, {}))
    assert query(db_path, "SELECT seq, prev_hash FROM audit") == [(1, "0" * 64)]
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        query(db_path, "DELETE FROM audit")


def test_task_ids_start_again_at_1_with_a_free_folder(home, db_path, clock: FakeClock):
    apply_plan(make_plan(home), home, db_path)
    assert list((home / "tasks").iterdir()) == list((home / "evidence").iterdir()) == []
    (home / "tasks/1").mkdir()
    with closing(db.connect(db_path)) as conn:
        task_id = SqliteStore(conn, clock).insert_task(
            owner="user",
            class_="research",
            template="research",
            spec_path="tasks/1/spec.md",
            spec_sha256="ab" * 32,
            label=TaskLabel.PUBLIC,
        )
    assert task_id == 1


# The files of the database


def test_rows_that_a_killed_writer_left_in_the_wal_are_kept(home, db_path, short_tmp):
    crashed = short_tmp / "crashed"
    crashed.mkdir()
    with closing(db.connect(db_path)) as conn:
        conn.execute("UPDATE selftests SET policy_hash = 'only in the wal'")
        conn.commit()
        for name in database_files(home):
            shutil.copy(home / name, crashed / name)
    assert (crashed / "evalwright.db-wal").stat().st_size
    for name in database_files(crashed):
        shutil.copy(crashed / name, home / name)
    # Without the -wal, the change isn't there.
    (crashed / "evalwright.db-wal").unlink()
    assert query(crashed / "evalwright.db", "SELECT policy_hash FROM selftests") == [("h",)]

    apply_plan(make_plan(home), home, db_path)
    assert database_files(home) == ["evalwright.db"]
    assert query(db_path, "SELECT policy_hash FROM selftests") == [("only in the wal",)]
    assert query(db_path, "SELECT * FROM tasks") == []


def test_a_linked_database_is_replaced_where_it_is_and_keeps_its_mode(home, db_path, short_tmp):
    real = short_tmp / "other/evalwright.db"
    real.parent.mkdir()
    db_path.rename(real)
    db_path.symlink_to(real)
    real.chmod(0o640)
    apply_plan(make_plan(home), home, db_path)
    assert db_path.is_symlink()
    assert stat.S_IMODE(real.stat().st_mode) == 0o640
    assert query(real, "SELECT * FROM tasks") == []
    assert database_files(real.parent) == ["evalwright.db"]


def test_a_link_that_is_turned_meanwhile_does_not_change_which_database_goes(
    home, db_path, short_tmp, monkeypatch
):
    real, other = home / "store/real.db", short_tmp / "other.db"
    real.parent.mkdir()
    shutil.copy(db_path, other)
    db_path.rename(real)
    db_path.symlink_to(real)
    before, planned = other.read_bytes(), make_plan(home)

    def then_turn(parent: int, name: str) -> None:
        remove_entry(parent, name)
        db_path.unlink()
        db_path.symlink_to(other)

    monkeypatch.setattr(apply_module, "remove_entry", then_turn)
    apply_plan(planned, home, db_path)
    assert other.read_bytes() == before
    assert query(real, "SELECT * FROM audit") == []


def test_the_old_database_stays_in_wal_mode(home, db_path, monkeypatch):
    """Leaving it writes a -journal. After a kill, the next reset couldn't read the database."""

    def fail(*args: object, **options: object) -> None:
        raise OSError("made to fail")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="made to fail"):
        apply_plan(make_plan(home), home, db_path)
    assert db_path.read_bytes()[18:20] == b"\x02\x02"  # what the file format has for WAL


def test_what_a_killed_reset_left_is_cleared(home, db_path):
    for suffix in ("", "-wal", "-shm", "-journal"):
        (home / f"evalwright.db.new{suffix}").write_bytes(b"left over" * 1000)
    apply_plan(make_plan(home), home, db_path)
    assert database_files(home) == ["evalwright.db"]
    assert make_plan(home).empty


# Failures


def test_a_folder_that_cannot_go_stops_the_reset_and_a_new_plan_completes_it(home, db_path):
    before, planned = read_rows(db_path), make_plan(home)
    data = db_path.read_bytes()
    with pytest.MonkeyPatch.context() as patch:
        fail_at(patch, "u101")
        with pytest.raises(OSError, match="made to fail"):
            apply_plan(planned, home, db_path)
    assert before["audit"] and read_rows(db_path) == before
    assert db_path.read_bytes() == data
    assert not (home / "tasks/1").exists()
    left = list(planned.paths[planned.paths.index("evidence/u101") :])
    assert len(left) > 1

    again = make_plan(home)
    assert list(again.paths) == left
    assert again.rows == planned.rows
    apply_plan(again, home, db_path)
    assert make_plan(home).empty
    assert read_rows(db_path) == without(before, planned) | {"audit": []}


def test_the_config_goes_only_after_the_database_is_rebuilt(home, db_path, monkeypatch):
    fail_at(monkeypatch, "config.yaml")
    with pytest.raises(OSError, match="made to fail"):
        apply_plan(make_plan(home, ALL), home, db_path)
    left = make_plan(home, ALL)
    assert not left.rows
    assert list(left.paths) == HOME_FILES


@pytest.mark.parametrize("step", ["fsync", "replace"])
def test_a_rebuild_that_fails_keeps_every_old_row(home, db_path, step):
    def fail(*args: object, **options: object) -> None:
        raise OSError("made to fail")

    named = home / "store/evalwright.db"
    named.parent.mkdir()
    db_path.rename(named)
    (home / "config.yaml").write_text(f"db: {named}\n", encoding="utf-8")
    before, files = read_rows(named), [(home / name).read_bytes() for name in HOME_FILES]
    planned = make_plan(home, ALL)
    assert planned.rows
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, step, fail)
        with pytest.raises(OSError, match="made to fail"):
            apply_plan(planned, home, named)
    assert read_rows(named) == before
    assert database_files(named.parent) == ["evalwright.db"]
    assert [(home / name).read_bytes() for name in HOME_FILES] == files

    again = make_plan(home, ALL)
    assert again.rows == planned.rows
    apply_plan(again, home, named)
    assert make_plan(home, ALL).empty
    assert read_rows(named) == without(before, planned) | {"audit": []}


def test_a_database_that_is_still_open_elsewhere_is_not_replaced(home, db_path):
    before, planned = read_rows(db_path), make_plan(home)
    with closing(db.connect(db_path)) as conn:
        conn.execute("SELECT * FROM tasks").fetchall()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            apply_plan(planned, home, db_path)
    assert read_rows(db_path) == before
    assert "evalwright.db.new" not in database_files(home)


def test_a_plan_that_leaves_a_dangling_reference_changes_no_row(home, db_path):
    before, planned = read_rows(db_path), make_plan(home)
    broken = ResetPlan(rows=tuple(row for row in planned.rows if row.table != "gates"), paths=())
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        apply_plan(broken, home, db_path)
    assert read_rows(db_path) == before
    assert database_files(home) == ["evalwright.db"]
