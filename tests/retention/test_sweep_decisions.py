"""The sweep before a purge of a ``done`` task: only while its signed decision is intact."""

import base64
import errno
import hashlib
import json
import os
import shutil
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.types import TaskLabel, TaskState
from evalwright.daemon import gates
from evalwright.daemon.gates import decide, decision_mark, decision_status, verify_stored
from evalwright.retention import sweep as sweep_module
from evalwright.retention.remove import size_of
from evalwright.retention.sweep import Sweep, SweepResult
from evalwright.security import signing
from evalwright.store import db
from evalwright.store.repo import SqliteStore, append_audit, transaction
from evalwright.worker.folders import hash_artifacts

HOUR = 3_600
DAY = 24 * HOUR
NOW = 1_766_160_000
KEEP_DAYS = 30  # of a task with the label work_confidential
MARKER = "marker-in-a-name"
DRAFT = f"{MARKER}.md"
FILES = {"review.json": b'{"comments": []}\n', DRAFT: b"# Review\n"}
CHANGED = b"* Review\n"  # one byte differs, and the length is the same


def hashes(files: Mapping[str, bytes]) -> dict[str, str]:
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


class Signer:
    """An owner's key, and what config would hold of it."""

    def __init__(self) -> None:
        self.private = Ed25519PrivateKey.generate()
        raw = self.private.public_key().public_bytes_raw()
        self.public_key = "ed25519:" + base64.b64encode(raw).decode("ascii")
        self.key_id = signing.key_id(raw)


