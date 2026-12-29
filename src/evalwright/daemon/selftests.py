"""The stored self-test results (SPEC.md#harness-adapter-contract).

Rows are only ever added, and only a key's newest one counts.
"""

import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

from evalwright.adapters.base import Harness, SelfTestReport
from evalwright.adapters.claude_settings import needs_sandbox
from evalwright.classes.loader import class_names, class_spec
from evalwright.config.load import Config
from evalwright.security.signing import canonical
from evalwright.store.repo import SqliteStore, _require_transaction, transaction

# For how long ``retry_while_locked`` tries again.
RETRY_SECONDS = 60


class SelfTestKey(NamedTuple):
    """What a self-test vouches for."""

    endpoint: str  # its ID in the config
    harness_version: str
    policy_hash: str
    auth_path: str  # the endpoint's ``auth``
    endpoint_sha256: str  # of its settings, from the function of that name


class NewerFailureError(Exception):
    """A failure for the same key was stored while a passing result waited for its row."""


def endpoint_sha256(harness: str, env: Mapping[str, str]) -> str:
    """The hash of an endpoint's settings: its ``harness`` and its ``env``, empty if it has none.

    Raises ``ValueError``, which holds no value of ``env``, for text that has no UTF-8 form.
    """
    try:
        # dict(): JSON has no form for the read-only mappings of the config.
        data = canonical({"env": dict(env), "harness": harness})
    except UnicodeEncodeError:
        data = None
    if data is None:  # raised out here: the original error holds every value
        raise ValueError("the endpoint's harness or env has text that isn't valid Unicode")
    return hashlib.sha256(data).hexdigest()


def policy_hashes(harness: Harness, classes: Iterable[str]) -> dict[str, str]:
    """The policy hash that a task of each of the classes runs with, by the class's name."""
    tools = {name: class_spec(name).allowed_tools for name in classes}
    return {name: harness.policy_hash(own, needs_sandbox(own)) for name, own in tools.items()}


def expected_settings(
    config: Config, harness: Harness, endpoint_id: object
) -> dict[str, object] | None:
    """What a self-test of the endpoint must have run with to count under ``config``.

    That is the rest of its ``SelfTestKey``, with the policy hash of every class. The harness
    version isn't in it: that is looked up for each task. No value of ``env`` is in it either.
    None if no self-test can count: the endpoint isn't in ``config``, or its settings have no hash.
    """
    for endpoint in config.data["endpoints"]:
        if endpoint["id"] == endpoint_id:
            break
    else:
        return None
    try:
        settings = endpoint_sha256(endpoint["harness"], endpoint.get("env", {}))
    except ValueError:
        return None
    return {
        "auth_path": endpoint["auth"],
        "endpoint_sha256": settings,
        "policy_hashes": policy_hashes(harness, class_names()),
    }


def record(
    store: SqliteStore,
    endpoint: str,
    harness_version: str,
    policy_hash: str,
    auth_path: str,
    endpoint_sha256: str,
    report: SelfTestReport,
    cost_usd: float | None,
    *,
    home: Path,
    after: int | None = None,
) -> None:
    """Save the report as ``<home>/selftest/<its sha256>.json`` and add its row.

    ``home`` is the evalwright home. A ``cost_usd`` of None, which the harness didn't report, is
    stored as NULL. ``after`` is the ``newest_id`` from before the first try: a report that passed
    adds no row, and raises ``NewerFailureError``, if its key has a failing row newer than that.
    """
    data = canonical(json.loads(report.report))
    sha256 = hashlib.sha256(data).hexdigest()
    # The file first, so that no row names a report that isn't there.
    _save(home / "selftest" / f"{sha256}.json", data)
    key = SelfTestKey(endpoint, harness_version, policy_hash, auth_path, endpoint_sha256)
    _add_row(store, key, passed=report.passed, report_sha256=sha256, cost_usd=cost_usd, after=after)


def newest_id(store: SqliteStore) -> int:
    """The ID of the newest row of any key, or 0 if there is none."""
    [newest] = store.conn.execute("SELECT COALESCE(MAX(id), 0) FROM selftests").fetchone()
    return newest


