"""Carry out a reset plan: delete its folders, then rebuild the database without its rows.

``audit`` is append-only, so a reset can't empty it in place. It makes a new database with the rows
that stay, and puts that in the place of the old one.
"""

import os
import sqlite3
import stat
from contextlib import closing, suppress
from pathlib import Path

from evalwright.reset.plan import HOME_FILES, ResetPlan
from evalwright.retention.remove import _open, _open_folder, remove_entry
from evalwright.retention.sweep import _is_at, _open_inside
from evalwright.store import db
from evalwright.store.repo import transaction

# The new database gets these from the migrations. ``audit`` stays empty.
_NOT_COPIED = ("audit", "schema_version")


def apply_plan(planned: ResetPlan, home: Path, db_path: Path) -> None:
    """Delete the planned paths and rows. Without a database, only the paths, and none is made.

    The caller has stopped the daemon, checked the plan, the leases and that the paths are in the
    home, and verified the audit export. ``home`` is its real path: a link is an ``OSError``.

    The paths go in plan order, a symlink as itself. The database is replaced after the last folder
    and before the first of ``HOME_FILES``: the config may name it. Any error ends the reset and is
    raised. Until the database is replaced, it keeps all its rows. A new plan then does the rest.

    The home is opened once, and the paths are deleted from there. If something else takes its place
    meanwhile, nothing in that is deleted. The database is replaced only if the open home is still
    the folder at its path, otherwise that is an ``OSError``.
    """
    # A link to the database stays. If it is turned to another file meanwhile, so does that file.
    database = Path(os.path.realpath(db_path))
    with _open_folder(home) as opened:
        for path in planned.paths:
            if path not in HOME_FILES:
                _remove(opened, path)
        _rebuild(planned, opened, home, database)
        for path in planned.paths:
            if path in HOME_FILES:
                _remove(opened, path)


def _remove(home: int, path: str) -> None:
    folder, _, name = path.rpartition("/")
    if not folder:
        remove_entry(home, name)
        return
    with suppress(FileNotFoundError):  # its folder has gone, and the path with it
        with _open_inside(home, folder) as parent:
            remove_entry(parent, name)


def _rebuild(planned: ResetPlan, opened: int, home: Path, database: Path) -> None:
    """Replace the database, if there is one, with a new one that has only the rows that stay."""
    try:
        folder = _open(database.parent)
    except FileNotFoundError:
        folder = None
    try:
        # After the folder is opened, so that it isn't one in what took the home's place. Before
        # the database is looked for: that it's missing there would say nothing about this home.
        _check_home(opened, home)
        if folder is not None:
            _replace(planned, opened, home, folder, database)
    finally:
        if folder is not None:
            os.close(folder)


def _check_home(opened: int, home: Path) -> None:
    if not _is_at(opened, home):
        raise OSError(f"{home} is no longer the folder that the reset has opened")


def _replace(planned: ResetPlan, opened: int, home: Path, folder: int, database: Path) -> None:
    """``_rebuild`` in the open ``folder`` of the database. Only SQLite itself needs the paths."""
    name = database.name
    try:
        mode = stat.S_IMODE(os.stat(name, dir_fd=folder).st_mode)
    except FileNotFoundError:
        return
    # Always the same name, so that a reset clears what a killed one left.
    new = f"{name}.new"
    _unlink_database(folder, new)
    try:
        os.close(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder))
        _copy_kept_rows(planned, database, database.with_name(new))
        _check_home(opened, home)  # otherwise SQLite may have read another database
        os.chmod(new, mode, dir_fd=folder)
        # SQLite would apply an old -wal to the new database. What was in it is in the file by now.
        _unlink_logs(folder, name)
        os.fsync(folder)
        os.replace(new, name, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        _unlink_database(folder, new)
        raise
    os.fsync(folder)


def _copy_kept_rows(planned: ResetPlan, old: Path, new: Path) -> None:
    """Fill the new database. In the end neither file needs its ``-wal`` any more."""
    gone = {(row.table, row.key) for row in planned.rows}
    with closing(db.connect(new)) as conn:
        db.migrate(conn)
        conn.create_function("is_planned", -1, lambda table, *key: (table, key) in gone)
        # For the old database too: fails if another connection has it open, and keeps others out.
        conn.execute("PRAGMA locking_mode = EXCLUSIVE")
        conn.execute("ATTACH DATABASE ? AS old", (os.fsencode(old),))
        # Moves what is in the -wal to the file. Closing does too, but doesn't raise an error.
        # The old database stays in WAL mode: leaving it writes a -journal, and after a kill the
        # next reset couldn't read the database.
        conn.execute("PRAGMA old.wal_checkpoint(TRUNCATE)")
        with transaction(conn):
            # The tables refer to each other, so the foreign keys are checked at the commit.
            conn.execute("PRAGMA defer_foreign_keys = ON")
            for table in _tables(conn):
                _copy_table(conn, table)
        conn.execute("PRAGMA main.journal_mode = DELETE")


def _tables(conn: sqlite3.Connection) -> list[str]:
    """The tables of the old database whose rows are copied."""
    found = conn.execute("SELECT name FROM old.sqlite_master WHERE type = 'table'").fetchall()
    return [name for (name,) in found if name not in _NOT_COPIED and not name.startswith("sqlite_")]


def _copy_table(conn: sqlite3.Connection, table: str) -> None:
    columns = conn.execute("SELECT name, pk FROM pragma_table_info(?, 'old')", (table,)).fetchall()
    names = ", ".join(f'"{name}"' for name, _ in columns)
    # ``pk`` is the column's place in the primary key, from 1, or 0 if it isn't in it.
    places = sorted((place, name) for name, place in columns if place)
    key = ", ".join(f'"{name}"' for _, name in places)
    conn.execute(
        f'INSERT INTO main."{table}" ({names}) SELECT {names} FROM old."{table}" '
        f"WHERE NOT is_planned(?, {key})",
        (table,),
    )


def _unlink_database(folder: int, name: str) -> None:
    _unlink(folder, name)
    _unlink_logs(folder, name)


def _unlink_logs(folder: int, name: str) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        _unlink(folder, f"{name}{suffix}")


def _unlink(folder: int, name: str) -> None:
    with suppress(FileNotFoundError):
        os.unlink(name, dir_fd=folder)
