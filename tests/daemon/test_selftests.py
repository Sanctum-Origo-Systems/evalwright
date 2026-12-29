"""The stored self-test results (SPEC.md#harness-adapter-contract)."""

import hashlib
import sqlite3
import stat
from contextlib import closing
from functools import partial
from types import MappingProxyType

import pytest

from evalwright.adapters.base import SelfTestReport
from evalwright.core.clock import FakeClock
from evalwright.daemon.selftests import (
    NewerFailureError,
    SelfTestKey,
    endpoint_sha256,
    latest_passed,
    newest_id,
    record,
    record_sandbox_off,
    record_sandbox_off_in,
    retry_while_locked,
)
from evalwright.store import db
from evalwright.store.repo import SqliteStore

KEY = SelfTestKey("claude-max", "1.2.3", "ab" * 32, "subscription_login", "ef" * 32)
PASSING = SelfTestReport(True, '{"probes": [{"name": "é", "held": true}]}', 0.5)
PASSING_BYTES = '{"probes":[{"held":true,"name":"é"}]}'.encode()
FAILING = SelfTestReport(False, '{"probes": [{"name": "é", "held": false}]}', 0.5)


@pytest.fixture
def clock():
    return FakeClock(1000)


@pytest.fixture
def store(tmp_path, clock):
    with closing(db.connect(tmp_path / "evalwright.db")) as conn:
        db.migrate(conn)
        yield SqliteStore(conn, clock)


def rows(store):
    return store.conn.execute(
        "SELECT endpoint, harness_version, policy_hash, auth_path, endpoint_sha256, passed, "
        "report_sha256, cost_usd, at FROM selftests ORDER BY id"
    ).fetchall()


@pytest.mark.parametrize(
    ("env", "settings"),
    [
        ({}, '{"env":{},"harness":"claude_code"}'),
        (
            MappingProxyType({"EXAMPLE_B": "é", "EXAMPLE_A": ""}),  # as the config holds it
            '{"env":{"EXAMPLE_A":"","EXAMPLE_B":"é"},"harness":"claude_code"}',
        ),
    ],
    ids=["no-env", "env"],
)
def test_the_hash_of_an_endpoint_is_that_of_its_canonical_settings(env, settings):
    assert endpoint_sha256("claude_code", env) == hashlib.sha256(settings.encode()).hexdigest()


def test_settings_that_have_no_hash_are_not_in_the_error():
    with pytest.raises(ValueError, match="isn't valid Unicode") as caught:
        endpoint_sha256("claude_code", {"EXAMPLE_KEY": "marker\ud800"})
    # A chained error would still hold the values, even if the traceback doesn't show it.
    assert type(caught.value) is ValueError
    assert (caught.value.__context__, caught.value.__cause__) == (None, None)
    assert "marker" not in str(caught.value)


def test_record_adds_one_row_and_saves_the_canonical_report(store, tmp_path):
    record(store, *KEY, PASSING, 0.25, home=tmp_path)
    [path] = (tmp_path / "selftest").iterdir()  # nothing temporary is left
    assert path.read_bytes() == PASSING_BYTES
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    sha256 = hashlib.sha256(PASSING_BYTES).hexdigest()
    assert path.name == f"{sha256}.json"
    assert rows(store) == [(*KEY, 1, sha256, 0.25, 1000)]


def test_a_failing_report_is_a_row_that_did_not_pass(store, tmp_path):
    record(store, *KEY, FAILING, 0.25, home=tmp_path)
    [row] = rows(store)
    assert row[5] == 0


def test_an_unreported_cost_is_null(store, tmp_path):
    record(store, *KEY, PASSING, None, home=tmp_path)
    [row] = rows(store)
    assert row[7] is None


def test_the_same_report_twice_is_two_rows_and_one_file(store, tmp_path):
    record(store, *KEY, PASSING, 0.25, home=tmp_path)
    record(store, *KEY, PASSING, 0.25, home=tmp_path)
    assert len(rows(store)) == 2
    assert len(list((tmp_path / "selftest").iterdir())) == 1


def test_a_report_that_cannot_be_saved_adds_no_row(store, tmp_path):
    (tmp_path / "selftest").write_text("Not a folder.\n")
    with pytest.raises(OSError):
        record(store, *KEY, PASSING, 0.25, home=tmp_path)
    assert rows(store) == []


