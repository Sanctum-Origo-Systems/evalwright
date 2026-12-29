"""What ``evalwright reset`` reads before it plans: the store's rows and the home's entries.

It changes nothing in the home, so it's for the dry run too, and it may run next to the daemon.
"""

import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import fields
from enum import StrEnum
from pathlib import Path
from typing import get_args

from evalwright import SCHEMA_VERSION
from evalwright.cli.text import one_line
from evalwright.config.load import Config
from evalwright.core.types import TaskLabel
from evalwright.reset.plan import FolderSnapshot, OwnedRow, ResetRefused, StoreSnapshot

READS = 3
"""How often a database that changes while it is read is read, before that is refused."""

# The type of a row, for each table that the planner knows.
_ROW_TYPES: dict[str, type] = {
    field.name: get_args(field.type)[0]
    for field in fields(StoreSnapshot)
    if field.name != "endpoint_labels"
}
# A reset never deletes from these, so the planner doesn't get them.
_KEPT_TABLES = frozenset({"selftests", "audit", "schema_version"})

# The folders of the home whose entries a reset deletes.
_EMPTIED = ("tasks", "evidence", "evals")

_LOCKED = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_PROTOCOL)
_STOP_USER = "stop the program that uses it, then try again"

type _Tables = dict[str, tuple]
"""The rows of each table in ``_ROW_TYPES``."""


def read_snapshots(config: Config, *, timeout: float = 5) -> tuple[StoreSnapshot, FolderSnapshot]:
    """What ``plan`` needs to know of the store and the home folder.

    A missing database has no rows and a missing folder no entries. Next to a database with a
    ``-wal``, SQLite may change or make the ``-shm``. Nothing else changes.

    Raises ``ResetRefused`` if a folder can't be listed or is a link, and if the database is
    damaged, has another schema than this package's, is locked for longer than ``timeout`` seconds
    or changes during each of ``READS`` reads. Also if the database is really in a folder that a
    reset empties, and if there is something to delete in a folder that is no home: one with neither
    a ``config.yaml`` nor the database.
    """
    # The folders come first: a task that is added in between then has its row.
    folders = _read_folders(config.home)
    _check_database_place(config)
    _check_is_home(config, folders)
    tables = _read_store(config.db_path(), timeout)
    labels = frozenset(
        TaskLabel(label) for endpoint in config.data["endpoints"] for label in endpoint["labels"]
    )
    return StoreSnapshot(**tables, endpoint_labels=labels), folders


def _refusal(problem: str, hint: str) -> ResetRefused:
    return ResetRefused(one_line(f"{problem}: {hint}"))


def _read_folders(home: Path) -> FolderSnapshot:
    paths = [f"{folder}/{name}" for folder in _EMPTIED for name in _names(home / folder)]
    paths += [name for name in ("config.yaml", "config.local.yaml") if _is_there(home / name)]
    if "user.key" in _names(home / "keys"):
        paths.append("keys/user.key")
    return FolderSnapshot(tuple(paths))


def _check_database_place(config: Config) -> None:
    """Refuse a database that the reset would delete with the folder it is in."""
    database = config.db_path()
    parents = Path(os.path.realpath(database)).parents
    for name in _EMPTIED:
        folder = config.home / name
        if Path(os.path.realpath(folder)) in parents or any(
            _is_same(parent, folder) for parent in parents
        ):
            raise _refusal(
                f"the database {database} is really in {folder}, which a reset empties",
                "move it to another folder and change db: in the config",
            )


def _is_same(one: Path, other: Path) -> bool:
    """Whether both are the same folder. On macOS, names that differ only in case may be."""
    try:
        return os.path.samefile(one, other)
    except OSError:  # one of them isn't there
        return False


def _check_is_home(config: Config, folders: FolderSnapshot) -> None:
    """Refuse a folder that has something to delete, but that ``--home`` may name by mistake."""
    # exists() follows a link: to ``load``, one that leads nowhere is a missing config.
    if not folders.paths or (config.home / "config.yaml").exists():
        return
    if _file_state(Path(os.path.realpath(config.db_path()))) is None:
        raise _refusal(
            f"the folder {config.home} has neither a config.yaml nor the database, so it may be "
            "no evalwright home",
            "check --home",
        )


def _names(folder: Path) -> list[str]:
    """The names of a folder's entries, none if it's missing. Opens nothing but the folder."""
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return os.listdir(fd)
        finally:
            os.close(fd)
    except FileNotFoundError:
        return []
    except OSError as error:
        raise _refusal(
            f"can't list {folder}: {error.strerror}", "make it a folder that you can read, no link"
        ) from error


