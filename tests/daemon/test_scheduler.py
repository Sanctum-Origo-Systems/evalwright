"""The scheduler tick (SPEC.md#task-lifecycle), with a fake spawner and fake checks."""

import hashlib
import itertools
import json
import signal
import sqlite3
from contextlib import closing

import pytest
from fake_tokens import FAKE_TOKENS

from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.ids import new_ulid
from evalwright.core.types import Attempt, AttemptState, Check, Lease, TaskLabel, TaskState
from evalwright.daemon import scheduler as scheduler_module
from evalwright.daemon.installation import InstallationWatch
from evalwright.daemon.leases import FakeSpawner, Leases
from evalwright.daemon.preflight import Preflight
from evalwright.daemon.scheduler import Scheduler
from evalwright.store import db
from evalwright.store.repo import SqliteStore, transaction

NOW = 1_800_000_000
STARTED_AT = 77  # what the platform says about every runner; not a time of the clock
MARKER = "marker-7f3a"  # in the message of an error
HINT = "hint-5c1e"  # the marker in a hint
TTL = 1500  # of a lease, by default
GROUP = 5_000_000  # a harness group; above every real PID, so it's never the test's own group


class Spawner(FakeSpawner):
    """A ``FakeSpawner`` whose processes don't start at ``clock.now()``."""

    def spawn(self, *args):
        pid = super().spawn(*args)
        self.processes[pid] = STARTED_AT
        return pid


def _rng():
    """A fake rng whose calls each return another byte, repeated. Two of them agree."""
    values = itertools.count(1)
    return lambda size: bytes([next(values)]) * size


class Daemon:
    """A home folder with its database, and a scheduler over it."""

    def __init__(self, home, conn):
        self.home = home
        self.conn = conn
        self.clock = FakeClock(NOW)
        self.store = SqliteStore(conn, self.clock)
        self.spawner = Spawner(self.clock)
        self.chosen = []  # the task of each choice of an endpoint
        self.choose = lambda task: "fake-endpoint"
        self.allows = lambda endpoint, task: True
        self.tested_version = lambda: None
        self.checked = []  # the (task, path) of each check
        self.check = lambda task, path: Check(True, "fake", "")
        self.version_calls = 0
        self.version = lambda: "1.2.3"
        self.replayed = []  # the task of each question whether it replays
        self.replayed_version = lambda task: None
        self.installation_changed = lambda: False
        self.configure("")

    def configure(self, text):
        """Make a new scheduler with this ``config.yaml``."""
        (self.home / "config.yaml").write_text(text)
        self.scheduler = Scheduler(
            self.conn,
            self.clock,
            load(self.home),
            Preflight([self._run_check]),
            self.spawner,
            choose_endpoint=self._choose_endpoint,
            endpoint_allows=self._endpoint_allows,
            harness="fake-harness",
            harness_version=self._read_version,
            tested_version=lambda: self.tested_version(),
            replayed_version=self._read_replayed_version,
            installation_changed=self._ask_installation,
            rng=_rng(),
        )

    def _choose_endpoint(self, task):
        assert not self.conn.in_transaction  # it starts a process
        self.chosen.append(task)
        return self.choose(task)

    def _endpoint_allows(self, endpoint, task):
        assert self.conn.in_transaction  # so the label can't change before the attempt starts
        return self.allows(endpoint, task)

    def _read_version(self):
        assert not self.conn.in_transaction  # it starts a process
        self.version_calls += 1
        return self.version()

    def _read_replayed_version(self, task):
        assert not self.conn.in_transaction  # it reads the recording
        self.replayed.append(task)
        return self.replayed_version(task)

    def _ask_installation(self):
        assert not self.conn.in_transaction  # it reads every file of the package
        return self.installation_changed()

    def _run_check(self, task, path):
        assert not self.conn.in_transaction  # a check may be slow
        self.checked.append((task, path))
        return self.check(task, path)

    def tick(self):
        self.scheduler.tick()
        assert not self.conn.in_transaction

    def add_task(
        self, *, not_before=0, source_key=None, class_="research", label=TaskLabel.PRIVATE
    ):
        task_id = self.store.insert_task(
            owner="user",
            class_=class_,
            template="research",
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=label,
            source_key=source_key,
        )
        self.write("UPDATE tasks SET not_before = ? WHERE id = ?", not_before, task_id)
        return task_id

    def write(self, sql, *values):
        with transaction(self.conn):
            self.conn.execute(sql, values)

    def cancel(self, task_id):
        self.store.transition(
            task_id,
            TaskState.PREFLIGHT,
            TaskState.CANCELLED,
            actor="user",
            action="cancelled",
            meta={},
        )

    def leave_in_preflight(self, task_id):
        """Put a queued task where a daemon that dies during its checks leaves it."""
        self.write("UPDATE tasks SET state = 'preflight' WHERE id = ?", task_id)

    def start_harness(self):
        """Have the runner of the only lease start a harness and report its group."""
        self.spawner.processes[GROUP] = STARTED_AT
        self.spawner.groups_gone[GROUP] = False
        [[attempt_id]] = self.conn.execute("SELECT attempt_id FROM leases").fetchall()
        Leases(self.conn, self.clock, load(self.home)).heartbeat(attempt_id, GROUP, STARTED_AT)

    def end_processes(self):
        """Every runner and harness exits."""
        self.spawner.processes.clear()
        self.spawner.groups_gone[GROUP] = True

    def rows(self, table):
        return self.conn.execute(f"SELECT * FROM {table}").fetchall()

    def states(self, *task_ids):
        return [self.store.get_task(task_id).state for task_id in task_ids]

    def attempts(self):
        return [Attempt(*row) for row in self.rows("attempts")]

    def audit(self, task_id):
        """The (action, meta) of the task's events, oldest first."""
        rows = self.conn.execute(
            "SELECT action, meta FROM audit WHERE task_id = ? ORDER BY seq", (task_id,)
        )
        return [(action, json.loads(meta)) for action, meta in rows]

    def assert_nothing_started(self):
        for table in ("attempts", "leases", "identities"):
            assert self.rows(table) == []


@pytest.fixture
def daemon(tmp_path):
    with closing(db.connect(tmp_path / "evalwright.db")) as conn:
        db.migrate(conn)
        yield Daemon(tmp_path, conn)