def test_another_error_after_a_lock_ends_the_tries(store, tmp_path):
    write = partial(record, store, *KEY, PASSING, 0.25, home=tmp_path)
    timeouts = []

    def wait(seconds):
        timeouts.append(store.conn.execute("PRAGMA busy_timeout").fetchone())
        other.execute("DROP TABLE selftests")
        other.execute("COMMIT")

    store.conn.execute("PRAGMA busy_timeout = 1")  # so that the first try is short
    with closing(db.connect(tmp_path / "evalwright.db")) as other:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            retry_while_locked(store, write, wait=wait, on_locked=lambda: None)
    assert timeouts == [(0,)]  # SQLite's own wait is off meanwhile, and back after it
    assert store.conn.execute("PRAGMA busy_timeout").fetchone() == (1,)


def test_record_sandbox_off_adds_a_free_failing_row(store):
    record_sandbox_off(store, KEY, 7)
    sha256 = hashlib.sha256(b'{"attempt":7,"reason":"SANDBOX_OFF"}').hexdigest()
    assert rows(store) == [(*KEY, 0, sha256, 0.0, 1000)]


def test_the_row_of_an_attempt_is_only_added_in_a_transaction(store):
    with pytest.raises(RuntimeError, match="no open transaction"):
        record_sandbox_off_in(store.conn, 7, at=1000)


def test_only_the_newest_row_counts(store, clock, tmp_path):
    assert latest_passed(store, KEY) is False
    record(store, *KEY, PASSING, 0.25, home=tmp_path)
    assert latest_passed(store, KEY) is True
    clock.advance(60)
    record_sandbox_off(store, KEY, 7)
    assert latest_passed(store, KEY) is False
    clock.advance(60)
    record(store, *KEY, PASSING, 0.25, home=tmp_path)
    assert latest_passed(store, KEY) is True


def test_a_pass_is_not_stored_after_a_newer_failure(store, tmp_path):
    after = newest_id(store)
    assert after == 0
    record_sandbox_off(store, KEY, 7)
    record(store, *KEY, PASSING, 0.25, home=tmp_path)  # a newer pass doesn't undo the failure
    with pytest.raises(NewerFailureError):
        record(store, *KEY, PASSING, 0.25, home=tmp_path, after=after)
    assert [row[5] for row in rows(store)] == [0, 1]
    record(store, *KEY, FAILING, 0.25, home=tmp_path, after=after)
    assert [row[5] for row in rows(store)] == [0, 1, 0]


def test_a_pass_is_stored_after_an_older_failure(store, tmp_path):
    record_sandbox_off(store, KEY, 7)
    record(store, *KEY, PASSING, 0.25, home=tmp_path, after=newest_id(store))
    assert latest_passed(store, KEY) is True


@pytest.mark.parametrize("seconds", [0, -60], ids=["same-second", "clock-set-back"])
def test_the_newest_row_is_the_one_inserted_last(store, clock, tmp_path, seconds):
    record(store, *KEY, PASSING, 0.25, home=tmp_path)
    clock.advance(seconds)
    record_sandbox_off(store, KEY, 7)
    assert latest_passed(store, KEY) is False
    clock.advance(seconds)
    record(store, *KEY, PASSING, 0.25, home=tmp_path)
    assert latest_passed(store, KEY) is True


@pytest.mark.parametrize(
    "other",
    [
        {"endpoint": "other"},
        {"harness_version": "1.2.4"},
        {"policy_hash": "cd" * 32},
        {"auth_path": "cloud_profile"},
        {"endpoint_sha256": "cd" * 32},
    ],
    ids=lambda other: next(iter(other)),
)
def test_a_row_counts_only_for_exactly_its_key(store, tmp_path, other):
    record(store, *KEY, PASSING, 0.25, home=tmp_path)
    assert latest_passed(store, KEY._replace(**other)) is False
    after = newest_id(store)
    record_sandbox_off(store, KEY._replace(**other), 7)
    assert latest_passed(store, KEY) is True
    record(store, *KEY, PASSING, 0.25, home=tmp_path, after=after)
    assert len(rows(store)) == 3
