"""The audit export: a new file with every row, and a check that no changed file passes."""

import hashlib
import json
import os
import resource
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest

from evalwright.core.clock import FakeClock
from evalwright.reset.export import ExportVerificationError, verify_export, write_export
from evalwright.store import db

NAME = "audit-20270102T030405Z.jsonl"  # the time of the ``clock`` fixture
COLUMNS = ("seq", "at", "task_id", "actor", "action", "meta", "prev_hash", "hash")
EVENTS = (
    (1, {"n": 1}),
    (None, {"note": "prüfung ✓ \u2028 日本"}),
    (2, {}),
    (1, {"list": [1, None], "a": "line\nbreak"}),
)


def canonical(row: dict) -> bytes:
    text = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text.encode("utf-8")


def rehash(rows: list[dict], start: int) -> None:
    """Make the chain valid again from ``rows[start]`` on."""
    for place in range(start, len(rows)):
        row = rows[place]
        row["prev_hash"] = rows[place - 1]["hash"] if place else "0" * 64
        rest = {name: value for name, value in row.items() if name != "hash"}
        row["hash"] = hashlib.sha256(row["prev_hash"].encode() + canonical(rest)).hexdigest()


def read_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def write_rows(path: Path, rows: list[dict]) -> None:
    path.write_bytes(b"".join(canonical(row) + b"\n" for row in rows))


def audit_rows(db_path: Path) -> list[dict]:
    with closing(sqlite3.connect(db_path)) as conn:
        found = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM audit ORDER BY seq")
        return [dict(zip(COLUMNS, row, strict=True)) for row in found]


def insert_raw(db_path: Path, row: dict) -> None:
    """Add an ``audit`` row as given, whether or not it fits the chain."""
    with closing(db.connect(db_path)) as conn:
        marks = ", ".join(f":{name}" for name in COLUMNS)
        conn.execute(f"INSERT INTO audit ({', '.join(COLUMNS)}) VALUES ({marks})", row)
        conn.commit()


def contents(home: Path) -> tuple[list[str], dict[str, bytes]]:
    """The whole database as SQL, and every other entry of the home but the exports."""
    with closing(sqlite3.connect(home / "evalwright.db")) as conn:
        dump = list(conn.iterdump())
    entries = {
        str(path.relative_to(home)): path.read_bytes() if path.is_file() else b""
        for path in home.rglob("*")
        if not path.name.startswith("evalwright.db") and "reset-exports" not in path.parts
    }
    return dump, entries


@pytest.fixture(autouse=True)
def _home_stays_as_it_is(request: pytest.FixtureRequest) -> Iterator[Callable[[], None]]:
    """After every test, the database and the folders are what they were before the calls.

    A test that changes the database itself calls the fixture's value after its change.
    """
    home = request.getfixturevalue("home")
    before = [contents(home)]

    def again() -> None:
        before[0] = contents(home)

    yield again
    assert contents(home) == before[0]


@pytest.fixture
def filled(add_audit, _home_stays_as_it_is) -> None:
    """``EVENTS`` in the audit table."""
    add_audit(*EVENTS)
    _home_stays_as_it_is()


@pytest.fixture
def export(filled, db_path: Path, home: Path, clock: FakeClock) -> Path:
    """An export of ``EVENTS`` that verifies."""
    path = write_export(db_path, home, clock)
    verify_export(path, db_path)
    return path


def test_the_export_has_every_row_in_order_and_verifies(filled, db_path, home, clock):
    path = write_export(db_path, home, clock)

    assert path == home / "reset-exports" / NAME
    rows = audit_rows(db_path)
    assert [row["seq"] for row in rows] == [1, 2, 3, 4]
    assert [row["task_id"] for row in rows] == [1, None, 2, 1]
    assert path.read_bytes() == b"".join(canonical(row) + b"\n" for row in rows)
    assert "prüfung ✓" in path.read_text(encoding="utf-8")
    assert verify_export(path, db_path) is None