def _raiser(error):
    def check(task, path):
        raise error

    return check


# A replay


def _unexpected(*args):
    raise AssertionError("a replay has no endpoint, no self-test and no harness")


def test_a_replay_is_only_checked_and_then_started(daemon):
    daemon.choose = daemon.allows = daemon.version = daemon.tested_version = _unexpected
    daemon.replayed_version = lambda task: "7.8.9"
    task_id = daemon.add_task()
    daemon.tick()
    assert [task.id for task in daemon.replayed] == [task_id]
    assert [task.id for task, _ in daemon.checked] == [task_id]
    [attempt] = daemon.attempts()
    assert (attempt.endpoint, attempt.harness) == ("replay", "replay")
    assert (attempt.harness_version, attempt.selftest_id) == ("7.8.9", None)
    assert daemon.states(task_id) == ["running"]


def test_a_replay_whose_check_fails_is_not_started(daemon):
    daemon.replayed_version = lambda task: "7.8.9"
    daemon.check = lambda task, path: Check(False, "fake", HINT)
    task_id = daemon.add_task()
    daemon.tick()
    assert daemon.states(task_id) == ["failed"]
    daemon.assert_nothing_started()


def test_a_recording_that_can_not_be_read_fails_its_task_before_any_check(daemon):
    data = {"check": "recording", "hint": HINT}
    daemon.replayed_version = _raiser_of(ErrorCode.PREFLIGHT_FAILED, data)
    task_id = daemon.add_task()
    daemon.tick()
    task = daemon.store.get_task(task_id)
    assert (task.state, task.fail_code) == ("failed", "PREFLIGHT_FAILED")
    assert task.fail_reason == f"recording: {HINT}"
    assert (daemon.chosen, daemon.checked, daemon.version_calls) == ([], [], 0)
    daemon.assert_nothing_started()


def _raiser_of(code, data):
    def replayed_version(task):
        raise EvalwrightError(code, MARKER, data)

    return replayed_version


def test_a_task_that_does_not_replay_is_asked_about_once(daemon):
    task_id = daemon.add_task()
    daemon.tick()
    asked = [task.id for task in daemon.replayed], [task.id for task in daemon.chosen]
    assert asked == ([task_id], [task_id])
    [attempt] = daemon.attempts()
    assert (attempt.endpoint, attempt.harness) == ("fake-endpoint", "fake-harness")


# Selection


def test_the_lowest_runnable_task_is_dispatched(daemon):
    delayed = daemon.add_task(not_before=NOW + 60)
    second, third = daemon.add_task(), daemon.add_task()

    daemon.tick()
    assert daemon.states(delayed, second, third) == ["queued", "running", "queued"]

    daemon.write("DELETE FROM leases")
    daemon.clock.advance(60)  # exactly not_before
    daemon.tick()
    assert daemon.states(delayed, second, third) == ["running", "running", "queued"]
    assert [spawned.task.id for spawned in daemon.spawner.spawns] == [second, delayed]


def test_a_task_is_not_dispatched_the_second_before_its_not_before(daemon):
    task_id = daemon.add_task(not_before=NOW + 1)
    daemon.tick()
    assert daemon.states(task_id) == ["queued"]
    assert daemon.audit(task_id) == []


def test_a_task_whose_not_before_is_now_is_dispatched(daemon):
    task_id = daemon.add_task(not_before=NOW)
    daemon.tick()
    assert daemon.states(task_id) == ["running"]


def test_nothing_is_picked_while_the_only_slot_is_taken(daemon):
    first, second = daemon.add_task(), daemon.add_task()
    for _ in range(3):
        daemon.tick()
    assert daemon.states(first, second) == ["running", "queued"]
    assert daemon.audit(second) == []
    assert len(daemon.spawner.spawns) == 1


def test_two_workers_run_two_tasks(daemon):
    daemon.configure("scheduler: { workers: 2 }")
    tasks = [daemon.add_task(source_key=f"key-{n}") for n in range(3)]
    for _ in range(3):
        daemon.tick()
        assert daemon.states(*tasks) == ["running", "running", "queued"]
        assert len(daemon.spawner.spawns) == 2


def test_tasks_with_the_same_source_key_do_not_run_together(daemon):
    daemon.configure("scheduler: { workers: 2 }")
    tasks = [daemon.add_task(source_key=key) for key in ("key-1", "key-1", "key-2")]
    daemon.tick()
    assert daemon.states(*tasks) == ["running", "queued", "running"]
    assert daemon.audit(tasks[1]) == []

    daemon.write("DELETE FROM leases WHERE source_key = 'key-1'")
    daemon.tick()
    assert daemon.states(*tasks) == ["running", "running", "running"]


def test_tasks_without_a_source_key_run_together(daemon):
    daemon.configure("scheduler: { workers: 2 }")
    tasks = [daemon.add_task(), daemon.add_task()]
    daemon.tick()
    assert daemon.states(*tasks) == ["running", "running"]


def test_an_empty_queue_is_left_alone(daemon):
    daemon.tick()
    assert daemon.rows("audit") == []


# An installation that was updated since the daemon started


def test_no_task_is_picked_while_the_installation_is_another(daemon):
    first, second = daemon.add_task(), daemon.add_task()
    daemon.installation_changed = lambda: True
    for _ in range(3):
        daemon.tick()
        assert daemon.states(first, second) == ["queued", "queued"]
    assert daemon.rows("audit") == []
    assert (daemon.chosen, daemon.checked, daemon.spawner.spawns) == ([], [], [])
    daemon.assert_nothing_started()

    daemon.installation_changed = lambda: False
    daemon.tick()
    assert daemon.states(first, second) == ["running", "queued"]


def test_an_update_after_the_first_pick_of_a_tick_stops_the_second(daemon):
    daemon.configure("scheduler: { workers: 2 }")
    first, second = daemon.add_task(), daemon.add_task()
    daemon.installation_changed = lambda: daemon.spawner.spawns != []
    daemon.tick()
    assert daemon.states(first, second) == ["running", "queued"]
    assert daemon.audit(second) == []


