"""``connect`` sets the pragmas; ``migrate`` applies each migration whole or not at all."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from evalwright import SCHEMA_VERSION
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.store import db

AUDIT_INSERT = (
    "INTO audit (seq, at, task_id, actor, action, meta, prev_hash, hash) "
    "VALUES (1, 0, 1, 'core', 'queued', '{}', 'p', 'h')"
)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "evalwright.db"


@pytest.fixture
def conn(path: Path) -> Iterator[sqlite3.Connection]:
    """A connection to a new, empty database file."""
    connection = db.connect(path)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def migrations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty folder that ``migrate`` reads its migrations from."""
    folder = tmp_path / "migrations"
    folder.mkdir()
    monkeypatch.setattr(db, "MIGRATIONS", folder)
    return folder


def _schema(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute("SELECT * FROM sqlite_master ORDER BY type, name").fetchall()


def _versions(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute("SELECT version FROM schema_version").fetchall()


@pytest.mark.parametrize(
    ("pragma", "value"),
    [
        ("journal_mode", "wal"),
        ("foreign_keys", 1),
        ("recursive_triggers", 1),
        ("busy_timeout", 5000),
    ],
)
def test_connect_sets_the_pragmas(conn, pragma, value):
    assert conn.execute(f"PRAGMA {pragma}").fetchone() == (value,)


def test_connect_refuses_an_old_sqlite_and_creates_no_file(path, monkeypatch):
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.36.0")
    with pytest.raises(EvalwrightError) as raised:
        db.connect(path)
    assert raised.value.code == ErrorCode.SCHEMA_MISMATCH
    assert not path.exists()


def test_connect_accepts_the_oldest_supported_sqlite(path, monkeypatch):
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.37.0")
    db.connect(path).close()


def test_migrate_brings_a_new_file_to_the_newest_version(conn, path):
    assert db.migrate(conn) == SCHEMA_VERSION
    assert _versions(conn) == [(SCHEMA_VERSION,)]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    other = db.connect(path)  # committed, so another connection sees it
    try:
        assert _versions(other) == [(SCHEMA_VERSION,)]
    finally:
        other.close()


def test_version_two_keeps_a_self_test_and_adds_an_empty_column(conn, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(db, "SCHEMA_VERSION", 1)
        assert db.migrate(conn) == 1
    row = (7, "claude-max", "1.2.3", "ab" * 32, "subscription_login", 1, "cd" * 32, 0.5, 1000)
    conn.execute("INSERT INTO selftests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    conn.commit()
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    assert db.migrate(conn) == 2
    assert _versions(conn) == [(2,)]
    selected = conn.execute("SELECT * FROM selftests")
    assert selected.description[-1][0] == "endpoint_sha256"
    assert selected.fetchall() == [(*row, None)]


def test_version_three_keeps_an_attempt_and_adds_an_empty_column(conn, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(db, "SCHEMA_VERSION", 2)
        assert db.migrate(conn) == 2
    conn.execute(
        "INSERT INTO tasks (id, owner, class, template, spec_path, spec_sha256, label, state, "
        "created_at) VALUES (7, 'user', 'research', 'research', 'spec.md', ?, 'public', 'failed', "
        "0)",
        ("a" * 64,),
    )
    conn.execute(
        "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, state, "
        "started_at, evidence_dir) VALUES (41, 'uid-1', 7, 1, 'fake', 'fake', '1', 'error', 0, 'e')"
    )
    conn.commit()
    [row] = conn.execute("SELECT * FROM attempts").fetchall()
    monkeypatch.setattr(db, "SCHEMA_VERSION", 3)
    assert db.migrate(conn) == 3
    assert _versions(conn) == [(3,)]
    selected = conn.execute("SELECT * FROM attempts")
    assert selected.description[-1][0] == "selftest_id"
    assert selected.fetchall() == [(*row, None)]
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute("UPDATE attempts SET selftest_id = 1")  # there is no such self-test


def test_a_second_migrate_changes_nothing(conn):
    db.migrate(conn)
    before = _schema(conn), _versions(conn)
    assert db.migrate(conn) == SCHEMA_VERSION
    assert (_schema(conn), _versions(conn)) == before


def test_migrate_keeps_the_connections_transaction_mode(conn):
    mode = conn.autocommit
    db.migrate(conn)
    assert conn.autocommit == mode
    assert not conn.in_transaction


def test_migrate_skips_a_migration_another_connection_just_ran(conn, path, monkeypatch):
    stored_version = db._stored_version

    def then_another_migrates(connection: sqlite3.Connection) -> int:
        """The version as read just before another connection migrates the same file."""
        version = stored_version(connection)
        monkeypatch.setattr(db, "_stored_version", stored_version)
        other = db.connect(path)
        try:
            db.migrate(other)
        finally:
            other.close()
        return version

    monkeypatch.setattr(db, "_stored_version", then_another_migrates)
    assert db.migrate(conn) == SCHEMA_VERSION
    assert _versions(conn) == [(SCHEMA_VERSION,)]


def test_migrate_refuses_a_newer_database(conn):
    db.migrate(conn)
    conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION + 1,))
    conn.commit()
    before = _schema(conn)
    with pytest.raises(EvalwrightError) as raised:
        db.migrate(conn)
    assert raised.value.code == ErrorCode.SCHEMA_MISMATCH
    assert _schema(conn) == before
    assert _versions(conn) == [(SCHEMA_VERSION + 1,)]


def test_a_failing_first_migration_leaves_the_file_empty(conn, migrations):
    (migrations / "0001_bad.sql").write_text("CREATE TABLE first (a);\nNOT SQL;\n")
    with pytest.raises(sqlite3.OperationalError, match="syntax error"):
        db.migrate(conn)
    assert _schema(conn) == []
    assert not conn.in_transaction


def test_a_failing_later_migration_keeps_the_version_before_it(conn, migrations, monkeypatch):
    (migrations / "0001_good.sql").write_text(
        "CREATE TABLE schema_version (version INTEGER NOT NULL) STRICT;\n"
        "INSERT INTO schema_version VALUES (1);\n"
    )
    bad = migrations / "0002_bad.sql"
    bad.write_text("CREATE TABLE first (a);\nNOT SQL;\nUPDATE schema_version SET version = 2;\n")
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    with pytest.raises(sqlite3.OperationalError, match="syntax error"):
        db.migrate(conn)
    assert [row[1] for row in _schema(conn)] == ["schema_version"]
    assert _versions(conn) == [(1,)]

    bad.write_text("CREATE TABLE first (a);\nUPDATE schema_version SET version = 2;\n")
    assert db.migrate(conn) == 2
    assert _versions(conn) == [(2,)]


def test_a_migration_that_does_not_set_its_version_is_rolled_back(conn, migrations):
    (migrations / "0001_forgot.sql").write_text("CREATE TABLE first (a);\n")
    with pytest.raises(RuntimeError, match="0001_forgot.sql did not set schema_version to 1"):
        db.migrate(conn)
    assert _schema(conn) == []


@pytest.mark.parametrize(
    "change",
    [
        f"INSERT OR REPLACE {AUDIT_INSERT}".replace("'core'", "'user'"),
        "UPDATE audit SET actor = 'user'",
        "DELETE FROM audit",
    ],
)
def test_an_audit_row_cannot_be_replaced_changed_or_deleted(conn, change):
    db.migrate(conn)
    conn.execute(f"INSERT {AUDIT_INSERT}")
    conn.commit()
    before = conn.execute("SELECT * FROM audit").fetchall()
    with pytest.raises(sqlite3.IntegrityError, match="audit is append-only"):
        conn.execute(change)
    assert conn.execute("SELECT * FROM audit").fetchall() == before


def test_a_label_for_a_missing_task_is_refused(conn, path):
    db.migrate(conn)
    other = db.connect(path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            other.execute(
                "INSERT INTO labels (task_id, to_label, reason, at) "
                "VALUES (99, 'public', 'derived', 0)"
            )
    finally:
        other.close()