class Home:
    """A home with its database. The config has the public key of ``signer``."""

    def __init__(self, path: Path, conn: sqlite3.Connection) -> None:
        self.path = path
        self.conn = conn
        self.clock = FakeClock(NOW)
        self.signer = Signer()
        self.nonces = 0
        self.use_key(self.signer.public_key)

    def use_key(self, public_key: str) -> None:
        """Put this key in the config, and make a sweep that reads it."""
        (self.path / "config.yaml").write_text(json.dumps({"signing": {"public_key": public_key}}))
        self.config = load(self.path)
        self.sweep = Sweep(self.config, self.clock)

    def connect(self) -> sqlite3.Connection:
        """Another connection, that fails instead of waiting for the write lock."""
        conn = db.connect(self.config.db_path())
        conn.execute("PRAGMA busy_timeout = 0")
        return conn

    def run(self) -> SweepResult:
        return self.sweep.run(self.conn)

    def planned(self) -> SweepResult:
        return self.sweep.planned(self.conn)

    def write(self, sql: str, *values: object) -> None:
        with closing(self.connect()) as conn, transaction(conn):
            assert conn.execute(sql, values).rowcount == 1

    def wait(self, days: int) -> None:
        """Let days go by with an audit row for each, so that they are no step of the clock."""
        for _ in range(days):
            self.clock.advance(DAY)
            with transaction(self.conn):
                append_audit(
                    self.conn,
                    at=self.clock.now(),
                    task_id=None,
                    actor="user",
                    action="pinned",
                    meta={},
                )

    def add(self, *, workspace: bool = True, days: int = KEEP_DAYS) -> int:
        """A task that was accepted ``days`` ago, with its evidence and maybe its workspace."""
        task_id = SqliteStore(self.conn, self.clock).insert_task(
            owner="user",
            class_="research",
            template="research",
            spec_path="spec.md",
            spec_sha256="ab" * 32,
            label=TaskLabel.WORK_CONFIDENTIAL,
        )
        attempt_id = task_id + 40
        with transaction(self.conn):
            self.conn.execute("UPDATE tasks SET state = 'waiting_gate' WHERE id = ?", (task_id,))
            self.conn.execute(
                "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, "
                "state, started_at, evidence_dir) "
                "VALUES (?, ?, ?, 1, 'fake', 'fake', '1.0.0', 'ok', 0, 'e')",
                (attempt_id, f"uid-{task_id}", task_id),
            )
            self.conn.execute(
                "INSERT INTO gates (id, task_id, attempt_id, status, opened_at) "
                "VALUES (?, ?, ?, 'open', 7)",
                (task_id + 10, task_id, attempt_id),
            )
            self.conn.executemany(
                "INSERT INTO evidence_files (attempt_id, path, sha256, bytes) VALUES (?, ?, ?, 1)",
                [(attempt_id, name, sha256) for name, sha256 in hashes(FILES).items()],
            )
        folders = [self.artifacts(task_id), self.path / "evidence" / f"uid-{task_id}"]
        for folder in folders:
            folder.mkdir(parents=True)
            for name, data in FILES.items():
                (folder / name).write_bytes(data)
        if workspace:
            for name in ("work", "run"):
                (self.task(task_id) / name).mkdir()
                (self.task(task_id) / name / "a.txt").write_text("content")
        self.decide(task_id)
        self.wait(days)
        return task_id

    def decide(self, task_id: int, signer: Signer | None = None, decision: str = "accepted"):
        """Sign a decision over the files as they are now, and apply it."""
        signer = signer or self.signer
        self.nonces += 1
        files = {name: (self.artifacts(task_id) / name).read_bytes() for name in FILES}
        payload = signing.canonical(
            {
                "v": 1,
                "kind": "gate_decision",
                "key_id": signer.key_id,
                "nonce": f"{self.nonces:032x}",
                "ts": self.clock.now(),
                "gate_id": task_id + 10,
                "task_id": task_id,
                "decision": decision,
                "note_sha256": "e" * 64,
                "artifacts": hashes(files),
            }
        )
        store = SqliteStore(self.conn, self.clock)
        signature = signer.private.sign(payload)
        decide(store, self.clock, signer.public_key, payload, signature, home=self.path)

    def task(self, task_id: int) -> Path:
        return self.path / "tasks" / str(task_id)

    def artifacts(self, task_id: int) -> Path:
        return self.task(task_id) / "artifacts"

    def change(self, task_id: int) -> None:
        """Change a file that the decision covers, but not its size or mtime."""
        path = self.artifacts(task_id) / DRAFT
        before = path.stat()
        while path.stat().st_ctime_ns == before.st_ctime_ns:  # the file system's clock has steps
            path.write_bytes(CHANGED)
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)

    def status(self, task_id: int) -> tuple[str, bool]:
        """The task's state, and whether it was purged."""
        return self.conn.execute(
            "SELECT state, purged_at IS NOT NULL FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()

    def actions(self, action: str) -> list[tuple[int, dict]]:
        """The task ID and the meta of each audit row with this action."""
        rows = self.conn.execute(
            "SELECT task_id, meta FROM audit WHERE action = ? ORDER BY seq", (action,)
        )
        return [(task_id, json.loads(meta)) for task_id, meta in rows]

    def kinds(self) -> list[tuple[int, str]]:
        """The task ID and the kind of each ``deleted`` row."""
        return [(task_id, meta["kind"]) for task_id, meta in self.actions("deleted")]

    def rows(self) -> list[str]:
        return list(self.conn.iterdump())

    def files(self) -> set[str]:
        """Every file in ``tasks/`` and ``evidence/``."""
        return {
            str(path.relative_to(self.path))
            for top in ("tasks", "evidence")
            for path in (self.path / top).rglob("*")
            if path.is_file()
        }

    def review(self, task_id: int) -> set[str]:
        """The files that stay if only the workspace goes."""
        folders = (f"tasks/{task_id}/artifacts", f"evidence/uid-{task_id}")
        return {f"{folder}/{name}" for folder in folders for name in FILES}


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Home]:
    path = tmp_path / "home"
    path.mkdir()
    with closing(db.connect(path / "evalwright.db")) as conn:
        db.migrate(conn)
        yield Home(path, conn)


def tampered_line(task_id: int) -> str:
    return (
        f"evalwright: task {task_id} is kept: its decision is TAMPERED: "
        f"look with evalwright show {task_id}\n"
    )


def unverified_line(task_id: int) -> str:
    return (
        f"evalwright: task {task_id} is kept: its decision is UNVERIFIED: put the right key back, "
        f"or decide again with evalwright approve {task_id} or reject {task_id}\n"
    )