def test_an_expired_lease_is_handled_while_the_installation_is_another(daemon):
    first, second = daemon.add_task(), daemon.add_task()
    daemon.tick()
    [runner] = daemon.spawner.processes
    daemon.installation_changed = lambda: True

    daemon.clock.advance(TTL)
    daemon.tick()
    [attempt] = daemon.attempts()
    assert (attempt.terminal_reason, attempt.state) == ("lease_lost", "worker_lost")
    assert daemon.spawner.signals == [(runner, signal.SIGTERM, False)]

    daemon.end_processes()
    daemon.tick()
    assert daemon.rows("leases") == []
    assert daemon.states(first, second) == ["queued", "queued"]
    assert daemon.audit(second) == []


def test_an_update_is_logged_once_until_it_is_undone(daemon, capsys):
    package = daemon.home / "package"
    package.mkdir()
    code = package / "code.py"
    code.write_text("old")
    daemon.installation_changed = InstallationWatch(package).changed
    line = "evalwright: evalwright was updated: restart the daemon to run more tasks\n"
    for text, expected in (("old", ""), ("new", line), ("old", ""), ("newer", line)):
        code.write_text(text)
        for _ in range(3):
            daemon.tick()
        assert capsys.readouterr() == ("", expected)


# Tasks that an earlier daemon left in preflight


def test_the_first_tick_resets_and_dispatches_a_task_left_in_preflight(daemon):
    first, second = daemon.add_task(), daemon.add_task()
    daemon.leave_in_preflight(first)
    daemon.leave_in_preflight(second)
    daemon.tick()
    assert daemon.states(first, second) == ["running", "queued"]
    assert daemon.audit(first) == [
        ("preflight_reset", {}),
        ("preflight_started", {}),
        ("attempt_started", {"attempt": 1}),
    ]
    assert daemon.audit(second) == [("preflight_reset", {})]
    assert daemon.conn.execute(
        "SELECT DISTINCT actor, at FROM audit WHERE action = 'preflight_reset'"
    ).fetchall() == [("core", NOW)]


def test_the_first_tick_resets_a_task_when_no_slot_is_free(daemon):
    running = daemon.add_task()
    daemon.tick()
    left = daemon.add_task()
    daemon.leave_in_preflight(left)

    daemon.configure("")  # a restarted daemon
    daemon.tick()
    assert daemon.states(running, left) == ["running", "queued"]
    assert daemon.audit(left) == [("preflight_reset", {})]


def test_a_later_tick_does_not_reset_a_task_in_preflight(daemon):
    daemon.tick()
    task_id = daemon.add_task()
    daemon.leave_in_preflight(task_id)
    for _ in range(3):
        daemon.tick()
    assert daemon.states(task_id) == ["preflight"]
    assert daemon.audit(task_id) == []


