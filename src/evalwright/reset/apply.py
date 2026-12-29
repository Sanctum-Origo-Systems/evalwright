"""Carry out a reset plan: delete its folders, then rebuild the database without its rows.

``audit`` is append-only, so a reset can't empty it in place. It makes a new database with the rows
that stay, and puts that in the place of the old one.
"""

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from evalwright.reset.export import _sync_folder
from evalwright.reset.plan import HOME_FILES, ResetPlan
from evalwright.retention.remove import remove_entry
from evalwright.store import db
from evalwright.store.repo import transaction

# The new database gets these from the migrations. ``audit`` stays empty.
_NOT_COPIED = ("audit", "schema_version")


def apply_plan(planned: ResetPlan, home: Path, db_path: Path) -> None:
    """Delete the planned paths and rows. Without a database, only the paths, and none is made.

    The caller has stopped the daemon, checked the plan, the leases and that the paths are in the
    home, and verified the audit export.

    The paths go in plan order, a symlink as itself. The database is replaced after the last folder
    and before the first of ``HOME_FILES``: the config may name it. Any error ends the reset and is
    raised. Until the database is replaced, it keeps all its rows. A new plan then does the rest.
    """
    home = Path(os.path.realpath(home))  # remove_entry refuses a parent that is a link
    for path in planned.paths:
        if path not in HOME_FILES:
            _remove(home, path)
    _rebuild(planned, Path(os.path.realpath(db_path)))  # a link to the database stays
    for path in planned.paths:
        if path in HOME_FILES:
            _remove(home, path)


def _remove(home: Path, path: str) -> None:
    folder, _, name = path.rpartition("/")
    remove_entry(home / folder, name)


def _rebuild(planned: ResetPlan, database: Path) -> None:
    """Replace the database, if there is one, with a new one that has only the rows that stay."""
    try:
        database.stat()
    except FileNotFoundError:
        return
    # Always the same name, so that a reset clears what a killed one left.
    new = database.with_name(f"{database.name}.new")
    _unlink_database(new)
    try:
        os.close(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        _copy_kept_rows(planned, database, new)
        shutil.copymode(database, new)
        # SQLite would apply an old -wal to the new database. What was in it is in the file by now.
        _unlink_logs(database)
        _sync_folder(database.parent)
        os.replace(new, database)
    except BaseException:
        _unlink_database(new)
        raise
    _sync_folder(database.parent)


def _copy_kept_rows(planned: ResetPlan, old: Path, new: Path) -> None:
    """Fill the new database. In the end neither file needs its ``-wal`` any more."""
    gone = {(row.table, row.key) for row in planned.rows}
    with closing(db.connect(new)) as conn:
        db.migrate(conn)
        conn.create_function("is_planned", -1, lambda table, *key: (table, key) in gone)
        conn.execute("ATTACH DATABASE ? AS old", (str(old),))
        # Moves what is in the -wal to the file. Fails if another connection has the database open.
        conn.execute("PRAGMA old.journal_mode = DELETE")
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


def _unlink_database(database: Path) -> None:
    database.unlink(missing_ok=True)
    _unlink_logs(database)


def _unlink_logs(database: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{database}{suffix}").unlink(missing_ok=True)