def unchecked_line(task_id: int, code: str) -> str:
    return (
        f"evalwright: task {task_id} is kept: its decision can't be checked: {code}: "
        "will try again\n"
    )


def swept_kinds(result: SweepResult) -> list[tuple[int, str]]:
    return [(swept.deletion.task_id, swept.deletion.kind) for swept in result.swept]


def before_the_transaction(monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]) -> None:
    """Call ``change`` once, when the check is done and the first path is about to be measured."""
    pending = [change]

    def measure(parent: int, name: str) -> int:
        if pending:
            pending.pop()()
        return size_of(parent, name)

    monkeypatch.setattr(sweep_module, "size_of", measure)


# Intact


def test_an_intact_decision_lets_the_first_sweep_purge(home, capsys):
    task_id = home.add()
    a_day_ago = time.time_ns() - 25 * HOUR * 10**9  # then reading a file changes its atime
    for path in home.artifacts(task_id).iterdir():
        os.utime(path, ns=(a_day_ago, path.stat().st_mtime_ns))

    result = home.run()

    assert (swept_kinds(result), result.kept) == ([(task_id, "purge")], ())
    assert home.files() == set()
    assert home.status(task_id) == ("done", True)
    assert home.kinds() == [(task_id, "purge")]
    assert capsys.readouterr().err == ""
    store, key = SqliteStore(home.conn, home.clock), home.signer.public_key
    assert verify_stored(store, home.clock, key, task_id + 10, home=home.path) is True


def test_another_connection_can_write_while_the_files_are_hashed(home, monkeypatch):
    task_id = home.add()
    hashed = []

    def probe(*args):
        with closing(home.connect()) as other:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
        hashed.append(args)
        return hash_artifacts(*args)

    monkeypatch.setattr(gates, "hash_artifacts", probe)
    assert swept_kinds(home.run()) == [(task_id, "purge")]
    assert len(hashed) == 1


# Tampered


def test_a_changed_file_reopens_the_task_and_nothing_is_deleted(home, capsys):
    task_id = home.add()
    home.change(task_id)
    files = home.files()

    assert home.run() == SweepResult(swept=(), kept=((task_id, "tampered"),))

    assert home.files() == files
    assert home.status(task_id) == ("waiting_gate", False)
    assert [task for task, _ in home.actions("gate_tampered")] == [task_id]
    assert home.kinds() == []
    assert capsys.readouterr().err == tampered_line(task_id)

    # It is active now, so the next sweep has nothing to say about it.
    rows = home.rows()
    assert home.run() == SweepResult(swept=())
    assert (home.rows(), capsys.readouterr().err) == (rows, "")

    home.decide(task_id, decision="edited")
    home.wait(KEEP_DAYS - 1)
    assert swept_kinds(home.run()) == [(task_id, "workspace")]
    home.wait(1)
    assert swept_kinds(home.run()) == [(task_id, "purge")]
    assert home.files() == set()


def delete_the_gate(home: Home, task_id: int) -> None:
    home.write("DELETE FROM gates WHERE task_id = ?", task_id)


def mark_the_gate(home: Home, task_id: int) -> None:
    home.write("UPDATE gates SET status = 'tampered' WHERE task_id = ?", task_id)


@pytest.mark.parametrize("break_it", [delete_the_gate, mark_the_gate])
def test_a_done_task_without_a_decision_stays_done_and_is_kept(home, capsys, break_it):
    task_id = home.add(workspace=False)
    break_it(home, task_id)
    before = home.rows(), home.files()

    for _ in range(2):
        assert home.planned() == SweepResult(swept=(), kept=((task_id, "tampered"),))
        assert capsys.readouterr().err == ""
        assert home.run() == SweepResult(swept=(), kept=((task_id, "tampered"),))
        assert capsys.readouterr().err == tampered_line(task_id)
        assert (home.rows(), home.files()) == before
    assert home.status(task_id) == ("done", False)


