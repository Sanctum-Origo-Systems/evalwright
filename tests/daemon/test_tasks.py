"""``task.add`` on the daemon's socket (SPEC.md#task-lifecycle, SPEC.md#labels-and-endpoints)."""

import hashlib
import inspect
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import pytest
from task_daemon import FIXTURE_URL, NOW, fixture_driver, serve

from evalwright.core.clock import FakeClock
from evalwright.core.types import TaskLabel
from evalwright.daemon import tasks
from evalwright.daemon.identities import issue_tokens
from evalwright.daemon.preflight import DRIVERS
from evalwright.daemon.server import Daemon
from evalwright.drivers.fake import FakeDriver, FakeSource
from evalwright.store import db
from evalwright.store.repo import transaction

FORBIDDEN_SCOPE = 1001
INVALID_STATE = 1007
INVALID_PARAMS = -32602

MARKER = "marker-51c9"
TEXT = f"{MARKER} Größe\r\nsecond line"
MR = {"class": "mr_review", "template": "mr", "source": FIXTURE_URL}
OTHER_URL = "https://example.com/x/y/pull/1"


@pytest.fixture
def daemon(short_tmp):
    with serve(short_tmp) as running:
        yield running


@pytest.fixture
def conn(short_tmp):
    """A migrated database in a home with an empty ``tasks`` folder, and no daemon."""
    (short_tmp / "tasks").mkdir()
    with closing(db.connect(short_tmp / "evalwright.db")) as connection:
        db.migrate(connection)
        yield connection


def _fake_driver(visibility):
    source = FakeSource("t", "b", "main", "topic", (), "", {}, visibility)
    return FakeDriver({OTHER_URL: source})


def _rows(daemon, sql):
    return daemon.conn.execute(sql).fetchall()


def _folders(home):
    return sorted(path.name for path in (home / "tasks").iterdir())


def _assert_nothing_added(daemon):
    assert _rows(daemon, "SELECT * FROM tasks") == []
    assert _rows(daemon, "SELECT * FROM labels") == []
    assert _folders(daemon.config.home) == []


# A task that is added


def test_a_fixture_task_is_queued_as_public(daemon):
    result = daemon.call("task.add", **MR)["result"]
    assert result.keys() == {"task_id", "label"}
    assert result["label"] == "public"
    [row] = _rows(
        daemon,
        "SELECT id, owner, class, template, source, source_key, state, label, created_at "
        "FROM tasks",
    )
    task = (result["task_id"], "user", "mr_review", "mr", FIXTURE_URL, FIXTURE_URL)
    assert row == (*task, "queued", "public", NOW)


def test_the_spec_is_a_file_that_the_row_points_to(daemon):
    task_id = daemon.call("task.add", **MR, text=TEXT)["result"]["task_id"]
    spec = daemon.task_dir(task_id) / "spec.md"
    assert spec.read_bytes() == TEXT.encode()
    task = daemon.store.get_task(task_id)
    assert Path(task.spec_path) == spec
    assert task.spec_sha256 == hashlib.sha256(spec.read_bytes()).hexdigest()
    assert stat.S_IMODE(spec.parent.stat().st_mode) == 0o700


def test_without_a_text_the_spec_is_empty(daemon):
    task_id = daemon.call("task.add", **MR)["result"]["task_id"]
    assert (daemon.task_dir(task_id) / "spec.md").read_bytes() == b""
    assert daemon.store.get_task(task_id).spec_sha256 == hashlib.sha256(b"").hexdigest()


def test_the_store_never_holds_the_text(daemon):
    daemon.call("task.add", **MR, text=TEXT)
    names = [name for (name,) in _rows(daemon, "SELECT name FROM sqlite_master WHERE type='table'")]
    assert {"tasks", "labels", "audit"} <= set(names)
    values = [
        value for name in names for row in _rows(daemon, f"SELECT * FROM {name}") for value in row
    ]
    assert FIXTURE_URL in values  # so the scan does see what was added
    assert [value for value in values if MARKER in str(value)] == []


def test_it_writes_one_label_row_and_two_audit_rows(daemon):
    result = daemon.call("task.add", **MR)["result"]
    task_id = result["task_id"]
    columns = "task_id, from_label, to_label, reason, rule, approval_id, at"
    assert _rows(daemon, f"SELECT {columns} FROM labels") == [
        (task_id, None, result["label"], "derived", "proof:public", None, NOW)
    ]
    assert daemon.audit() == [
        (NOW, task_id, "user", "queued", {}),
        (NOW, task_id, "user", "label_set", {"label": "public", "rule": "proof:public"}),
    ]


def test_each_task_gets_its_own_folder(daemon):
    ids = [daemon.call("task.add", **MR, text=text)["result"]["task_id"] for text in ("a", "b")]
    assert len(set(ids)) == 2
    assert [(daemon.task_dir(i) / "spec.md").read_text() for i in ids] == ["a", "b"]


@pytest.mark.parametrize("visibility", ["private", "unknown"])
def test_a_source_not_proven_public_is_private(short_tmp, visibility):
    with serve(short_tmp, drivers=[_fake_driver(visibility)]) as daemon:
        result = daemon.call("task.add", **MR | {"source": OTHER_URL})["result"]
        assert result["label"] == "private"
        assert _rows(daemon, "SELECT label FROM tasks") == [("private",)]
        assert _rows(daemon, "SELECT to_label, rule FROM labels") == [("private", "unknown")]