def _is_there(path: Path) -> bool:
    """Whether there is an entry at ``path``, a link as itself."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise _refusal(f"can't look at {path}: {error.strerror}", "check its folder") from error
    return True


def _read_store(path: Path, timeout: float) -> _Tables:
    for _ in range(READS):
        # SQLite resolves links too, and keeps the -wal next to the real file.
        real = Path(os.path.realpath(path))
        before = _file_state(real)
        if before is None:
            return dict.fromkeys(_ROW_TYPES, ())
        if _has_wal(real):
            return _read_tables(real, "mode=ro", timeout)
        # With mode=ro alone, SQLite would leave a new -wal and -shm. With immutable it makes no
        # file, but takes no lock either, so whether the file changed is checked here. The -wal
        # comes first: what was written before it went away then shows in the file.
        try:
            tables = _read_tables(real, "mode=ro&immutable=1", timeout)
            if not _has_wal(real) and _file_state(real) == before:
                return tables
        except ResetRefused:
            if not _has_wal(real) and _file_state(real) == before:
                raise
    raise _refusal(f"the database {path} is in use: it changed during {READS} reads", _STOP_USER)


def _has_wal(database: Path) -> bool:
    return os.path.lexists(f"{database}-wal")


def _file_state(database: Path) -> tuple[int, int, int] | None:
    """What changes when the file is written or replaced, or None if there is no file."""
    try:
        status = database.stat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _unreadable(database, error.strerror) from error
    if not stat.S_ISREG(status.st_mode):  # opening a fifo would wait for a writer
        raise _unreadable(database, "it isn't a file")
    return status.st_ino, status.st_size, status.st_mtime_ns


def _unreadable(database: Path, problem: object) -> ResetRefused:
    return _refusal(
        f"can't read the database {database}: {problem}",
        "check that file and its folder, or restore it from a backup",
    )


def _read_tables(database: Path, options: str, timeout: float) -> _Tables:
    """All rows, read in one transaction. ``options`` are those of SQLite's URI."""
    uri = f"{database.as_uri()}?{options}"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)) as conn:
            conn.execute("BEGIN")
            _check_database(conn, database)
            return {table: _read_rows(conn, table, type_) for table, type_ in _ROW_TYPES.items()}
    except sqlite3.Error as error:
        # The low byte is the error, the rest its details. Python's own errors have no code.
        if getattr(error, "sqlite_errorcode", 0) & 0xFF in _LOCKED:
            raise _refusal(f"the database {database} is locked", _STOP_USER) from error
        raise _unreadable(database, error) from error
    except ValueError as error:  # a value that isn't in its enum
        raise _unreadable(database, error) from error


def _check_database(conn: sqlite3.Connection, database: Path) -> None:
    """Refuse a database whose rows can't be trusted, or that has rows the planner won't see."""
    found = {
        name
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        if not name.startswith("sqlite_")
    }
    version = _version(conn, database) if found else 0  # an empty file is a new database
    if version < SCHEMA_VERSION:
        raise _refusal(
            f"the database {database} has schema {version}, older than this package's "
            f"{SCHEMA_VERSION}",
            "run evalwright init, which migrates it",
        )
    if version > SCHEMA_VERSION:
        raise _refusal(
            f"the database {database} has schema {version}, newer than this package's "
            f"{SCHEMA_VERSION}",
            "upgrade evalwright",
        )
    known = _ROW_TYPES.keys() | _KEPT_TABLES
    if missing := known - found:
        raise _unreadable(database, f"it has no table {', '.join(sorted(missing))}")
    if unknown := found - known:
        raise _refusal(
            f"the database {database} has a table that a reset doesn't know: "
            f"{', '.join(sorted(unknown))}",
            "move it to a database of its own",
        )
    if conn.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
        raise _unreadable(database, "SQLite's quick_check found damage")


def _version(conn: sqlite3.Connection, database: Path) -> int:
    match conn.execute("SELECT version FROM schema_version").fetchall():
        case [(int(version),)]:
            return version
    raise _unreadable(database, "it has no schema version")


def _read_rows(conn: sqlite3.Connection, table: str, type_: type) -> tuple:
    if type_ is int:
        return tuple(row_id for (row_id,) in conn.execute(f"SELECT id FROM {table}"))
    if type_ is OwnedRow:
        return _read_owned(conn, table)
    # By name, so that a column with no field changes nothing. ``class_`` is the ``class`` column.
    names = ", ".join(field.name.removesuffix("_") for field in fields(type_))
    enums = [_enum_of(field.type) for field in fields(type_)]
    return tuple(
        type_(
            *(
                value if enum is None or value is None else enum(value)
                for enum, value in zip(enums, row, strict=True)
            )
        )
        for row in conn.execute(f"SELECT {names} FROM {table}")
    )


def _enum_of(annotation: object) -> type[StrEnum] | None:
    """The enum in the type of a field such as ``TaskState`` or ``TaskLabel | None``, if any."""
    for part in get_args(annotation) or (annotation,):
        if issubclass(part, StrEnum):
            return part
    return None


def _read_owned(conn: sqlite3.Connection, table: str) -> tuple[OwnedRow, ...]:
    columns = conn.execute("SELECT name, pk FROM pragma_table_info(?)", (table,)).fetchall()
    # ``pk`` is the column's place in the primary key, from 1, or 0 if it isn't in it.
    key = [name for name, place in sorted(columns, key=lambda column: column[1]) if place]
    names = {name for name, _ in columns}
    owners = [name if name in names else "NULL" for name in ("task_id", "attempt_id")]
    return tuple(
        OwnedRow(row[: len(key)], *row[len(key) :])
        for row in conn.execute(f"SELECT {', '.join([*key, *owners])} FROM {table}")
    )