@pytest.mark.parametrize("break_it", [delete_the_gate, mark_the_gate])
def test_a_done_task_without_a_decision_loses_its_workspace(home, break_it):
    task_id = home.add()
    break_it(home, task_id)

    planned = home.planned()
    assert home.run() == planned

    assert swept_kinds(planned) == [(task_id, "workspace")]
    assert planned.kept == ((task_id, "tampered"),)
    assert home.files() == home.review(task_id)
    assert (home.kinds(), home.status(task_id)) == ([(task_id, "workspace")], ("done", False))


def test_an_intact_decision_below_a_newer_gate_is_not_enough(home, capsys):
    """``task.show`` gives the status of the newest gate, so this isn't ``decided``."""
    task_id = home.add(workspace=False)
    home.write(
        "INSERT INTO gates (task_id, attempt_id, status, opened_at) VALUES (?, ?, 'closed', 8)",
        *(task_id, task_id + 40),
    )
    assert home.run() == SweepResult(swept=(), kept=((task_id, "closed"),))
    assert home.files() == home.review(task_id)
    assert "its decision is CLOSED: look with evalwright show" in capsys.readouterr().err


# Unverified


@pytest.mark.parametrize("key", ["another", "none"])
@pytest.mark.parametrize("workspace", [True, False])
def test_without_the_right_key_only_the_workspace_goes(home, capsys, key, workspace):
    task_id = home.add(workspace=workspace)
    home.use_key(Signer().public_key if key == "another" else "")
    expected = [(task_id, "workspace")] if workspace else []
    before = home.rows()

    first = home.run()

    assert (swept_kinds(first), first.kept) == (expected, ((task_id, "unverified"),))
    assert home.files() == home.review(task_id)
    assert (home.kinds(), home.status(task_id)) == (expected, ("done", False))
    assert capsys.readouterr().err == unverified_line(task_id)
    if not workspace:
        assert home.rows() == before

    before = home.rows()
    assert home.run() == SweepResult(swept=(), kept=((task_id, "unverified"),))
    assert (home.rows(), home.files()) == (before, home.review(task_id))
    assert capsys.readouterr().err == unverified_line(task_id)

    home.use_key(home.signer.public_key)
    assert swept_kinds(home.run()) == [(task_id, "purge")]
    assert home.files() == set()


def test_a_new_decision_by_a_new_key_lets_the_next_sweep_purge(home):
    task_id = home.add()
    owner = Signer()
    home.use_key(owner.public_key)
    assert home.run().kept == ((task_id, "unverified"),)

    home.decide(task_id, owner)

    result = home.run()
    assert (swept_kinds(result), result.kept) == ([(task_id, "purge")], ())


def test_a_changed_file_is_not_looked_for_without_the_right_key(home):
    task_id = home.add(workspace=False)
    home.change(task_id)
    home.use_key("")
    before = home.rows()
    assert home.run().kept == ((task_id, "unverified"),)
    assert home.rows() == before


# Between the check and the transaction


def test_a_file_that_changes_after_the_check_waits_for_the_next_sweep(home, monkeypatch, capsys):
    task_id = home.add()
    files = home.files()
    before_the_transaction(monkeypatch, lambda: home.change(task_id))

    assert home.run() == SweepResult(swept=())

    assert (home.files(), home.kinds()) == (files, [])
    assert home.status(task_id) == ("done", False)
    assert capsys.readouterr().err == ""

    assert home.run() == SweepResult(swept=(), kept=((task_id, "tampered"),))
    assert home.files() == files
    assert home.status(task_id) == ("waiting_gate", False)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE gates SET status = 'tampered' WHERE task_id = ?",
        "UPDATE approvals SET signature = '' WHERE id = ?",
        "DELETE FROM gates WHERE task_id = ?",
    ],
)
def test_a_row_that_changes_after_the_check_stops_the_purge(home, monkeypatch, sql):
    task_id = home.add()  # the first, so its approval has the same ID
    files = home.files()
    before_the_transaction(monkeypatch, lambda: home.write(sql, task_id))

    assert home.run() == SweepResult(swept=())
    assert (home.files(), home.kinds()) == (files, [])
    assert home.run().kept == ((task_id, "tampered"),)


def test_a_task_that_is_done_only_after_the_plan_is_not_purged_unchecked(home, monkeypatch):
    task_id = home.add()
    home.write("UPDATE tasks SET state = 'failed' WHERE id = ?", task_id)
    files = home.files()
    before_the_transaction(
        monkeypatch, lambda: home.write("UPDATE tasks SET state = 'done' WHERE id = ?", task_id)
    )
    assert home.run() == SweepResult(swept=())
    assert (home.files(), home.kinds()) == (files, [])


def during_the_check(monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]) -> None:
    """Call ``change`` right before the status is read, and let that be ``tampered``."""

    def status(*args, **kwargs) -> str:
        change()
        return "tampered"

    monkeypatch.setattr(sweep_module, "decision_status", status)


@pytest.mark.parametrize("call", ["run", "planned"])
@pytest.mark.parametrize(
    "sql",
    ["UPDATE tasks SET purged_at = 1 WHERE id = ?", "DELETE FROM tasks WHERE id = ?"],
    ids=["purged", "gone"],
)
def test_a_task_that_another_sweep_has_purged_is_not_kept(home, monkeypatch, capsys, sql, call):
    task_id = home.add()
    home.conn.execute("PRAGMA foreign_keys = OFF")

    def change() -> None:
        with transaction(home.conn):
            home.conn.execute(sql, (task_id,))

    during_the_check(monkeypatch, change)
    assert getattr(home, call)() == SweepResult(swept=())
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("change", ["nothing", "a file"])
def test_a_home_that_is_replaced_during_the_sweep_has_nothing_checked_or_purged(
    home, tmp_path, monkeypatch, change
):
    """The files at the path aren't those that the sweep would delete."""
    task_id = home.add()
    rows = home.rows()
    moved = tmp_path / "moved"

    def replace_the_home(*args, **kwargs) -> object:
        monkeypatch.setattr(sweep_module, "decision_mark", decision_mark)
        home.path.rename(moved)
        for top in ("tasks", "evidence"):
            shutil.copytree(moved / top, home.path / top)
        if change == "a file":
            home.change(task_id)
        return decision_mark(*args, **kwargs)

    monkeypatch.setattr(sweep_module, "decision_mark", replace_the_home)
    files = home.files()

    assert home.run() == SweepResult(swept=())

    assert (home.rows(), home.files()) == (rows, files)
    assert (moved / "tasks" / str(task_id) / "work/a.txt").is_file()


def test_a_home_that_is_gone_during_the_sweep_reopens_nothing(home, tmp_path, monkeypatch):
    home.add()
    rows = home.rows()
    real = decision_status

    def move_the_home(*args, **kwargs) -> str:
        home.path.rename(tmp_path / "moved")
        return real(*args, **kwargs)

    monkeypatch.setattr(sweep_module, "decision_status", move_the_home)
    assert home.run() == SweepResult(swept=())
    assert home.rows() == rows


# What isn't checked


def fail_to_hash(*args) -> dict[str, str]:
    raise AssertionError("a file was hashed")


def test_a_changed_file_does_not_stop_the_workspace(home, monkeypatch):
    task_id = home.add(days=1)
    home.change(task_id)
    monkeypatch.setattr(gates, "hash_artifacts", fail_to_hash)

    result = home.run()

    assert (swept_kinds(result), result.kept) == ([(task_id, "workspace")], ())
    assert home.files() == home.review(task_id)


def test_a_changed_file_does_not_stop_the_rest_of_a_purge(home, monkeypatch):
    task_id = home.add()
    home.change(task_id)
    # As a sweep leaves it that was killed after its commit and its first deletion.
    home.write("UPDATE tasks SET purged_at = ? WHERE id = ?", home.clock.now(), task_id)
    shutil.rmtree(home.path / "evidence" / f"uid-{task_id}")
    before = home.rows()
    monkeypatch.setattr(gates, "hash_artifacts", fail_to_hash)

    result = home.run()

    assert (swept_kinds(result), result.kept) == ([(task_id, "purge")], ())
    assert (home.files(), home.rows()) == (set(), before)


@pytest.mark.parametrize("state", [TaskState.FAILED, TaskState.CANCELLED, TaskState.GRADED])
def test_a_task_that_ended_in_another_way_is_not_checked(home, monkeypatch, state):
    task_id = home.add()
    home.change(task_id)
    home.write("UPDATE tasks SET state = ? WHERE id = ?", state, task_id)
    monkeypatch.setattr(gates, "hash_artifacts", fail_to_hash)

    result = home.run()

    assert (swept_kinds(result), result.kept) == ([(task_id, "purge")], ())


@pytest.mark.parametrize("key", ["right", "none"])
def test_after_a_step_of_the_clock_no_decision_is_checked(home, monkeypatch, capsys, key):
    task_id = home.add()
    home.change(task_id)
    if key == "none":
        home.use_key("")
    home.clock.advance(400 * DAY)
    files = home.files()
    monkeypatch.setattr(gates, "hash_artifacts", fail_to_hash)

    held_until = home.clock.now() + 20 * HOUR
    planned = home.planned()
    assert (swept_kinds(planned), planned.held_until) == ([(task_id, "purge")], held_until)
    assert planned.kept == ()
    assert home.run() == SweepResult(swept=(), held_until=held_until)

    assert (home.files(), home.status(task_id)) == (files, ("done", False))
    assert "is kept" not in capsys.readouterr().err


# Errors


@pytest.mark.parametrize("call", ["run", "planned"])
@pytest.mark.parametrize("name", ["decision_mark", "decision_status"])
def test_a_shortage_during_the_check_keeps_everything(home, monkeypatch, capsys, name, call):
    task_id, other = home.add(), home.add()
    before = home.rows(), home.files()
    real = getattr(sweep_module, name)

    def fail(conn, *args, **kwargs):
        if task_id in args:
            raise OSError(errno.EMFILE, MARKER, MARKER)
        return real(conn, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sweep_module, name, fail)
        result = getattr(home, call)()

    assert (swept_kinds(result), result.kept) == ([(other, "purge")], ())
    assert capsys.readouterr().err == unchecked_line(task_id, "EMFILE")
    if call == "planned":
        assert (home.rows(), home.files()) == before
    assert {f"tasks/{task_id}/work/a.txt", *home.review(task_id)} <= home.files()
    assert (task_id, "purge") in swept_kinds(home.run())


def test_a_shortage_in_the_transaction_keeps_everything(home, monkeypatch, capsys):
    task_id = home.add()
    before = home.rows(), home.files()

    def fail(conn, *args, **kwargs):
        if conn.in_transaction:
            raise OSError(errno.ENFILE, MARKER, MARKER)
        return decision_mark(conn, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sweep_module, "decision_mark", fail)
        assert home.run() == SweepResult(swept=())

    assert not home.conn.in_transaction
    assert (home.rows(), home.files()) == before
    assert capsys.readouterr().err == unchecked_line(task_id, "ENFILE")
    assert swept_kinds(home.run()) == [(task_id, "purge")]


# planned


def test_planned_gives_what_the_next_run_does_and_writes_nothing(home, capsys):
    changed, undecided, foreign, intact = (home.add(days=0) for _ in range(4))
    home.wait(KEEP_DAYS)
    young = home.add(days=1)
    home.change(changed)
    delete_the_gate(home, undecided)
    home.write("UPDATE approvals SET key_id = ? WHERE id = ?", "0" * 16, foreign)
    before = home.rows(), home.files()

    planned = home.planned()

    assert (home.rows(), home.files()) == before
    assert capsys.readouterr().err == ""
    assert planned.kept == (
        (changed, "tampered"),
        (undecided, "tampered"),
        (foreign, "unverified"),
    )
    assert swept_kinds(planned) == [
        (undecided, "workspace"),
        (foreign, "workspace"),
        (intact, "purge"),
        (young, "workspace"),
    ]
    assert home.run() == planned
    log = capsys.readouterr().err
    assert log == tampered_line(changed) + tampered_line(undecided) + unverified_line(foreign)
    assert MARKER not in log
