"""Migration 0001 is the schema of SPEC.md#store-schema, and SQLite enforces it as written."""

import re
import sqlite3
from collections.abc import Iterator
from importlib.resources import files
from pathlib import Path

import pytest

SPEC = Path(__file__).resolve().parents[2] / "SPEC.md"
MIGRATION = files("evalwright.store") / "migrations" / "0001_init.sql"


def _spec_sql(spec: str) -> str:
    """Every SQL block under a `Schema:` subsection, in order. Finding none is a failure."""
    subsections = [
        part for part in re.split(r"(?m)^(?=#{1,3} )", spec) if part.startswith("### Schema:")
    ]
    blocks = [
        block
        for part in subsections
        for block in re.findall(r"^```sql\n(.*?)^```", part, re.M | re.S)
    ]
    assert blocks, "no SQL blocks under any `Schema:` subsection"
    return "\n".join(blocks)


def _statements(sql: str) -> list[str]:
    """The statements without comments, each run of whitespace outside a string made one space.

    ``complete_statement`` knows that the semicolons in a string or a trigger body don't end a
    statement. Comments go first, since they hold semicolons and quotes too.
    """
    bare = re.sub(r"('(?:[^']|'')*')|(?:--[^\n]*|\s)+", lambda match: match.group(1) or " ", sql)
    statements, pending = [], ""
    for piece in re.split(r"(?<=;)", bare):
        pending += piece
        if sqlite3.complete_statement(pending):
            statements.append(pending.strip())
            pending = ""
    assert not pending.strip(), f"unfinished statement: {pending}"
    return statements


def _declared() -> set[tuple[str, str]]:
    """The (type, name) of everything SPEC.md's schema creates."""
    declared = set()
    for statement in _statements(_spec_sql(SPEC.read_text(encoding="utf-8"))):
        match = re.match(r"CREATE (?:UNIQUE )?(TABLE|INDEX|TRIGGER) (\w+)", statement)
        assert match, f"not a table, index or trigger: {statement}"
        declared.add((match.group(1).lower(), match.group(2)))
    return declared


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A new database file with the migration applied."""
    connection = sqlite3.connect(tmp_path / "evalwright.db")
    try:
        connection.executescript(MIGRATION.read_text(encoding="utf-8"))
        yield connection
    finally:
        connection.close()


@pytest.fixture
def audit_row(db: sqlite3.Connection) -> tuple:
    """The one row in `audit`, as stored."""
    db.execute(
        "INSERT INTO audit (seq, at, task_id, actor, action, meta, prev_hash, hash) "
        "VALUES (1, 0, 1, 'core', 'queued', '{}', ?, ?)",
        ("0" * 64, "a" * 64),
    )
    db.commit()
    return db.execute("SELECT * FROM audit").fetchone()


def test_migration_is_the_spec_schema_plus_its_version():
    spec = _statements(_spec_sql(SPEC.read_text(encoding="utf-8")))
    migration = _statements(MIGRATION.read_text(encoding="utf-8"))
    assert migration == [*spec, "INSERT INTO schema_version VALUES (1);"]


@pytest.mark.parametrize(
    "spec",
    [
        "",
        "## Store schema\n\n### Schema: rules\n\nNo SQL here.\n",
        "### Schema: rules\n\nProse.\n\n### Other\n\n```sql\nCREATE TABLE t (a);\n```\n",
    ],
)
def test_parity_fails_when_the_spec_has_no_schema_sql(spec):
    with pytest.raises(AssertionError, match="no SQL blocks"):
        _spec_sql(spec)


def test_statements_split_only_where_a_statement_ends():
    sql = """
    CREATE TABLE t (  -- it's one; not two
      a TEXT DEFAULT 'x;  -- y'
    );
    CREATE TRIGGER r BEFORE DELETE ON t
      BEGIN SELECT 1; SELECT RAISE(ABORT, 'no'); END;
    """
    assert _statements(sql) == [
        "CREATE TABLE t ( a TEXT DEFAULT 'x;  -- y' );",
        "CREATE TRIGGER r BEFORE DELETE ON t BEGIN SELECT 1; SELECT RAISE(ABORT, 'no'); END;",
    ]


def test_migration_creates_exactly_what_the_spec_declares(db):
    created = {
        (kind, name)
        for kind, name in db.execute("SELECT type, name FROM sqlite_master")
        if not name.startswith("sqlite_")  # SQLite's automatic objects
    }
    assert created == _declared()


def test_every_table_is_strict(db):
    # table_list columns: schema, name, type, ncol, wr, strict.
    strict = {row[1]: row[5] for row in db.execute("PRAGMA table_list") if row[0] == "main"}
    tables = {name for kind, name in _declared() if kind == "table"}
    assert {name: strict.get(name) for name in tables} == dict.fromkeys(tables, 1)


def test_schema_version_is_one_and_no_foreign_key_is_broken(db):
    assert db.execute("SELECT version FROM schema_version").fetchall() == [(1,)]
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("change", ["UPDATE audit SET actor = 'user'", "DELETE FROM audit"])
def test_audit_refuses_changes_and_keeps_its_row(db, audit_row, change):
    with pytest.raises(sqlite3.IntegrityError, match="audit is append-only"):
        db.execute(change)
    assert db.execute("SELECT * FROM audit").fetchall() == [audit_row]