def test_the_first_driver_that_handles_the_source_decides(short_tmp):
    drivers = [fixture_driver(), _fake_driver("private"), _fake_driver("public")]
    with serve(short_tmp, drivers=drivers) as daemon:
        result = daemon.call("task.add", **MR | {"source": OTHER_URL})["result"]
        assert result["label"] == "private"


@pytest.mark.parametrize("function", [tasks.add_task, Daemon])
def test_the_drivers_are_those_of_preflight_by_default(function):
    assert inspect.signature(function).parameters["drivers"].default is DRIVERS


# A task that is refused


@pytest.mark.parametrize(
    "changed",
    [
        {"class": "research"},
        {"class": None},
        {"class": ["mr_review"]},
        {"template": "plan"},
        {"template": None},
        {"source": OTHER_URL},
        {"source": None},
        {"source": 7},
        {"source": ""},
        {"text": 7},
        {"text": "\ud800"},
    ],
    ids=ascii,
)
def test_invalid_params_add_nothing(daemon, changed):
    response = daemon.call("task.add", **MR | changed)
    assert response["error"]["code"] == INVALID_PARAMS
    _assert_nothing_added(daemon)
    assert daemon.audit() == []


@pytest.mark.parametrize("missing", ["class", "template", "source"])
def test_a_missing_param_adds_nothing(daemon, missing):
    params = {name: value for name, value in MR.items() if name != missing}
    assert daemon.call("task.add", **params)["error"]["code"] == INVALID_PARAMS
    _assert_nothing_added(daemon)


def test_an_existing_folder_is_left_alone(daemon):
    first = daemon.call("task.add", **MR)["result"]["task_id"]
    taken = daemon.task_dir(first + 1)
    taken.mkdir()
    (taken / "sentinel").write_bytes(b"keep\x00me")
    before = daemon.audit()

    response = daemon.call("task.add", **MR, text=TEXT)

    assert response["error"]["code"] == INVALID_STATE
    assert [path.name for path in taken.iterdir()] == ["sentinel"]
    assert (taken / "sentinel").read_bytes() == b"keep\x00me"
    assert _rows(daemon, "SELECT id FROM tasks") == [(first,)]
    assert _rows(daemon, "SELECT task_id FROM labels") == [(first,)]
    assert daemon.audit() == before


@pytest.mark.parametrize("which", [0, 1], ids=["runner", "bridge"])
def test_a_worker_token_is_refused_and_audited(daemon, which):
    task_id = daemon.store.insert_task(
        owner="user",
        class_="mr_review",
        template="mr",
        spec_path="spec.md",
        spec_sha256="a" * 64,
        label=TaskLabel.PRIVATE,
    )
    with transaction(daemon.conn):
        attempt_id = daemon.conn.execute(
            "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) "
            "VALUES ('u', ?, 1, 'fake', 'fake', '1.0.0', 'running', 0, 'e')",
            (task_id,),
        ).lastrowid
    token = issue_tokens(daemon.store, task_id, attempt_id, daemon.clock)[which]

    # Naming its own attempt doesn't help.
    response = daemon.call("task.add", token, **MR, attempt_id=attempt_id)

    assert response["error"]["code"] == FORBIDDEN_SCOPE
    meta = {"reason": "forbidden_scope", "method": "task.add", "attempt_id": attempt_id}
    assert daemon.audit() == [(NOW, None, f"worker:{attempt_id}", "refused", meta)]
    assert _rows(daemon, "SELECT id FROM tasks") == [(task_id,)]
    assert _rows(daemon, "SELECT * FROM labels") == []
    assert _folders(daemon.config.home) == []


# A failure on the way


@pytest.mark.parametrize("table", ["labels", "audit"])
def test_a_failed_write_leaves_neither_rows_nor_a_folder(short_tmp, conn, table):
    conn.execute(
        f"CREATE TRIGGER fail BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'planted'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="planted"):
        tasks.add_task(conn, FakeClock(NOW), short_tmp, MR, owner="user")
    assert conn.execute("SELECT * FROM tasks").fetchall() == []
    assert _folders(short_tmp) == []

    conn.execute("DROP TRIGGER fail")
    added = tasks.add_task(conn, FakeClock(NOW), short_tmp, MR, owner="user")
    assert _folders(short_tmp) == [str(added["task_id"])]


def test_a_failed_commit_leaves_neither_rows_nor_a_folder(short_tmp, conn):
    # A deferred foreign key is checked by COMMIT.
    conn.execute("CREATE TABLE late (id REFERENCES tasks(id) DEFERRABLE INITIALLY DEFERRED)")
    conn.execute(
        "CREATE TRIGGER fail AFTER INSERT ON labels BEGIN INSERT INTO late VALUES (99); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        tasks.add_task(conn, FakeClock(NOW), short_tmp, MR, owner="user")
    assert conn.execute("SELECT * FROM tasks").fetchall() == []
    assert _folders(short_tmp) == []