def test_the_folder_and_the_file_are_made_for_the_owner_only(filled, db_path, home, clock):
    assert not (home / "reset-exports").exists()
    path = write_export(db_path, home, clock)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_later_export_is_a_second_file(export, db_path, home, clock):
    before = export.read_bytes()
    clock.advance(1)
    second = write_export(db_path, home, clock)
    assert second.name == "audit-20270102T030406Z.jsonl"
    assert second.read_bytes() == export.read_bytes() == before


def test_an_existing_file_is_never_overwritten(filled, db_path, home, clock):
    existing = home / "reset-exports" / NAME
    existing.parent.mkdir()
    existing.write_bytes(b"an earlier export\n")
    with pytest.raises(FileExistsError):
        write_export(db_path, home, clock)
    assert existing.read_bytes() == b"an earlier export\n"


def test_a_write_that_fails_partway_raises_and_leaves_no_file(
    add_audit, db_path, home, clock, _home_stays_as_it_is
):
    add_audit((1, {"long": "x" * 1_000_000}))
    _home_stays_as_it_is()
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    # Python ignores SIGXFSZ, so a write over the limit is cut short and the next one fails. The
    # limit leaves room for SQLite's -shm.
    resource.setrlimit(resource.RLIMIT_FSIZE, (500_000, hard))
    try:
        with pytest.raises(OSError, match="File too large"):
            write_export(db_path, home, clock)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    assert list((home / "reset-exports").iterdir()) == []


def test_a_failed_sync_raises_and_leaves_no_file(filled, db_path, home, clock, monkeypatch):
    def fail(fd: int) -> None:
        raise OSError("no sync")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="no sync"):
        write_export(db_path, home, clock)
    assert list((home / "reset-exports").iterdir()) == []


def test_an_export_location_that_is_no_folder_raises(filled, db_path, home, clock):
    (home / "reset-exports").write_bytes(b"a file")
    with pytest.raises(OSError):
        write_export(db_path, home, clock)
    assert (home / "reset-exports").read_bytes() == b"a file"


def test_a_missing_database_raises_and_is_not_created(home, clock):
    missing = home / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        write_export(missing, home, clock)
    assert not missing.exists()
    assert not (home / "reset-exports").exists()


def test_an_empty_table_gives_an_empty_file_that_verifies(db_path, home, clock):
    path = write_export(db_path, home, clock)
    assert path.read_bytes() == b""
    verify_export(path, db_path)


def add_line(data: bytes) -> bytes:
    """One more row, correctly chained."""
    rows = [json.loads(line) for line in data.splitlines()]
    rows.append(rows[-1] | {"seq": len(rows) + 1})
    rehash(rows, len(rows) - 1)
    return data + canonical(rows[-1]) + b"\n"


def swap_lines(data: bytes) -> bytes:
    first, second, third, *rest = data.splitlines(keepends=True)
    return b"".join([first, third, second, *rest])


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda data: b"".join(data.splitlines(True)[:-1]), id="last-line-removed"),
        pytest.param(lambda data: b"".join(data.splitlines(True)[1:]), id="first-line-removed"),
        pytest.param(lambda data: b"", id="emptied"),
        pytest.param(lambda data: data[:-20], id="cut-off-mid-json"),
        pytest.param(lambda data: data[:-20] + b"\n", id="cut-off-mid-json-with-line-end"),
        pytest.param(lambda data: data[:-1], id="last-line-end-removed"),
        pytest.param(add_line, id="line-added"),
        pytest.param(lambda data: data + data.splitlines(True)[-1], id="last-line-repeated"),
        pytest.param(lambda data: data + b"\n", id="blank-line-added"),
        pytest.param(swap_lines, id="lines-swapped"),
        pytest.param(lambda data: data.replace(b'"seq":1,', b'"seq": 1,'), id="not-canonical"),
        pytest.param(lambda data: b"not json\n" + data, id="not-json"),
        pytest.param(lambda data: b"\xff\n" + data, id="not-utf-8"),
        pytest.param(lambda data: b"[]\n" + data, id="not-an-object"),
        pytest.param(lambda data: b"[" * 200_000 + b"\n" + data, id="nested-too-deeply"),
        pytest.param(
            lambda data: data.replace(b'"actor":"user"', b'"actor":"\\ud800"', 1),
            id="lone-surrogate",
        ),
    ],
)
def test_a_changed_file_does_not_verify(export, db_path, change):
    data = export.read_bytes()
    changed = change(data)
    assert changed != data
    export.write_bytes(changed)
    with pytest.raises(ExportVerificationError):
        verify_export(export, db_path)


