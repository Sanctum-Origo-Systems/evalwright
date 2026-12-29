"""The audit export: every ``audit`` row in a file, checked before a reset deletes anything.

Neither function changes the database. ``verify_export`` relies on nothing that ``write_export``
had in memory: it reads the file back from disk, and the table again.
"""

import contextlib
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path

from evalwright.core.clock import Clock
from evalwright.core.types import AuditEvent
from evalwright.security.signing import canonical
from evalwright.store.repo import FIRST_PREV_HASH, audit_hash

_COLUMNS = tuple(field.name for field in fields(AuditEvent))


class ExportVerificationError(Exception):
    """The export isn't a whole and valid copy of the audit table. The message has no row data."""


def write_export(db_path: Path, home: Path, clock: Clock) -> Path:
    """Write every ``audit`` row to a new file in the home's ``reset-exports/``; return its path.

    One canonical JSON object per line, in ``seq`` order. The file and its folders are synced to
    disk, because a reset deletes rows once the export is verified. Raises ``FileExistsError`` if
    there is already an export of this second, and leaves that file as it is. Any other failure
    raises ``OSError`` or ``sqlite3.Error`` and leaves no file.
    """
    data = b"".join(line + b"\n" for line in _table_lines(db_path))
    stamp = datetime.fromtimestamp(clock.now(), UTC).strftime("%Y%m%dT%H%M%SZ")
    path = home / "reset-exports" / f"audit-{stamp}.jsonl"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with open(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        for folder in (path.parent, home):
            _sync_folder(folder)
    except BaseException:
        with contextlib.suppress(OSError):  # the first error is the one to report
            path.unlink()
        raise
    return path


def verify_export(path: Path, db_path: Path) -> None:
    """Check that the file at ``path`` has a valid hash chain and equals the ``audit`` table.

    Raises ``ExportVerificationError`` if it doesn't, or if the file or the table can't be read.
    """
    try:
        data = path.read_bytes()
    except OSError as error:
        raise ExportVerificationError(f"can't read {path}: {error.strerror}") from error
    # Every line ends with a newline, so nothing follows the last one.
    *lines, rest = data.split(b"\n")
    if rest:
        raise ExportVerificationError(f"{path} is cut off: its last line has no end")
    _check_chain(path, lines)
    try:
        table = _table_lines(db_path)
    except sqlite3.Error as error:  # its message can quote a value
        raise ExportVerificationError(f"can't read the audit table of {db_path}") from error
    if len(lines) != len(table):
        raise ExportVerificationError(
            f"{path} has {len(lines)} rows and the audit table has {len(table)}"
        )
    # As bytes, because 1, 1.0 and true are equal once parsed.
    for number, (line, expected) in enumerate(zip(lines, table, strict=True), start=1):
        if line != expected:
            raise ExportVerificationError(f"{path} line {number} differs from the audit table")


def _check_chain(path: Path, lines: list[bytes]) -> None:
    """Raise unless the lines are a chain as SPEC.md#schema-audit defines it, from ``seq`` 1."""
    prev_hash = FIRST_PREV_HASH
    for number, line in enumerate(lines, start=1):
        try:
            row = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError) as error:  # RecursionError: nested too deeply
            raise ExportVerificationError(f"{path} line {number} isn't valid JSON") from error
        if not isinstance(row, dict) or row.keys() != set(_COLUMNS):
            raise ExportVerificationError(f"{path} line {number} doesn't have the audit columns")
        if row["seq"] != number:
            raise ExportVerificationError(f"{path} line {number} doesn't have seq {number}")
        if row["prev_hash"] != prev_hash:
            raise ExportVerificationError(f"{path} line {number} doesn't follow the row before it")
        stored = row.pop("hash")
        try:
            valid = stored == audit_hash(row)
        except (ValueError, RecursionError):  # ValueError: a lone surrogate has no UTF-8
            valid = False
        if not valid:
            raise ExportVerificationError(f"{path} line {number} doesn't match its hash")
        prev_hash = stored


def _table_lines(db_path: Path) -> list[bytes]:
    """The canonical JSON of every ``audit`` row, in ``seq`` order, without line ends."""
    # Read-only, so SQLite doesn't create a database that is missing.
    uri = f"{db_path.absolute().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM audit ORDER BY seq")
        return [canonical(dict(zip(_COLUMNS, row, strict=True))) for row in rows]


def _sync_folder(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