def test_a_reset_that_failed_is_tried_again(daemon):
    task_id = daemon.add_task()
    daemon.leave_in_preflight(task_id)
    daemon.write(
        "CREATE TRIGGER broken BEFORE INSERT ON audit BEGIN SELECT RAISE(ABORT, 'broken'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="broken"):
        daemon.scheduler.tick()
    assert daemon.states(task_id) == ["preflight"]

    daemon.write("DROP TRIGGER broken")
    daemon.tick()
    assert daemon.states(task_id) == ["running"]
    assert daemon.audit(task_id)[0] == ("preflight_reset", {})


# The endpoint


def _raise_label(daemon, label):
    """A check during which the user raises the task's label. It passes."""

    def check(task, path):
        daemon.write("UPDATE tasks SET label = ? WHERE id = ?", label, task.id)
        return Check(True, "fake", "")

    return check


def test_a_dispatch_goes_from_the_class_to_the_endpoint_to_the_checks(daemon, monkeypatch):
    events = []

    def step(name, result):
        def record(*args, **options):
            events.append(name)
            return result

        return record

    monkeypatch.setattr(scheduler_module, "class_spec", step("class", None))
    daemon.choose = step("choose", "fake-endpoint")
    daemon.check = step("check", Check(True, "fake", ""))
    daemon.version = step("version", "1.2.3")
    daemon.allows = step("allows", True)
    spawn = daemon.spawner.spawn
    monkeypatch.setattr(
        daemon.spawner, "spawn", lambda *args: (events.append("spawn"), spawn(*args))[1]
    )
    task_id = daemon.add_task()
    daemon.tick()
    assert daemon.states(task_id) == ["running"]
    assert events == ["class", "choose", "check", "version", "allows", "spawn"]


def test_the_attempt_has_the_endpoint_chosen_for_its_task(daemon):
    daemon.configure("scheduler: { workers: 2 }")
    tasks = [daemon.add_task(), daemon.add_task()]
    asked = []
    daemon.choose = lambda task: f"endpoint-{task.id}"
    daemon.allows = lambda endpoint, task: asked.append((endpoint, task.id)) is None
    daemon.tick()
    chosen = [(f"endpoint-{task_id}", task_id) for task_id in tasks]
    assert [(attempt.endpoint, attempt.task_id) for attempt in daemon.attempts()] == chosen
    assert asked == chosen
    assert [task.id for task in daemon.chosen] == tasks


@pytest.mark.parametrize(
    ("error", "code", "name", "reason"),
    [
        (
            EvalwrightError(ErrorCode.LABEL_BLOCKED, MARKER, {"check": "label", "hint": HINT}),
            "LABEL_BLOCKED",
            "label",
            f"label: {HINT}",
        ),
        (
            EvalwrightError(ErrorCode.SELFTEST_REQUIRED, MARKER, {"check": "selftest"}),
            "SELFTEST_REQUIRED",
            "selftest",
            "selftest",
        ),
        (RuntimeError(MARKER), "PREFLIGHT_FAILED", "RuntimeError", "RuntimeError"),
    ],
    ids=["label", "self-test", "bug"],
)
def test_a_task_without_an_endpoint_fails_for_good_before_any_check(
    daemon, capfd, caplog, error, code, name, reason
):
    first, second = daemon.add_task(), daemon.add_task()
    choose = daemon.choose

    def fail(task):
        raise error

    daemon.choose = fail
    daemon.tick()

    task = daemon.store.get_task(first)
    assert (task.state, task.fail_code, task.fail_reason) == ("failed", code, reason)
    assert daemon.audit(first) == [
        ("preflight_started", {}),
        ("preflight_failed", {"check": name, "code": code}),
    ]
    assert daemon.checked == []
    assert daemon.version_calls == 0
    daemon.assert_nothing_started()
    assert daemon.spawner.spawns == []
    assert MARKER not in "\n".join(daemon.conn.iterdump())
    assert MARKER not in "".join(capfd.readouterr()) + caplog.text

    daemon.choose = choose
    daemon.clock.advance(3600)
    daemon.tick()
    assert daemon.states(first, second) == ["failed", "running"]


def test_a_class_that_does_not_load_fails_the_task_with_its_own_code(daemon):
    task_id = daemon.add_task(class_="unknown")
    daemon.tick()
    task = daemon.store.get_task(task_id)
    assert (task.state, task.fail_code, task.fail_reason) == ("failed", "NOT_FOUND", None)
    assert daemon.audit(task_id)[-1] == ("preflight_failed", {"check": None, "code": "NOT_FOUND"})
    assert daemon.chosen == daemon.checked == []
    daemon.assert_nothing_started()


def test_a_label_raised_beyond_the_endpoint_during_the_checks_stops_the_dispatch(daemon):
    task_id = daemon.add_task(label=TaskLabel.PUBLIC)
    waiting = daemon.add_task(label=TaskLabel.PUBLIC)
    daemon.allows = lambda endpoint, task: task.label is TaskLabel.PUBLIC
    daemon.check = _raise_label(daemon, TaskLabel.WORK_CONFIDENTIAL)
    daemon.tick()

    task = daemon.store.get_task(task_id)
    assert (task.state, task.fail_code) == ("failed", "LABEL_BLOCKED")
    assert (task.fail_reason, task.finished_at) == ("endpoint_label", NOW)
    assert daemon.audit(task_id) == [
        ("preflight_started", {}),
        ("preflight_failed", {"check": "endpoint_label", "code": "LABEL_BLOCKED"}),
    ]
    assert len(daemon.chosen) == 1  # not chosen again, and the tick ended
    assert daemon.states(waiting) == ["queued"]
    daemon.assert_nothing_started()
    assert daemon.spawner.spawns == []

    daemon.clock.advance(3600)
    daemon.check = lambda task, path: Check(True, "fake", "")
    daemon.tick()
    assert daemon.states(task_id, waiting) == ["failed", "running"]


def test_a_raised_label_that_the_endpoint_also_allows_does_not_stop_the_dispatch(daemon):
    task_id = daemon.add_task(label=TaskLabel.PUBLIC)
    daemon.allows = lambda endpoint, task: task.label is TaskLabel.WORK_CONFIDENTIAL
    daemon.check = _raise_label(daemon, TaskLabel.WORK_CONFIDENTIAL)
    daemon.tick()
    assert daemon.states(task_id) == ["running"]
    assert len(daemon.chosen) == 1
    [spawned] = daemon.spawner.spawns
    assert spawned.task.label is TaskLabel.WORK_CONFIDENTIAL


def test_a_task_cancelled_after_its_label_was_raised_stays_cancelled(daemon):
    task_id = daemon.add_task(label=TaskLabel.PUBLIC)
    daemon.allows = lambda endpoint, task: task.label is TaskLabel.PUBLIC
    raise_label = _raise_label(daemon, TaskLabel.PRIVATE)

    def check(task, path):
        result = raise_label(task, path)
        daemon.cancel(task.id)
        return result

    daemon.check = check
    daemon.tick()
    assert daemon.states(task_id) == ["cancelled"]
    assert daemon.store.get_task(task_id).fail_code is None


def test_a_retry_chooses_again(daemon, monkeypatch):
    daemon.configure("scheduler: { workers: 2 }")
    moved, blocked = daemon.add_task(), daemon.add_task()
    config = {moved: ["one", "two"], blocked: ["one"]}

    def choose(task):
        if not config[task.id]:
            raise EvalwrightError(ErrorCode.LABEL_BLOCKED, "", {"check": "endpoint_label"})
        return config[task.id][0]

    daemon.choose = choose
    with monkeypatch.context() as patch:
        _refuse(daemon, patch, lambda task: True)
        daemon.tick(), daemon.tick()  # each ends after a runner that can't be started
    before = daemon.attempts()
    assert [(attempt.task_id, attempt.endpoint) for attempt in before] == [
        (moved, "one"),
        (blocked, "one"),
    ]

    for endpoints in config.values():
        endpoints.remove("one")
    daemon.clock.advance(60)
    daemon.tick()
    assert daemon.states(moved, blocked) == ["running", "failed"]
    assert daemon.store.get_task(blocked).fail_code == "LABEL_BLOCKED"
    *unchanged, second = daemon.attempts()
    assert unchanged == before
    assert (second.task_id, second.n, second.endpoint) == (moved, 2, "two")


# Preflight


def test_a_check_gets_the_picked_task_and_its_folder(daemon):
    task_id = daemon.add_task()
    daemon.tick()
    [(task, path)] = daemon.checked
    assert (task.id, task.state) == (task_id, TaskState.PREFLIGHT)
    assert path == daemon.home / "tasks" / str(task_id)


@pytest.mark.parametrize(
    ("check", "code", "name", "reason"),
    [
        pytest.param(
            lambda task, path: Check(False, "disk_space", HINT),
            "PREFLIGHT_FAILED",
            "disk_space",
            f"disk_space: {HINT}",
            id="check-and-hint",
        ),
        pytest.param(
            _raiser(EvalwrightError(ErrorCode.SELFTEST_REQUIRED, MARKER, {"check": "selftest"})),
            "SELFTEST_REQUIRED",
            "selftest",
            "selftest",
            id="only-a-check",
        ),
        pytest.param(
            _raiser(EvalwrightError(ErrorCode.SELFTEST_REQUIRED, MARKER, {"hint": HINT})),
            "SELFTEST_REQUIRED",
            None,
            HINT,
            id="only-a-hint",
        ),
        pytest.param(
            _raiser(EvalwrightError(ErrorCode.SELFTEST_REQUIRED, MARKER)),
            "SELFTEST_REQUIRED",
            None,
            None,
            id="neither",
        ),
        pytest.param(
            _raiser(RuntimeError(MARKER)),
            "PREFLIGHT_FAILED",
            "RuntimeError",
            "RuntimeError",
            id="has-a-bug",
        ),
    ],
)
def test_a_failed_preflight_fails_the_task_for_good(
    daemon, capfd, caplog, check, code, name, reason
):
    first, second = daemon.add_task(), daemon.add_task()
    daemon.check = check

    daemon.tick()

    task = daemon.store.get_task(first)
    assert (task.state, task.fail_code, task.fail_reason) == (TaskState.FAILED, code, reason)
    assert task.finished_at == NOW
    assert daemon.audit(first) == [
        ("preflight_started", {}),
        ("preflight_failed", {"check": name, "code": code}),
    ]
    daemon.assert_nothing_started()
    assert daemon.spawner.spawns == []
    # A hint is kept in fail_reason and nowhere else. A message isn't kept: it may hold a path.
    dump = "\n".join(daemon.conn.iterdump())
    output = "".join(capfd.readouterr()) + caplog.text
    assert dump.count(HINT) == (1 if reason and HINT in reason else 0)
    assert HINT not in output
    assert MARKER not in dump + output

    daemon.check = lambda task, path: Check(True, "fake", "")
    daemon.clock.advance(3600)
    daemon.tick()
    daemon.tick()
    assert daemon.states(first, second) == ["failed", "running"]
    assert [spawned.task.id for spawned in daemon.spawner.spawns] == [second]


def _reason_for(daemon, data):
    """The ``fail_reason`` of a new task whose check raises an error with this ``data``."""
    task_id = daemon.add_task()
    daemon.check = _raiser(EvalwrightError(ErrorCode.PREFLIGHT_FAILED, MARKER, data))
    daemon.tick()
    return daemon.store.get_task(task_id).fail_reason


@pytest.mark.parametrize("hint", [None, "", 7, ["x"], " \n", "\u202e"], ids=ascii)
def test_a_hint_without_text_is_no_hint(daemon, hint):
    assert _reason_for(daemon, {"check": "login", "hint": hint}) == "login"
    assert _reason_for(daemon, {"hint": hint}) is None


def test_the_reason_is_one_line_without_control_characters(daemon):
    hint = " sign\r\n\tin\u2028to \u202e the\x1b[31m ho\u200bst\x00\x85again\udcff\n"
    reason = _reason_for(daemon, {"check": "lo\ngin", "hint": hint})
    assert reason == "lo gin: sign in to the[31m host again"


def test_a_long_reason_is_cut_to_200_characters(daemon):
    reason = _reason_for(daemon, {"check": "login", "hint": "x" * 500})
    assert reason == "login: " + "x" * 193


@pytest.mark.parametrize("inside", ["", "\u200b", "\x00"], ids=ascii)
def test_a_token_in_a_hint_is_redacted(daemon, inside):
    token = FAKE_TOKENS[0][1]
    hint = f"drop {token[:10]}{inside}{token[10:]} now"
    assert _reason_for(daemon, {"check": "login", "hint": hint}) == "login: drop [REDACTED] now"


def test_no_fragment_of_a_token_is_left_at_the_cut(daemon):
    hint = "." * 195 + FAKE_TOKENS[0][1]
    assert _reason_for(daemon, {"hint": hint}) == "." * 195 + "[REDA"


@pytest.mark.parametrize("failing", ["choose", "check", "version"])
def test_a_failure_while_the_daemon_stops_leaves_the_task_to_the_next_start(daemon, failing):
    first, second = daemon.add_task(), daemon.add_task()
    asked = []

    def stops_within(seconds):
        assert not daemon.conn.in_transaction  # it waits
        asked.append(seconds)
        return True

    def fail(*args):
        raise RuntimeError(MARKER)

    passing = getattr(daemon, failing)
    setattr(daemon, failing, fail)
    daemon.scheduler.stops_within = stops_within
    daemon.tick()
    assert asked == [1]
    assert daemon.states(first, second) == ["preflight", "queued"]
    assert daemon.audit(first) == [("preflight_started", {})]
    daemon.assert_nothing_started()

    setattr(daemon, failing, passing)
    daemon.configure("")  # a restarted daemon
    daemon.tick()
    assert daemon.states(first, second) == ["running", "queued"]
    assert daemon.audit(first)[1] == ("preflight_reset", {})


@pytest.mark.parametrize("ok", [True, False], ids=["passes", "fails"])
def test_a_task_cancelled_during_its_checks_stays_cancelled(daemon, ok):
    task_id = daemon.add_task()

    def check(task, path):
        daemon.cancel(task.id)
        return Check(ok, "fake", "")

    daemon.check = check
    daemon.tick()

    assert daemon.states(task_id) == ["cancelled"]
    assert daemon.store.get_task(task_id).fail_code is None
    assert [action for action, _ in daemon.audit(task_id)] == ["preflight_started", "cancelled"]
    daemon.assert_nothing_started()
    assert daemon.spawner.spawns == []


@pytest.mark.parametrize("ok", [True, False], ids=["passes", "fails"])
def test_a_task_cancelled_during_its_checks_does_not_end_the_tick(daemon, ok):
    first, second = daemon.add_task(), daemon.add_task()

    def check(task, path):
        if task.id == second:
            return Check(True, "fake", "")
        daemon.cancel(task.id)
        return Check(ok, "fake", "")

    daemon.check = check
    daemon.tick()
    assert daemon.states(first, second) == ["cancelled", "running"]


def test_a_failed_preflight_ends_the_tick(daemon):
    daemon.configure("scheduler: { workers: 2 }")
    tasks = [daemon.add_task(source_key=f"key-{n}") for n in range(3)]
    daemon.check = lambda task, path: Check(task.id != tasks[0], "fake", "")
    daemon.tick()
    assert daemon.states(*tasks) == ["failed", "queued", "queued"]
    daemon.tick()
    assert daemon.states(*tasks) == ["failed", "running", "running"]


# Dispatch


def test_a_dispatch_creates_the_attempt(daemon):
    task_id = daemon.add_task()
    daemon.tick()

    [attempt] = daemon.attempts()
    assert (attempt.task_id, attempt.n, attempt.state) == (task_id, 1, "running")
    assert (attempt.endpoint, attempt.harness, attempt.harness_version) == (
        "fake-endpoint",
        "fake-harness",
        "1.2.3",
    )
    assert attempt.started_at == NOW
    assert len(attempt.uid) == 26
    assert attempt.uid == new_ulid(NOW * 1000, _rng())
    assert attempt.evidence_dir == str(daemon.home / "evidence" / attempt.uid)
    assert not (daemon.home / "evidence").exists()
    assert daemon.audit(task_id) == [("preflight_started", {}), ("attempt_started", {"attempt": 1})]

    [spawned] = daemon.spawner.spawns
    assert spawned.attempt == attempt
    assert type(spawned.attempt.state) is AttemptState
    assert spawned.task == daemon.store.get_task(task_id)


def test_the_harness_version_is_read_once_for_each_dispatch(daemon):
    daemon.configure("scheduler: { workers: 2 }")
    daemon.tick()
    assert daemon.version_calls == 0  # the queue is empty

    failing = daemon.add_task()
    daemon.check = lambda task, path: Check(False, "fake", "")
    daemon.tick()
    assert daemon.states(failing) == ["failed"]
    assert daemon.version_calls == 0

    daemon.check = lambda task, path: Check(True, "fake", "")
    daemon.version = lambda: f"1.2.{daemon.version_calls}"
    daemon.add_task(), daemon.add_task()
    daemon.tick()
    assert daemon.version_calls == 2
    assert [attempt.harness_version for attempt in daemon.attempts()] == ["1.2.1", "1.2.2"]


def test_a_version_that_changed_since_the_choice_fails_the_task_for_good(daemon):
    first, second = daemon.add_task(), daemon.add_task()
    versions = iter(["1.2.3", "1.2.4", "1.2.4", "1.2.4"])
    daemon.tested_version = daemon.version = lambda: next(versions)

    daemon.tick()

    task = daemon.store.get_task(first)
    name = "selftest_present"
    assert (task.state, task.fail_code, task.fail_reason) == ("failed", "SELFTEST_REQUIRED", name)
    assert daemon.audit(first) == [
        ("preflight_started", {}),
        ("preflight_failed", {"check": name, "code": "SELFTEST_REQUIRED"}),
    ]
    daemon.assert_nothing_started()
    assert daemon.spawner.spawns == []

    daemon.clock.advance(3600)
    daemon.tick()  # the version is the same at both readings
    assert daemon.states(first, second) == ["failed", "running"]
    assert [attempt.harness_version for attempt in daemon.attempts()] == ["1.2.4"]


@pytest.mark.parametrize(
    "error",
    [RuntimeError(MARKER), EvalwrightError(ErrorCode.SELFTEST_REQUIRED, MARKER, {"check": MARKER})],
    ids=["runtime-error", "own-type"],
)
def test_a_version_that_cannot_be_read_fails_the_task(daemon, capfd, caplog, error):
    first, second = daemon.add_task(), daemon.add_task()

    def fail():
        raise error

    daemon.version = fail
    daemon.tick()

    name = type(error).__name__
    task = daemon.store.get_task(first)
    assert (task.state, task.fail_code, task.fail_reason) == ("failed", "PREFLIGHT_FAILED", name)
    assert daemon.audit(first) == [
        ("preflight_started", {}),
        ("preflight_failed", {"check": name, "code": "PREFLIGHT_FAILED"}),
    ]
    daemon.assert_nothing_started()
    assert daemon.spawner.spawns == []
    assert MARKER not in "\n".join(daemon.conn.iterdump())
    assert MARKER not in "".join(capfd.readouterr()) + caplog.text

    daemon.version = lambda: "1.2.3"
    daemon.tick()
    assert daemon.states(first, second) == ["failed", "running"]


def test_a_task_cancelled_while_the_version_is_read_stays_cancelled(daemon):
    task_id = daemon.add_task()

    def fail():
        daemon.cancel(task_id)
        raise RuntimeError(MARKER)

    daemon.version = fail
    daemon.tick()
    assert daemon.states(task_id) == ["cancelled"]
    assert daemon.store.get_task(task_id).fail_code is None
    daemon.assert_nothing_started()


def test_a_retry_is_a_new_attempt(daemon):
    task_id = daemon.add_task()
    daemon.write(
        "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
        "started_at, evidence_dir) VALUES ('uid-1', ?, 1, 'fake', 'fake', '1', 'error', 0, 'e')",
        task_id,
    )
    daemon.tick()
    old, new = daemon.attempts()
    assert (old.n, old.uid, old.state) == (1, "uid-1", "error")
    assert (new.n, new.state) == (2, "running")
    assert new.uid != old.uid


@pytest.mark.parametrize(
    ("config", "ttl"), [("", 1500), ("scheduler: { lease_ttl_minutes: 30 }", 1800)]
)
def test_the_lease_names_the_runner(daemon, config, ttl):
    daemon.configure(config)
    task_id = daemon.add_task(source_key="key-1")
    daemon.tick()

    [attempt] = daemon.attempts()
    [(pid, started_at)] = daemon.spawner.processes.items()
    assert started_at == STARTED_AT != NOW
    assert [Lease(*row) for row in daemon.rows("leases")] == [
        Lease(
            attempt_id=attempt.id,
            task_id=task_id,
            source_key="key-1",
            holder_pid=pid,
            holder_started_at=STARTED_AT,
            harness_pgid=None,
            harness_started_at=None,
            harness_gone_at=None,
            stop_started_at=None,
            expires_at=NOW + ttl,
            heartbeat_at=NOW,
        )
    ]


def test_only_the_hashes_of_the_two_tokens_are_stored(daemon):
    task_id = daemon.add_task()
    daemon.tick()

    [attempt] = daemon.attempts()
    [spawned] = daemon.spawner.spawns
    tokens = (spawned.runner_token, spawned.bridge_token)
    assert tokens[0] != tokens[1]
    rows = daemon.conn.execute(
        "SELECT kind, task_id, attempt_id, token_hash, revoked_at FROM identities ORDER BY kind"
    ).fetchall()
    assert rows == [
        (kind, task_id, attempt.id, hashlib.sha256(token.encode()).hexdigest(), None)
        for kind, token in zip(("worker", "worker_bridge"), tokens, strict=True)
    ]
    dump = "\n".join(daemon.conn.iterdump())
    assert rows[0][3] in dump  # so the rows are in what is searched
    assert all(token not in dump for token in tokens)


# A dispatch that fails


def _assert_lost(daemon, task_id, error):
    """The first attempt ended now as ``worker_lost``, and its task waits for the second one."""
    now = daemon.clock.now()
    [attempt] = daemon.attempts()
    assert (attempt.n, attempt.state) == (1, "worker_lost")
    assert (attempt.terminal_reason, attempt.ended_at) == ("worker_lost", now)
    assert daemon.conn.execute("SELECT revoked_at FROM identities").fetchall() == [(now,), (now,)]
    assert daemon.rows("leases") == []
    task = daemon.store.get_task(task_id)
    assert (task.state, task.not_before) == (TaskState.QUEUED, now + 60)
    assert daemon.audit(task_id) == [
        ("preflight_started", {}),
        ("attempt_started", {"attempt": 1}),
        ("attempt_ended", {"attempt": 1, "terminal_reason": "worker_lost", "error": error}),
        ("requeued", {"attempt": 1, "reason": "worker_lost"}),
    ]


def _refuse(daemon, monkeypatch, refused):
    """Make the spawner raise for every task that ``refused(task)`` is true of."""
    spawn = daemon.spawner.spawn

    def spawn_or_raise(task, *args):
        if refused(task):
            raise OSError(MARKER)
        return spawn(task, *args)

    monkeypatch.setattr(daemon.spawner, "spawn", spawn_or_raise)


def test_a_failed_spawn_ends_the_attempt_as_a_lost_worker(daemon, monkeypatch, capfd, caplog):
    task_id = daemon.add_task()
    seen = []

    def spawn(*args):
        seen.append([len(daemon.rows(table)) for table in ("attempts", "identities")])
        daemon.clock.advance(5)  # so the end and the delay count from the failure
        raise OSError(MARKER)

    monkeypatch.setattr(daemon.spawner, "spawn", spawn)
    daemon.tick()

    assert seen == [[1, 2]]  # so the failure came after the tokens were issued
    _assert_lost(daemon, task_id, "OSError")
    assert daemon.spawner.signals == []
    assert MARKER not in "\n".join(daemon.conn.iterdump())
    assert MARKER not in "".join(capfd.readouterr()) + caplog.text


@pytest.mark.parametrize(
    ("raised", "error"),
    [
        pytest.param(None, "RuntimeError", id="is-none"),
        pytest.param(OSError(MARKER), "OSError", id="raises"),
    ],
)
def test_a_runner_without_a_start_time_gets_no_lease_and_is_stopped(
    daemon, monkeypatch, capfd, caplog, raised, error
):
    task_id = daemon.add_task()

    def process_started_at(pid):
        if raised is not None:
            raise raised

    monkeypatch.setattr(daemon.spawner, "process_started_at", process_started_at)
    daemon.tick()

    _assert_lost(daemon, task_id, error)
    [pid] = daemon.spawner.processes
    assert daemon.spawner.signals == [(pid, signal.SIGTERM, False)]
    assert MARKER not in "\n".join(daemon.conn.iterdump())
    assert MARKER not in "".join(capfd.readouterr()) + caplog.text


def test_a_failed_spawn_does_not_block_the_next_task(daemon, monkeypatch):
    first, second = daemon.add_task(), daemon.add_task()
    _refuse(daemon, monkeypatch, lambda task: task.id == first)
    daemon.tick()
    assert daemon.states(first, second) == ["queued", "queued"]
    daemon.tick()
    assert daemon.states(first, second) == ["queued", "running"]


def test_a_failed_spawn_ends_the_tick(daemon, monkeypatch):
    daemon.configure("scheduler: { workers: 2 }")
    tasks = [daemon.add_task(source_key=f"key-{n}") for n in range(3)]
    _refuse(daemon, monkeypatch, lambda task: task.id == tasks[0])
    daemon.tick()
    assert daemon.states(*tasks) == ["queued", "queued", "queued"]
    assert daemon.store.get_task(tasks[0]).not_before == NOW + 60
    daemon.tick()
    assert daemon.states(*tasks) == ["queued", "running", "running"]


def test_a_task_whose_runner_never_starts_fails_after_attempt_4(daemon, monkeypatch):
    task_id = daemon.add_task()
    _refuse(daemon, monkeypatch, lambda task: True)
    for n, delay in enumerate((60, 300, 1500), start=1):
        daemon.tick()
        assert len(daemon.attempts()) == n
        task = daemon.store.get_task(task_id)
        assert (task.state, task.not_before) == (TaskState.QUEUED, daemon.clock.now() + delay)
        daemon.clock.advance(delay)
    daemon.tick()

    assert daemon.states(task_id) == ["failed"]
    assert [attempt.n for attempt in daemon.attempts()] == [1, 2, 3, 4]
    assert daemon.audit(task_id)[-1] == ("failed", {"attempt": 4, "reason": "worker_lost"})
    revoked = daemon.conn.execute("SELECT revoked_at IS NOT NULL FROM identities").fetchall()
    assert revoked == [(1,)] * 8
    assert daemon.rows("leases") == []


def _assert_undone(daemon, task_id):
    """No attempt is left, the task waits for the next start, and the runner got one SIGTERM."""
    assert not daemon.conn.in_transaction
    daemon.assert_nothing_started()
    assert daemon.states(task_id) == ["preflight"]
    assert daemon.audit(task_id) == [("preflight_started", {})]
    [pid] = daemon.spawner.processes  # so the failure came after the spawn
    assert daemon.spawner.signals == [(pid, signal.SIGTERM, False)]


def test_a_lease_that_cannot_be_added_undoes_the_dispatch(daemon):
    task_id = daemon.add_task()
    daemon.write(
        "CREATE TRIGGER broken BEFORE INSERT ON leases BEGIN SELECT RAISE(ABORT, 'broken'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="broken"):
        daemon.scheduler.tick()
    _assert_undone(daemon, task_id)


def test_a_failed_commit_undoes_the_dispatch(daemon):
    task_id = daemon.add_task()
    # The key is deferred, so the lease goes in and only the COMMIT fails.
    daemon.write("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    daemon.write("CREATE TABLE child (id INTEGER REFERENCES parent DEFERRABLE INITIALLY DEFERRED)")
    daemon.write(
        "CREATE TRIGGER broken AFTER INSERT ON leases BEGIN INSERT INTO child VALUES (1); END"
    )
    statements = []
    daemon.conn.set_trace_callback(statements.append)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        daemon.scheduler.tick()
    daemon.conn.set_trace_callback(None)

    assert statements[-2:] == ["COMMIT", "ROLLBACK"]
    _assert_undone(daemon, task_id)


def test_a_database_error_while_a_lost_attempt_is_ended_undoes_it(daemon, monkeypatch):
    task_id = daemon.add_task()
    monkeypatch.setattr(daemon.spawner, "process_started_at", lambda pid: None)
    daemon.write(
        "CREATE TRIGGER broken BEFORE UPDATE ON attempts BEGIN SELECT RAISE(ABORT, 'broken'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="broken") as raised:
        daemon.scheduler.tick()

    assert raised.value.__context__ is None  # it doesn't carry the spawner's error into a log
    _assert_undone(daemon, task_id)


# Leases that run out or whose runner is dead


def test_an_expired_lease_is_stopped_and_keeps_its_slot(daemon):
    first, second = daemon.add_task(), daemon.add_task()
    daemon.tick()
    daemon.start_harness()
    [runner] = [pid for pid in daemon.spawner.processes if pid != GROUP]

    daemon.clock.advance(TTL)
    daemon.tick()
    [attempt] = daemon.attempts()
    assert (attempt.terminal_reason, attempt.state) == ("lease_lost", "worker_lost")
    assert daemon.spawner.signals == [
        (runner, signal.SIGTERM, False),
        (GROUP, signal.SIGTERM, True),
    ]
    assert daemon.states(first, second) == ["running", "queued"]

    daemon.clock.advance(30)
    daemon.tick()
    assert daemon.spawner.signals[2:] == [
        (runner, signal.SIGKILL, False),
        (GROUP, signal.SIGKILL, True),
    ]
    assert daemon.states(first, second) == ["running", "queued"]
    assert len(daemon.spawner.spawns) == 1

    # The tick that deletes the lease gives its slot to the next task.
    daemon.end_processes()
    daemon.tick()
    assert daemon.states(first, second) == ["queued", "running"]
    assert [Lease(*row).task_id for row in daemon.rows("leases")] == [second]


def test_a_harness_whose_runner_is_dead_keeps_the_slot_only_until_it_is_gone(daemon):
    first, second = daemon.add_task(), daemon.add_task()
    daemon.tick()
    [runner] = daemon.spawner.processes
    daemon.start_harness()
    del daemon.spawner.processes[runner]

    daemon.clock.advance(10)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        daemon.spawner.signals.clear()
        daemon.tick()
        assert daemon.spawner.signals == [(GROUP, sig, True)]
        assert daemon.states(first, second) == ["running", "queued"]
        assert len(daemon.spawner.spawns) == 1
        daemon.clock.advance(30)
    [attempt] = daemon.attempts()
    assert (attempt.terminal_reason, attempt.ended_at) == ("worker_lost", NOW + 10)

    daemon.end_processes()
    daemon.tick()
    assert daemon.states(first, second) == ["queued", "running"]
    assert [Lease(*row).task_id for row in daemon.rows("leases")] == [second]


def test_a_cancelled_task_whose_runner_is_dead_frees_its_slot(daemon):
    first, second = daemon.add_task(), daemon.add_task()
    daemon.tick()
    daemon.store.transition(
        first, TaskState.RUNNING, TaskState.CANCELLED, actor="user", action="cancelled", meta={}
    )
    daemon.clock.advance(10)
    daemon.tick()
    assert daemon.states(first, second) == ["cancelled", "queued"]  # its runner is alive

    daemon.end_processes()
    daemon.tick()
    assert daemon.states(first, second) == ["cancelled", "running"]
    assert [Lease(*row).task_id for row in daemon.rows("leases")] == [second]


def test_a_lease_being_stopped_keeps_its_source_key(daemon):
    daemon.configure("scheduler: { workers: 2 }")
    stopping = daemon.add_task(source_key="key-1")
    daemon.tick()
    same, other = daemon.add_task(source_key="key-1"), daemon.add_task(source_key="key-2")
    daemon.clock.advance(TTL)
    daemon.tick()
    leases = [Lease(*row) for row in daemon.rows("leases")]
    assert {lease.task_id: lease.stop_started_at for lease in leases} == {
        stopping: NOW + TTL,
        other: None,
    }
    assert daemon.states(stopping, same, other) == ["running", "queued", "running"]


def test_a_stopped_task_is_dispatched_again_after_its_delay(daemon):
    task_id = daemon.add_task(source_key="key-1")
    daemon.tick()
    daemon.start_harness()
    daemon.clock.advance(TTL)
    daemon.tick()
    daemon.end_processes()
    daemon.clock.advance(10)
    daemon.tick()

    assert daemon.rows("leases") == []
    task = daemon.store.get_task(task_id)
    assert (task.state, task.not_before) == (TaskState.QUEUED, daemon.clock.now() + 60)
    daemon.clock.advance(59)
    daemon.tick()
    assert daemon.states(task_id) == ["queued"]
    assert len(daemon.spawner.spawns) == 1

    daemon.clock.advance(1)
    daemon.tick()
    assert daemon.states(task_id) == ["running"]
    old, new = daemon.attempts()
    assert (old.n, old.state) == (1, "worker_lost")
    assert (new.n, new.state) == (2, "running")
    assert new.uid != old.uid
    assert new.evidence_dir == str(daemon.home / "evidence" / new.uid)
    [lease] = [Lease(*row) for row in daemon.rows("leases")]
    assert (lease.attempt_id, lease.stop_started_at) == (new.id, None)
    assert lease.expires_at == daemon.clock.now() + TTL
    first, second = daemon.spawner.spawns
    tokens = {first.runner_token, first.bridge_token, second.runner_token, second.bridge_token}
    assert len(tokens) == 4


def test_the_ttl_and_the_delay_are_those_of_the_config(daemon):
    daemon.configure("scheduler: { lease_ttl_minutes: 30, backoff_minutes: [2, 5, 25] }")
    task_id = daemon.add_task()
    daemon.tick()

    daemon.clock.advance(1799)
    daemon.tick()
    [attempt] = daemon.attempts()
    assert (attempt.state, attempt.terminal_reason) == ("running", None)
    assert daemon.spawner.signals == []

    daemon.clock.advance(1)
    daemon.tick()
    [attempt] = daemon.attempts()
    assert (attempt.terminal_reason, attempt.ended_at) == ("lease_lost", NOW + 1800)

    daemon.end_processes()
    daemon.tick()
    task = daemon.store.get_task(task_id)
    assert (task.state, task.not_before) == (TaskState.QUEUED, NOW + 1800 + 120)