@pytest.mark.parametrize("place", [0, 1, 3])
@pytest.mark.parametrize("column", COLUMNS)
def test_an_altered_field_does_not_verify(export, db_path, column, place):
    rows = read_rows(export)
    value = rows[place][column]
    rows[place][column] = value + "0" if isinstance(value, str) else (value or 0) + 1
    write_rows(export, rows)
    with pytest.raises(ExportVerificationError):
        verify_export(export, db_path)


@pytest.mark.parametrize("column", COLUMNS)
def test_a_row_without_a_column_does_not_verify(export, db_path, column):
    rows = read_rows(export)
    del rows[1][column]
    write_rows(export, rows)
    with pytest.raises(ExportVerificationError, match="line 2 doesn't have the audit columns"):
        verify_export(export, db_path)


@pytest.mark.parametrize(
    ("column", "value"),
    [("at", 5), ("task_id", 7), ("task_id", True), ("actor", "core"), ("meta", "{}"), ("seq", 1.0)],
)
def test_an_altered_row_with_a_valid_chain_does_not_verify(export, db_path, column, value):
    rows = read_rows(export)
    rows[0][column] = value
    rehash(rows, 0)
    write_rows(export, rows)
    with pytest.raises(ExportVerificationError, match="line 1 differs from the audit table"):
        verify_export(export, db_path)


@pytest.mark.parametrize(
    ("change", "valid_hash", "problem"),
    [
        ({"hash": "ab" * 32}, False, "line 5 doesn't match its hash"),
        ({"seq": 6}, True, "line 5 doesn't have seq 5"),
        ({"prev_hash": "ab" * 32}, True, "line 5 doesn't follow the row before it"),
    ],
)
def test_a_broken_chain_in_the_table_does_not_verify(
    filled, db_path, home, clock, _home_stays_as_it_is, change, valid_hash, problem
):
    last = audit_rows(db_path)[-1]
    row = last | {"seq": 5, "prev_hash": last["hash"]} | change
    if valid_hash:
        rest = {name: value for name, value in row.items() if name != "hash"}
        row["hash"] = hashlib.sha256(row["prev_hash"].encode() + canonical(rest)).hexdigest()
    insert_raw(db_path, row)
    _home_stays_as_it_is()

    path = write_export(db_path, home, clock)
    assert read_rows(path) == audit_rows(db_path)
    with pytest.raises(ExportVerificationError, match=problem):
        verify_export(path, db_path)


def test_a_row_added_after_the_export_does_not_verify(
    export, db_path, add_audit, _home_stays_as_it_is
):
    add_audit((3, {}))
    _home_stays_as_it_is()
    with pytest.raises(ExportVerificationError, match="has 4 rows and the audit table has 5"):
        verify_export(export, db_path)


def test_a_file_that_cannot_be_read_does_not_verify(export, db_path):
    for path in (export.with_name("missing.jsonl"), export.parent):
        with pytest.raises(ExportVerificationError, match="can't read"):
            verify_export(path, db_path)


def test_a_database_that_cannot_be_read_does_not_verify(export, home):
    missing = home / "missing.db"
    with pytest.raises(ExportVerificationError, match="can't read the audit table"):
        verify_export(export, missing)
    assert not missing.exists()
