"""The database file: opening it with the right pragmas and migrating its schema.

SPEC.md#schema-rules sets both.
"""

import sqlite3
from importlib.resources import files
from pathlib import Path

from evalwright import SCHEMA_VERSION
from evalwright.core.errors import ErrorCode, EvalwrightError

MIN_SQLITE = (3, 37)  # the first with STRICT tables
MIGRATIONS = files("evalwright.store") / "migrations"

_PRAGMAS = (
    "PRAGMA busy_timeout = 5000",  # first, so the others wait for a lock too
    "PRAGMA journal_mode = WAL",
    "PRAGMA foreign_keys = ON",
    # Without it, INSERT OR REPLACE skips the delete trigger and could overwrite an audit row.
    "PRAGMA recursive_triggers = ON",
)


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the database at ``path``, creating the file if needed. The schema is ``migrate``'s job.

    Raises ``SCHEMA_MISMATCH``, before touching the file, if SQLite is older than 3.37.
    """
    if tuple(int(part) for part in sqlite3.sqlite_version.split(".")) < MIN_SQLITE:
        raise EvalwrightError(
            ErrorCode.SCHEMA_MISMATCH,
            f"SQLite {sqlite3.sqlite_version} is too old: 3.37 or later is needed",
        )
    conn = sqlite3.connect(path)
    try:
        for pragma in _PRAGMAS:
            conn.execute(pragma)
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    """Bring the schema up to ``SCHEMA_VERSION``, one transaction per migration; return the version.

    Commits any transaction already open on ``conn``. Raises ``SCHEMA_MISMATCH``, changing
    nothing, if the database is newer than this package. A migration that fails is rolled back
    whole, and its error is raised.
    """
    # In the default mode executescript commits before it runs, which would end the transaction
    # that _apply opens. With autocommit on, only the explicit BEGIN, COMMIT and ROLLBACK count.
    mode = conn.autocommit
    conn.autocommit = True
    try:
        while (version := _stored_version(conn)) < SCHEMA_VERSION:
            _apply(conn, version + 1)
    finally:
        conn.autocommit = mode
    if version > SCHEMA_VERSION:
        raise EvalwrightError(
            ErrorCode.SCHEMA_MISMATCH,
            f"the database has schema {version}, newer than this package's {SCHEMA_VERSION}: "
            "upgrade evalwright",
        )
    return version


def _stored_version(conn: sqlite3.Connection) -> int:
    """The version in ``schema_version``, or 0 in a new database."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone():
        return 0
    row = conn.execute("SELECT version FROM schema_version").fetchone()
    return row[0] if row else 0


def _apply(conn: sqlite3.Connection, number: int) -> None:
    """Run migration ``number``, which sets ``schema_version`` itself, in one transaction."""
    [migration] = [m for m in MIGRATIONS.iterdir() if m.name.startswith(f"{number:04d}_")]
    sql = migration.read_text(encoding="utf-8")
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Read again under the write lock: another process may have just run this migration.
        if _stored_version(conn) < number:
            conn.executescript(sql)
            if _stored_version(conn) != number:
                raise RuntimeError(f"{migration.name} did not set schema_version to {number}")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:  # some errors make SQLite roll back by itself
            conn.execute("ROLLBACK")
        raise
