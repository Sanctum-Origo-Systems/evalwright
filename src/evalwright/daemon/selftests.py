"""The stored self-test results (SPEC.md#harness-adapter-contract).

Rows are only ever added, and only a key's newest one counts.
"""

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import NamedTuple

from evalwright.adapters.base import SelfTestReport
from evalwright.security.signing import canonical
from evalwright.store.repo import SqliteStore, transaction


class SelfTestKey(NamedTuple):
    """What a self-test vouches for."""

    endpoint: str  # its ID in the config
    harness_version: str
    policy_hash: str
    auth_path: str  # the endpoint's ``auth``


def record(
    store: SqliteStore,
    endpoint: str,
    harness_version: str,
    policy_hash: str,
    auth_path: str,
    report: SelfTestReport,
    cost_usd: float | None,
    *,
    home: Path,
) -> None:
    """Save the report as ``<home>/selftest/<its sha256>.json`` and add its row.

    ``home`` is the evalwright home. A ``cost_usd`` of None, which the harness didn't report, is
    stored as NULL.
    """
    data = canonical(json.loads(report.report))
    sha256 = hashlib.sha256(data).hexdigest()
    # The file first, so that no row names a report that isn't there.
    _save(home / "selftest" / f"{sha256}.json", data)
    key = SelfTestKey(endpoint, harness_version, policy_hash, auth_path)
    _add_row(store, key, passed=report.passed, report_sha256=sha256, cost_usd=cost_usd)


def record_sandbox_off(store: SqliteStore, key: SelfTestKey, attempt_id: int) -> None:
    """Add a failing row for ``key``, whose attempt ``attempt_id`` ran without its sandbox."""
    report = canonical({"reason": "SANDBOX_OFF", "attempt": attempt_id})
    sha256 = hashlib.sha256(report).hexdigest()
    _add_row(store, key, passed=False, report_sha256=sha256, cost_usd=0)


def latest_passed(store: SqliteStore, key: SelfTestKey) -> bool:
    """Whether the newest row for exactly this key passed. False if there is none."""
    # By ID and not by time: a clock that was set back must not hide a later failure.
    row = store.conn.execute(
        "SELECT passed FROM selftests WHERE endpoint = ? AND harness_version = ? "
        "AND policy_hash = ? AND auth_path = ? ORDER BY id DESC LIMIT 1",
        tuple(key),
    ).fetchone()
    return row is not None and row[0] == 1


def _add_row(
    store: SqliteStore,
    key: SelfTestKey,
    *,
    passed: bool,
    report_sha256: str,
    cost_usd: float | None,
) -> None:
    with transaction(store.conn):
        store.conn.execute(
            "INSERT INTO selftests (endpoint, harness_version, policy_hash, auth_path, "
            "passed, report_sha256, cost_usd, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (*key, int(passed), report_sha256, cost_usd, store.clock.now()),
        )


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