def retry_while_locked(
    store: SqliteStore,
    write: Callable[[], None],
    *,
    wait: Callable[[float], object],
    on_locked: Callable[[], None],
) -> None:
    """Call ``write``, and while the database is locked, again each second for a minute.

    ``write`` must change nothing in the database of ``store`` when it raises. ``on_locked`` is
    called once, before the first ``wait``. Raises the error of the last try, or at once one that
    isn't about a lock.
    """
    try:
        return write()
    except sqlite3.OperationalError as error:
        if not _is_locked(error):
            raise
    on_locked()
    conn, clock = store.conn, store.clock
    deadline = clock.monotonic_ms() + RETRY_SECONDS * 1000
    [timeout] = conn.execute("PRAGMA busy_timeout").fetchone()
    # From here only ``wait`` waits: Ctrl-C has no effect until SQLite's own wait is over.
    conn.execute("PRAGMA busy_timeout = 0")
    try:
        while True:
            wait(1)
            try:
                return write()
            except sqlite3.OperationalError as error:
                if not _is_locked(error) or clock.monotonic_ms() >= deadline:
                    raise
    finally:
        conn.execute(f"PRAGMA busy_timeout = {timeout}")


def _is_locked(error: sqlite3.OperationalError) -> bool:
    # The low byte is the primary code. An error that isn't SQLite's own has no code.
    return getattr(error, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY


def record_sandbox_off(store: SqliteStore, key: SelfTestKey, attempt_id: int) -> None:
    """Add a failing row for ``key``, whose attempt ``attempt_id`` ran without its sandbox."""
    with transaction(store.conn):
        _insert_sandbox_off(store.conn, key, attempt_id, store.clock.now())


def record_sandbox_off_in(conn: sqlite3.Connection, attempt_id: int, *, at: int) -> None:
    """``record_sandbox_off`` as part of the transaction on ``conn`` that ends the attempt.

    The key is that of the row in the attempt's ``selftest_id``, whatever the config and the
    harness are by now. An attempt without one gets no row. Committing is up to the caller.
    Raises ``RuntimeError`` if no transaction is open.
    """
    _require_transaction(conn)
    row = conn.execute(
        "SELECT s.endpoint, s.harness_version, s.policy_hash, s.auth_path, s.endpoint_sha256 "
        "FROM attempts AS a JOIN selftests AS s ON s.id = a.selftest_id WHERE a.id = ?",
        (attempt_id,),
    ).fetchone()
    if row is not None:
        _insert_sandbox_off(conn, SelfTestKey(*row), attempt_id, at)


def latest_passed(store: SqliteStore, key: SelfTestKey) -> bool:
    """Whether the newest row for exactly this key passed. False if there is none."""
    return passing_id(store, key) is not None


def passing_id(store: SqliteStore, key: SelfTestKey) -> int | None:
    """The ID of the newest row for exactly this key, or None if it failed or there is none."""
    # By ID and not by time: a clock that was set back must not hide a later failure.
    row = store.conn.execute(
        "SELECT id, passed FROM selftests WHERE endpoint = ? AND harness_version = ? "
        "AND policy_hash = ? AND auth_path = ? AND endpoint_sha256 = ? ORDER BY id DESC LIMIT 1",
        tuple(key),
    ).fetchone()
    return row[0] if row is not None and row[1] == 1 else None


def _add_row(
    store: SqliteStore,
    key: SelfTestKey,
    *,
    passed: bool,
    report_sha256: str,
    cost_usd: float | None,
    after: int | None = None,
) -> None:
    with transaction(store.conn):
        # In the transaction, so that no failure can be stored between the check and the row.
        if passed and after is not None and _failed_since(store, key, after):
            raise NewerFailureError("a failure for the same key was stored in the meantime")
        _insert(store.conn, key, passed, report_sha256, cost_usd, store.clock.now())


def _insert_sandbox_off(
    conn: sqlite3.Connection, key: SelfTestKey, attempt_id: int, at: int
) -> None:
    report = canonical({"reason": "SANDBOX_OFF", "attempt": attempt_id})
    _insert(conn, key, False, hashlib.sha256(report).hexdigest(), 0, at)


def _insert(
    conn: sqlite3.Connection,
    key: SelfTestKey,
    passed: bool,
    report_sha256: str,
    cost_usd: float | None,
    at: int,
) -> None:
    conn.execute(
        "INSERT INTO selftests (endpoint, harness_version, policy_hash, auth_path, "
        "endpoint_sha256, passed, report_sha256, cost_usd, at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (*key, int(passed), report_sha256, cost_usd, at),
    )


def _failed_since(store: SqliteStore, key: SelfTestKey, after: int) -> bool:
    """Whether exactly this key has a failing row with an ID higher than ``after``."""
    row = store.conn.execute(
        "SELECT 1 FROM selftests WHERE endpoint = ? AND harness_version = ? "
        "AND policy_hash = ? AND auth_path = ? AND endpoint_sha256 = ? AND passed = 0 "
        "AND id > ? LIMIT 1",
        (*key, after),
    ).fetchone()
    return row is not None


def _save(path: Path, data: bytes) -> None:
    """Write the file, with mode 0600, in one step: it appears complete or not at all."""
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with open(fd, "wb") as file:
            file.write(data)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise
