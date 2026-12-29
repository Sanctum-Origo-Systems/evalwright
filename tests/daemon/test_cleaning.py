"""``clean.plan`` and ``clean.run`` on the daemon's socket (SPEC.md#retention)."""

import errno
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from task_daemon import NOW, WAIT_SECONDS, serve

from evalwright.daemon.identities import issue_tokens
from evalwright.retention import sweep as sweep_module
from evalwright.retention.plan import Deletion
from evalwright.retention.remove import remove_entry
from evalwright.retention.sweep import Sweep, SweepResult, Swept
from evalwright.store.repo import append_audit, transaction

FORBIDDEN_SCOPE = 1001
INVALID_PARAMS = -32602

DAY = 86_400
START = 1_000 * DAY  # when each test begins
HOLD = 20 * 3_600

both_methods = pytest.mark.parametrize("method", ["clean.plan", "clean.run"])


class Served:
    """A daemon that is serving, with its home. No audit row is older than ``START``."""

    def __init__(self, daemon):
        self.home = daemon.config.home
        self.conn = daemon.conn
        self.clock = daemon.clock
        self.store = daemon.store
        self.call = daemon.call
        self.audit = daemon.audit
        self.clock.advance(START - NOW)

    def add(self, task_id, *, days, state="failed"):
        """A task that ended ``days`` ago, with a workspace and the evidence of one attempt.

        Its workspace is due after 3 days, or at once if it is done, and the rest after 30.
        """
        self.write(
            "INSERT INTO tasks (id, owner, class, template, spec_path, spec_sha256, label, state, "
            "created_at, finished_at) VALUES (?, 'user', 'mr_review', 'mr', 'spec.md', ?, "
            "'public', ?, 0, ?)",
            *(task_id, "ab" * 32, state, START - days * DAY),
        )
        attempt_id = self.write(
            "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) VALUES (?, ?, 1, 'fake', 'fake', '1', 'ok', 7, 'e')",
            *(f"uid-{task_id}", task_id),
        )
        for path in (
            f"tasks/{task_id}/spec.md",
            f"tasks/{task_id}/run/harness.jsonl",
            f"tasks/{task_id}/work/a/b.txt",
            f"evidence/uid-{task_id}/run.json",
        ):
            file = self.home / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(f"{path}\n" * 100 * task_id)
        return attempt_id

    def write(self, sql, *values):
        with transaction(self.conn):
            return self.conn.execute(sql, values).lastrowid

    def result(self, method):
        return self.call(method)["result"]

    def rows(self):
        """The whole database."""
        return list(self.conn.iterdump())

    def files(self):
        """Every path in ``tasks/`` and ``evidence/``, with what may change of it."""
        return {
            str(path.relative_to(self.home)): (path.lstat().st_mode, path.lstat().st_mtime_ns)
            for top in ("tasks", "evidence")
            for path in (self.home / top).rglob("*")
        }


@pytest.fixture
def served(short_tmp):
    with serve(short_tmp) as daemon:
        yield Served(daemon)


def _paths(result):
    return [(entry["kind"], entry["task_id"], entry["path"]) for entry in result["deletions"]]


def test_run_deletes_exactly_what_plan_lists(served):
    for task_id, days in ((9, 4), (7, 31), (8, 2)):
        served.add(task_id, days=days)

    planned = served.result("clean.plan")

    assert _paths(planned) == [
        ("purge", 7, "evidence/uid-7"),
        ("purge", 7, "tasks/7"),
        ("workspace", 9, "tasks/9/run"),
        ("workspace", 9, "tasks/9/work"),
    ]
    assert all(
        entry.keys() == {"kind", "task_id", "path", "bytes"} for entry in planned["deletions"]
    )
    sizes = [entry["bytes"] for entry in planned["deletions"]]
    assert min(sizes) > 1000
    assert planned == {
        "deletions": planned["deletions"],
        "bytes": sum(sizes),
        "held_until": None,
        "kept": [],
    }
    before = served.files()

    done = served.result("clean.run")

    deletions = [entry | {"failed": False} for entry in planned["deletions"]]
    assert done == planned | {"deletions": deletions}
    gone = tuple(entry["path"] for entry in deletions)
    left = {path for path in before if not f"{path}/".startswith(tuple(f"{p}/" for p in gone))}
    assert served.files().keys() == left
    assert {"tasks/8/work", "tasks/9/spec.md", "evidence/uid-9"} <= left

    nothing = {"deletions": [], "bytes": 0, "held_until": None, "kept": []}
    assert served.result("clean.run") == nothing
    assert served.result("clean.plan") == nothing


def test_plan_changes_nothing(served):
    served.add(7, days=31)
    served.add(8, days=31, state="done")  # done without a decision
    rows, files = served.rows(), served.files()
    assert len(served.result("clean.plan")["deletions"]) == 4
    assert (served.rows(), served.files()) == (rows, files)


@both_methods
@pytest.mark.parametrize("params", [{"dry_run": True}, {"task_id": 7}, {"auth": {}, "x": None}])
def test_any_other_param_is_refused(served, method, params):
    served.add(7, days=31)
    rows, files = served.rows(), served.files()
    error = served.call(method, **params)["error"]
    assert (error["code"], error["message"]) == (INVALID_PARAMS, "a param is not auth")
    assert (served.rows(), served.files()) == (rows, files)


@both_methods
def test_an_auth_without_a_token_is_no_other_param(served, method):
    assert served.call(method, auth={})["result"]["deletions"] == []


@both_methods
@pytest.mark.parametrize("which", [0, 1], ids=["worker", "bridge"])
def test_a_token_is_refused_and_nothing_is_deleted(served, method, which):
    attempt_id = served.add(7, days=31)
    token = issue_tokens(served.store, 7, attempt_id, served.clock)[which]
    files = served.files()

    error = served.call(method, token, attempt_id=attempt_id)["error"]

    assert error["code"] == FORBIDDEN_SCOPE
    assert served.files() == files
    meta = {"reason": "forbidden_scope", "method": method, "attempt_id": attempt_id}
    assert served.audit()[-1] == (START, None, f"worker:{attempt_id}", "refused", meta)
    assert "deleted" not in [row[3] for row in served.audit()]


def test_the_daemon_answers_while_a_sweep_deletes(served, monkeypatch):
    served.add(7, days=4)
    deleting, go_on = threading.Event(), threading.Event()

    def waiting(parent, name):
        deleting.set()
        assert go_on.wait(WAIT_SECONDS)
        remove_entry(parent, name)

    monkeypatch.setattr(sweep_module, "remove_entry", waiting)
    with ThreadPoolExecutor() as pool:
        run = pool.submit(served.result, "clean.run")
        try:
            assert deleting.wait(WAIT_SECONDS)
            assert served.result("daemon.ping")["ok"] is True
            assert not run.done()
        finally:
            go_on.set()
        assert len(run.result(WAIT_SECONDS)["deletions"]) == 2


def test_what_fails_is_named_and_not_in_the_sum(served, monkeypatch):
    served.add(7, days=4)
    served.add(9, days=4)

    def remove(parent, name):
        if name == "work" and os.path.samestat(os.fstat(parent), os.stat(served.home / "tasks/7")):
            raise OSError(errno.EACCES, "refused")
        remove_entry(parent, name)

    monkeypatch.setattr(sweep_module, "remove_entry", remove)
    result = served.result("clean.run")

    failed = {entry["path"]: entry["failed"] for entry in result["deletions"]}
    assert failed == {
        "tasks/7/run": False,
        "tasks/7/work": True,
        "tasks/9/run": False,
        "tasks/9/work": False,
    }
    done = [entry["bytes"] for entry in result["deletions"] if not entry["failed"]]
    assert result["bytes"] == sum(done)
    assert min(entry["bytes"] for entry in result["deletions"]) > 0
    assert {name for name in failed if (served.home / name).exists()} == {"tasks/7/work"}


def test_after_a_step_of_the_clock_plan_lists_what_run_holds_back(served):
    served.add(7, days=31)
    with transaction(served.conn):
        append_audit(served.conn, at=START, task_id=None, actor="user", action="pinned", meta={})
    served.clock.advance(15 * DAY)
    until = START + 15 * DAY + HOLD

    planned = served.result("clean.plan")
    assert (len(planned["deletions"]), planned["held_until"]) == (2, until)

    files = served.files()
    held = {"deletions": [], "bytes": 0, "held_until": until, "kept": []}
    assert served.result("clean.run") == held
    assert served.files() == files


def test_a_task_whose_decision_is_not_intact_is_in_kept(served):
    served.add(7, days=31, state="done")  # done without a decision
    kept = [{"task_id": 7, "decision": "tampered"}]
    for method in ("clean.plan", "clean.run"):
        result = served.result(method)
        assert result["kept"] == kept
        assert _paths(result) == [
            ("workspace", 7, "tasks/7/run"),
            ("workspace", 7, "tasks/7/work"),
        ]


class FixedSweep(Sweep):
    """Its answers are made up, and it deletes nothing."""

    def __init__(self):
        pass

    def planned(self, conn):
        return self._result(failed=False)

    def run(self, conn):
        return self._result(failed=True)

    def _result(self, *, failed):
        deletion = Deletion("workspace", 3, ("tasks/3/source\udcff.git",), 0)
        return SweepResult((Swept(deletion, (12,), (failed,)),), kept=((4, "unverified"),))


def test_the_daemon_uses_the_sweep_it_is_given(short_tmp):
    entry = {"kind": "workspace", "task_id": 3, "path": "tasks/3/source\udcff.git", "bytes": 12}
    others = {"held_until": None, "kept": [{"task_id": 4, "decision": "unverified"}]}
    with serve(short_tmp, sweep=FixedSweep()) as daemon:
        planned = daemon.call("clean.plan")["result"]
        done = daemon.call("clean.run")["result"]
    assert planned == {"deletions": [entry], "bytes": 12} | others
    assert done == {"deletions": [entry | {"failed": True}], "bytes": 0} | others
