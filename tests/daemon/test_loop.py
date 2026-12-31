"""The scheduler loop: when it ticks, what it survives, and the scheduler it runs.

Most tests call ``run`` in the test's own thread, with a ``wait`` that does the test's next step.
"""

import base64
import fcntl
import json
import subprocess
import sys
import threading
from contextlib import closing, contextmanager
from functools import partial
from importlib import resources

import loop_processes
import pytest
from daemon.test_earlier import Home as DecidedHome
from daemon.test_earlier import Signer, review
from daemon.test_evals import NoHarness
from loop_processes import PASSING, ReviewHarness, pass_self_test
from task_daemon import FIXTURE_URL, NOW, fixture_driver, serve

from evalwright.adapters import claude_settings
from evalwright.adapters.base import SelfTestReport
from evalwright.adapters.claude_code import policy_hash
from evalwright.classes.loader import class_spec
from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.types import TaskLabel
from evalwright.daemon import earlier, selftests, server
from evalwright.daemon.context import build_context
from evalwright.daemon.leases import FakeSpawner
from evalwright.daemon.loop import EndpointChooser, SchedulerLoop, open_scheduler
from evalwright.daemon.replays import REPLAY_DIR
from evalwright.daemon.server import Daemon
from evalwright.daemon.spawner import ProcessSpawner
from evalwright.daemon.tasks import add_task
from evalwright.drivers.fake import FakeDriver, FakeSource
from evalwright.drivers.fixture import FixtureDriver
from evalwright.store import db
from evalwright.store.repo import SqliteStore, transaction

WAIT_S = 30  # far longer than anything here takes
TICK_S = 7
NEVER_S = 100_000  # a tick interval that no test lives to see the end of
MARKER = "marker-51be"
URLS = tuple(f"https://example.com/x/y/pull/{n}" for n in (1, 2))
FAILING = SelfTestReport(False, '{"probes": []}', None)


def endpoints_config(*entries, **others):
    """A config with an endpoint for each ID, labels and region, in that order.

    Only the first is a ``cloud_profile``, so that no endpoint has the auth path of the other.
    """
    endpoints = [
        {
            "id": id_,
            "harness": "claude_code",
            "auth": "subscription_login" if index else "cloud_profile",
            "labels": labels,
            "env": {"CLAUDE_CODE_USE_BEDROCK": "1", "EXAMPLE_REGION": region},
        }
        for index, (id_, labels, region) in enumerate(entries)
    ]
    return json.dumps({"endpoints": endpoints} | others)  # JSON is YAML too


ONE_EACH = endpoints_config(
    ("open", ["public"], "region-1"), ("work", ["work_confidential"], "region-2")
)
BOTH_PUBLIC = endpoints_config(
    ("one", ["public"], "region-1"), ("two", ["public", "work_confidential"], "region-2")
)


class Steps:
    """A ``wait`` that does one step per call and then returns. After the last, the loop stops."""

    def __init__(self, *steps):
        self.loop = None
        self.seen = []  # whether the event was set, and the seconds, of each call
        self._steps = list(steps)

    def __call__(self, event, seconds):
        self.seen.append((event.is_set(), seconds))
        if self._steps:
            self._steps.pop(0)()
        else:
            self.loop.stop()


class RecordingScheduler:
    """A scheduler and the ``open_scheduler`` for it. ``events`` is what happened, in order."""

    def __init__(self, on_tick=lambda n: None):
        self.events = []
        self.ticks = 0
        self._on_tick = on_tick

    @contextmanager
    def open(self):
        self.events.append("open")
        try:
            yield self
        finally:
            self.events.append("close")

    def tick(self):
        self.events.append("tick")
        self.ticks += 1
        self._on_tick(self.ticks)


def run_steps(opener, *steps, **options):
    """Run a loop to its end in this thread. Returns its ``wait``."""
    wait = Steps(*steps)
    wait.loop = SchedulerLoop(opener, TICK_S, wait, **options)
    wait.loop.run()
    return wait


@contextmanager
def in_thread(loop):
    """Run the loop in a thread until the block ends."""
    thread = threading.Thread(target=loop.run, daemon=True)
    thread.start()
    try:
        yield thread
    finally:
        loop.stop()
        thread.join(WAIT_S)
        assert not thread.is_alive(), "the loop did not stop"


def nothing():
    pass


# When it ticks


@pytest.mark.usefixtures("no_hang")
def test_it_ticks_at_start_and_after_each_wait():
    scheduler = RecordingScheduler()
    wait = run_steps(scheduler.open, nothing, nothing)
    assert scheduler.events == ["open", "tick", "tick", "tick", "close"]
    assert wait.seen == [(False, TICK_S)] * 3


@pytest.mark.usefixtures("no_hang")
def test_a_wake_during_a_tick_ends_the_next_wait_only():
    def wake_in_the_second(n):
        if n == 2:
            wait.loop.wake()

    scheduler = RecordingScheduler(wake_in_the_second)
    wait = Steps(nothing, nothing, nothing)
    wait.loop = SchedulerLoop(scheduler.open, TICK_S, wait)
    wait.loop.wake()  # the first tick is all that this one needs
    wait.loop.run()
    assert [is_set for is_set, _ in wait.seen] == [False, True, False, False]


def test_a_wake_starts_a_tick_with_the_real_wait():
    ticked = threading.Semaphore(0)
    scheduler = RecordingScheduler(lambda n: ticked.release())
    loop = SchedulerLoop(scheduler.open, NEVER_S)
    with in_thread(loop):
        assert ticked.acquire(timeout=WAIT_S)
        for _ in range(3):
            loop.wake()
            assert ticked.acquire(timeout=WAIT_S)
    assert scheduler.ticks == 4


@pytest.mark.usefixtures("no_hang")
def test_no_tick_starts_after_a_stop():
    before = RecordingScheduler()
    loop = SchedulerLoop(before.open, TICK_S)
    loop.stop()
    loop.run()
    assert before.events == []

    # During a tick. The real wait returns at once then, although the time is far from over.
    during = RecordingScheduler(lambda n: loop.stop())
    loop = SchedulerLoop(during.open, NEVER_S)
    loop.run()
    assert during.events == ["open", "tick", "close"]


@pytest.mark.usefixtures("no_hang")
def test_it_is_stopping_from_the_stop_on_and_not_after_a_wake():
    seen = []

    def after_tick():
        seen.append(loop.stopping())
        loop.wake()
        seen.append(loop.stopping())
        loop.stop()
        seen.append(loop.stopping())

    loop = SchedulerLoop(RecordingScheduler().open, NEVER_S, after_tick=after_tick)
    assert not loop.stopping()
    loop.run()
    assert seen == [False, False, True]
    assert loop.stopping()


# What it survives


@pytest.mark.usefixtures("no_hang")
def test_a_failed_tick_is_logged_and_followed_by_one_of_a_new_scheduler(capfd):
    def fail_in_the_first(n):
        if n == 1:
            raise OSError(MARKER)

    scheduler = RecordingScheduler(fail_in_the_first)
    wait = run_steps(scheduler.open, nothing)
    assert scheduler.events == ["open", "tick", "close", "open", "tick", "close"]
    assert wait.seen == [(False, TICK_S)] * 2
    assert capfd.readouterr() == ("", "evalwright: scheduler failed: OSError\n")


@pytest.mark.usefixtures("no_hang")
def test_a_scheduler_that_cannot_be_opened_is_tried_again(capfd):
    scheduler = RecordingScheduler()
    failures = [OSError(MARKER), ValueError(MARKER)]

    def opener():
        if failures:
            raise failures.pop(0)
        return scheduler.open()

    run_steps(opener, nothing, nothing)
    assert scheduler.events == ["open", "tick", "close"]
    assert capfd.readouterr().err == (
        "evalwright: scheduler failed: OSError\nevalwright: scheduler failed: ValueError\n"
    )


@pytest.mark.usefixtures("no_hang")
def test_after_tick_follows_each_tick_and_may_fail(capfd):
    scheduler = RecordingScheduler()

    def after_tick():
        scheduler.events.append("after")
        if scheduler.ticks == 1:
            raise OSError(MARKER)

    run_steps(scheduler.open, nothing, nothing, after_tick=after_tick)
    again = ["tick", "after"]
    assert scheduler.events == ["open", *again, "close", "open", *again, *again, "close"]
    assert capfd.readouterr().err == "evalwright: scheduler failed: OSError\n"


# The lock


def test_no_tick_starts_while_another_process_holds_the_lock(short_tmp, monkeypatch):
    lock = short_tmp / "evalwright.db.lock"
    code = (
        "import fcntl, signal, sys; file = open(sys.argv[1], 'w'); "
        "fcntl.flock(file, fcntl.LOCK_EX); print('held', flush=True); signal.pause()"
    )
    asked, ticked = threading.Event(), threading.Event()
    real_flock = fcntl.flock

    def flock(fd, operation):
        asked.set()
        return real_flock(fd, operation)

    scheduler = RecordingScheduler(lambda n: ticked.set())
    with (
        serve(short_tmp) as daemon,
        subprocess.Popen([sys.executable, "-c", code, lock], stdout=subprocess.PIPE) as holder,
    ):
        try:
            assert holder.stdout.readline() == b"held\n"
            monkeypatch.setattr(fcntl, "flock", flock)
            loop = SchedulerLoop(scheduler.open, NEVER_S, db_path=daemon.config.db_path())
            with in_thread(loop):
                assert asked.wait(WAIT_S)
                assert daemon.call("daemon.ping")["result"]["ok"] is True
                assert scheduler.events == []
                holder.kill()
                assert ticked.wait(WAIT_S)
        finally:
            holder.kill()
    # Also after the loop has ended, because its process may still be in a check.
    with open(lock) as file, pytest.raises(BlockingIOError):
        real_flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.usefixtures("no_hang")
def test_the_lock_is_taken_once_and_a_failure_to_take_it_is_tried_again(tmp_path, capfd):
    lock = tmp_path / "example.db.lock"
    lock.symlink_to(tmp_path / "elsewhere")  # refused, as for the socket's lock

    def fail_in_the_first(n):
        if n == 1:
            raise OSError(MARKER)

    scheduler = RecordingScheduler(fail_in_the_first)
    # With a second lock of its own, the round after the failed tick would wait for ever.
    run_steps(scheduler.open, lock.unlink, nothing, db_path=tmp_path / "example.db")
    assert scheduler.events == ["open", "tick", "close", "open", "tick", "close"]
    assert capfd.readouterr().err == (
        "evalwright: scheduler failed: DaemonStartError\nevalwright: scheduler failed: OSError\n"
    )


# The scheduler it runs


class RecordingDriver(FixtureDriver):
    """The fixture driver. ``before_fetch`` is called first."""

    def __init__(self, before_fetch=nothing):
        super().__init__(fixture_driver()._root)
        self.fetched = []
        self._before_fetch = before_fetch

    def fetch(self, url, dest):
        self.fetched.append(url)
        self._before_fetch()
        return super().fetch(url, dest)


class Home:
    """An evalwright home, and the parts of its scheduler.

    With ``passed``, the first endpoint has a passing self-test.
    """

    def __init__(self, path, conn, passed):
        self.config = load(path)
        self.conn = conn
        self.clock = FakeClock(NOW)
        self.store = SqliteStore(conn, self.clock)
        self.spawner = FakeSpawner(self.clock)
        self.harness = ReviewHarness()
        self.driver = RecordingDriver()
        if passed:
            pass_self_test(self.store, self.config)

    def add_task(self, source=FIXTURE_URL, label=TaskLabel.PUBLIC, eval_run_id=None):
        task_id = self.store.insert_task(
            owner="user",
            class_="mr_review",
            template="mr",
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=label,
            source=source,
            source_key=source,
            eval_run_id=eval_run_id,
        )
        (self.config.home / "tasks" / str(task_id)).mkdir(parents=True)
        return task_id

    def add_eval_task(self, mode, endpoint="claude-max", **options):
        """A task of a new eval run, whose ID is 3, with this mode and endpoint."""
        self.write(
            "INSERT INTO eval_runs (id, mode, suite, k, endpoint, harness_version, started_at) "
            f"VALUES (3, '{mode}', 'mvp-v1', 1, '{endpoint}', '1', 0)"
        )
        return self.add_task(eval_run_id=3, **options)

    def run(self, *steps, replay_dir=REPLAY_DIR, lock=True, **options):
        """Run a loop. A test that runs more than one needs ``lock=False``.

        A loop keeps its lock until the process ends, so the next one would wait for ever.
        """
        parts = (self.config, self.clock, self.harness, self.spawner)
        opener = partial(open_scheduler, *parts, drivers=(self.driver,), replay_dir=replay_dir)
        db_path = self.config.db_path() if lock else None
        return run_steps(opener, *steps, db_path=db_path, **options)

    def write(self, sql):
        with transaction(self.conn):
            self.conn.execute(sql)

    def rows(self, sql):
        return self.conn.execute(sql).fetchall()


@pytest.fixture
def make_home(tmp_path, no_hang):
    with closing(db.connect(tmp_path / "evalwright.db")) as conn:
        db.migrate(conn)

        def make(config="", passed=True):
            (tmp_path / "config.yaml").write_text(config)
            return Home(tmp_path, conn, passed)

        yield make


def assert_refused(home, task_id, code):
    """The task failed for good with ``code``, and nothing was fetched or started for it."""
    task = home.store.get_task(task_id)
    assert (task.state, task.fail_code) == ("failed", code)
    assert home.driver.fetched == []
    for table in ("attempts", "identities", "leases"):
        assert home.rows(f"SELECT * FROM {table}") == []
    assert home.spawner.spawns == []


def test_a_task_is_dispatched_with_the_first_endpoint_and_the_harness(make_home):
    entry = "{ id: %s, harness: claude_code, auth: %s, labels: [public] }"
    cloud = "cloud_profile, env: { CLAUDE_CODE_USE_BEDROCK: '1' }"
    entries = (entry % ("one", cloud), entry % ("two", "subscription_login"))
    home = make_home(f"endpoints: [{', '.join(entries)}]")
    task_id = home.add_task()
    home.run()
    assert home.rows("SELECT task_id, endpoint, harness, harness_version FROM attempts") == [
        (task_id, "one", "fake", "1.2.3")
    ]
    assert home.driver.fetched == [FIXTURE_URL]
    assert (home.config.home / "tasks" / str(task_id) / "work/diff.patch").is_file()
    [spawned] = home.spawner.spawns
    assert spawned.runner_token != spawned.bridge_token


def test_each_task_runs_on_the_endpoint_for_its_label_with_its_env(make_home):
    home = make_home(ONE_EACH)
    pass_self_test(home.store, home.config, index=1)
    work = home.add_task(label=TaskLabel.WORK_CONFIDENTIAL)
    public = home.add_task()

    def free_the_slot():
        home.write("DELETE FROM leases")

    home.run(free_the_slot)
    attempts = home.rows("SELECT task_id, endpoint FROM attempts ORDER BY id")
    assert attempts == [(work, "work"), (public, "open")]
    contexts = [
        build_context(*spawned, config=home.config, harness=home.harness)
        for spawned in home.spawner.spawns
    ]
    assert [ctx.run_spec.endpoint_env for ctx in contexts] == [
        {"CLAUDE_CODE_USE_BEDROCK": "1", "EXAMPLE_REGION": "region-2"},
        {"CLAUDE_CODE_USE_BEDROCK": "1", "EXAMPLE_REGION": "region-1"},
    ]


@pytest.mark.parametrize("config", ["", ONE_EACH, BOTH_PUBLIC], ids=["default", "each", "both"])
def test_a_private_task_has_no_endpoint(make_home, config):
    home = make_home(config)
    for index in range(1, len(home.config.data["endpoints"])):
        pass_self_test(home.store, home.config, index=index)
    task_id = home.add_task(label=TaskLabel.PRIVATE)
    home.run()
    assert_refused(home, task_id, "LABEL_BLOCKED")
    assert home.harness.calls == []


def test_a_later_endpoint_is_used_if_only_that_one_has_passed(make_home):
    home = make_home(BOTH_PUBLIC, passed=False)
    pass_self_test(home.store, home.config, index=1)
    task_id = home.add_task()
    home.run()
    assert home.store.get_task(task_id).state == "running"
    assert home.rows("SELECT endpoint FROM attempts") == [("two",)]


def test_an_attempt_has_the_id_of_the_newest_self_test_of_its_endpoint(make_home):
    home = make_home(BOTH_PUBLIC, passed=False)
    pass_self_test(home.store, home.config, index=1)
    pass_self_test(home.store, home.config, index=1)
    pass_self_test(home.store, home.config, report=FAILING)  # another endpoint's is the newest
    home.add_task()
    home.run()
    assert home.rows("SELECT endpoint, selftest_id FROM attempts") == [("two", 2)]
    [spawned] = home.spawner.spawns
    assert spawned.attempt.selftest_id == 2


def test_an_endpoint_that_never_passed_runs_nothing(make_home):
    home = make_home(ONE_EACH)  # the endpoint that did pass doesn't allow the label
    task_id = home.add_task(label=TaskLabel.WORK_CONFIDENTIAL)
    home.run()
    assert_refused(home, task_id, "SELFTEST_REQUIRED")


def test_an_endpoint_whose_newest_self_test_failed_runs_nothing(make_home):
    home = make_home(ONE_EACH)
    pass_self_test(home.store, home.config, report=FAILING)
    task_id = home.add_task()
    home.run()
    assert_refused(home, task_id, "SELFTEST_REQUIRED")


def test_an_endpoint_whose_env_changed_since_its_pass_runs_nothing(make_home):
    make_home(endpoints_config(("open", ["public"], "region-1")))
    home = make_home(endpoints_config(("open", ["public"], "region-2")), passed=False)
    task_id = home.add_task()
    home.run()
    assert_refused(home, task_id, "SELFTEST_REQUIRED")


@pytest.mark.parametrize(
    ("config", "passed", "state", "code", "endpoints"),
    [
        (ONE_EACH, 0, "failed", "LABEL_BLOCKED", []),
        (BOTH_PUBLIC, 1, "running", None, [("two",)]),
    ],
    ids=["not-allowed", "allowed"],
)
def test_a_label_raised_during_the_fetch_is_checked_against_the_endpoint(
    make_home, config, passed, state, code, endpoints
):
    home = make_home(config, passed=False)
    pass_self_test(home.store, home.config, index=passed)
    home.driver = RecordingDriver(lambda: home.write("UPDATE tasks SET label='work_confidential'"))
    task_id = home.add_task()
    home.run()
    task = home.store.get_task(task_id)
    assert (task.state, task.fail_code) == (state, code)
    assert home.driver.fetched == [FIXTURE_URL]
    assert home.rows("SELECT endpoint FROM attempts") == endpoints
    assert len(home.spawner.spawns) == len(endpoints)


def test_the_endpoint_that_allows_a_task_is_the_named_one(make_home):
    home = make_home(ONE_EACH)
    chooser = EndpointChooser(home.config, home.store, home.harness)
    task = home.store.get_task(home.add_task())
    assert chooser.endpoint_allows("open", task) is True
    assert chooser.endpoint_allows("work", task) is False
    assert chooser.endpoint_allows("gone", task) is False
    assert home.harness.calls == []


def test_a_task_that_a_failed_tick_left_in_preflight_is_dispatched_later(make_home, capfd):
    home = make_home()
    task_id = home.add_task()
    home.write(
        f"CREATE TRIGGER broken BEFORE INSERT ON leases BEGIN SELECT RAISE(ABORT, '{MARKER}'); END"
    )
    states = []

    def repair():
        states.append(home.store.get_task(task_id).state)
        home.write("DROP TRIGGER broken")

    home.run(repair)
    assert states == ["preflight"]
    assert home.store.get_task(task_id).state == "running"
    actions = [action for (action,) in home.rows("SELECT action FROM audit ORDER BY seq")]
    assert actions[:2] == ["preflight_started", "preflight_reset"]
    assert capfd.readouterr() == ("", "evalwright: scheduler failed: IntegrityError\n")


def test_without_a_passing_self_test_nothing_is_fetched(make_home):
    home = make_home()
    home.harness.installed = "1.2.4"
    task_id = home.add_task()
    home.run()
    task = home.store.get_task(task_id)
    assert (task.state, task.fail_code) == ("failed", "SELFTEST_REQUIRED")
    assert home.driver.fetched == []
    assert home.spawner.spawns == []


def test_a_check_that_fails_as_the_daemon_stops_does_not_fail_its_task(make_home):
    home = make_home()
    task_id = home.add_task()

    def version():
        # A closed terminal or Ctrl-C ends `claude --version` just before the daemon stops the loop.
        timer = threading.Timer(0.1, loop.stop)
        timer.daemon = True
        timer.start()
        raise RuntimeError(MARKER)

    home.harness.version = version
    parts = (home.config, home.clock, home.harness, home.spawner)
    loop = SchedulerLoop(partial(open_scheduler, *parts, drivers=(home.driver,)), 100)
    loop.run()
    assert home.store.get_task(task_id).state == "preflight"


def test_a_source_with_a_git_folder_is_refused_after_the_fetch(make_home):
    home = make_home()
    source = FakeSource("t", "b", "main", "x", (), "", {".git/config": ""}, "public")
    home.driver = FakeDriver({URLS[0]: source})
    task_id = home.add_task(URLS[0])
    home.run()
    task = home.store.get_task(task_id)
    assert task.state == "failed"
    assert task.fail_reason == "no_git_in_work: the source holds a .git entry"
    assert not (home.config.home / f"tasks/{task_id}/work/earlier_review.json").exists()


def test_a_retry_looks_for_an_earlier_review_again(make_home, tmp_path):
    decided = DecidedHome(tmp_path, make_home().conn)
    home = make_home(json.dumps({"signing": {"public_key": decided.signer.public_key}}))
    first = decided.add(source=FIXTURE_URL, raw=review("x", source=FIXTURE_URL))
    task_id = home.add_task()
    path = home.config.home / f"tasks/{task_id}/work/earlier_review.json"
    found = []

    def purge_and_retry():
        found.append(json.loads(path.read_bytes())["task_id"])
        home.write(f"UPDATE tasks SET purged_at = 1 WHERE id = {first}")
        home.write("DELETE FROM leases")
        home.write("UPDATE attempts SET state = 'error'")
        home.write(f"UPDATE tasks SET state = 'queued' WHERE id = {task_id}")

    home.run(purge_and_retry)
    found.append(json.loads(path.read_bytes())["task_id"])
    assert found == [first, None]
    assert len(home.spawner.spawns) == 2


def test_an_earlier_review_that_cannot_be_checked_fails_the_task(make_home, tmp_path, monkeypatch):
    def fail(*args, **options):
        raise OSError(MARKER)

    monkeypatch.setattr(earlier, "decision_status", fail)
    home = make_home()
    DecidedHome(tmp_path, home.conn).add(source=FIXTURE_URL)
    task_id = home.add_task()
    home.run()
    task = home.store.get_task(task_id)
    assert (task.state, task.fail_code) == ("failed", "PREFLIGHT_FAILED")
    assert task.fail_reason == "earlier_review: the earlier reviews can't be checked"
    [(meta,)] = home.rows("SELECT meta FROM audit WHERE action = 'preflight_failed'")
    assert json.loads(meta)["check"] == "earlier_review"
    assert home.spawner.spawns == []


def test_a_harness_updated_during_the_fetch_is_refused(make_home):
    home = make_home()

    def update():
        home.harness.installed = "1.2.4"

    home.driver = RecordingDriver(update)
    task_id = home.add_task()
    home.run()
    task = home.store.get_task(task_id)
    assert (task.state, task.fail_code) == ("failed", "SELFTEST_REQUIRED")
    assert task.fail_reason == "selftest_present"
    assert home.driver.fetched == [FIXTURE_URL]
    assert home.rows("SELECT * FROM attempts") == home.rows("SELECT * FROM leases") == []
    assert home.spawner.spawns == []


def test_the_worker_is_never_told_a_policy_that_changed_during_the_fetch(
    make_home, tmp_path, monkeypatch
):
    installed = resources.files("evalwright.adapters").joinpath("claude_settings.json.tmpl")
    text = installed.read_text(encoding="utf-8")
    assert text.count('"Bash(wget:*)"') == 1
    template = tmp_path / "claude_settings.json.tmpl"
    template.write_text(text, encoding="utf-8")
    # An absolute path replaces the package folder it's joined to.
    monkeypatch.setattr(claude_settings, "_TEMPLATE", str(template))
    home = make_home()
    home.harness.policy_hash = policy_hash  # the real one
    tested = policy_hash(class_spec("mr_review").allowed_tools, False)
    [endpoint] = home.config.data["endpoints"]
    settings = selftests.endpoint_sha256(endpoint["harness"], endpoint.get("env", {}))
    key = (endpoint["id"], "1.2.3", tested, endpoint["auth"], settings)
    selftests.record(home.store, *key, PASSING, None, home=home.config.home)

    def update():
        template.write_text(text.replace('"Bash(wget:*)"', '"Bash(rsync:*)"'), encoding="utf-8")

    home.driver = RecordingDriver(update)
    told = []
    spawn = home.spawner.spawn

    def spawn_with_context(*args):
        ctx = build_context(*args, config=home.config, harness=home.harness)
        told.append(ctx.policy_hash)
        return spawn(*args)

    monkeypatch.setattr(home.spawner, "spawn", spawn_with_context)
    home.add_task()
    home.run()
    assert home.driver.fetched == [FIXTURE_URL]
    # Refused, or started with the tested hash, which the worker then finds isn't its own.
    assert told in ([], [tested])


def test_each_attempt_records_the_version_at_its_dispatch(make_home):
    home = make_home("scheduler: { workers: 2 }")
    source = FakeSource("t", "b", "main", "x", (), "", {}, "public")
    home.driver = FakeDriver(dict.fromkeys(URLS, source))
    pass_self_test(home.store, home.config, "1.3.0")
    home.add_task(URLS[0])

    def update():
        home.harness.installed = "1.3.0"
        home.add_task(URLS[1])

    home.run(update)
    versions = home.rows("SELECT harness_version FROM attempts ORDER BY id")
    assert versions == [("1.2.3",), ("1.3.0",)]


def test_the_slots_and_the_lease_time_are_those_of_the_config(make_home):
    home = make_home("scheduler: { workers: 2, lease_ttl_minutes: 30 }")
    source = FakeSource("t", "b", "main", "x", (), "", {}, "public")
    home.driver = FakeDriver(dict.fromkeys(URLS, source))
    tasks = [home.add_task(url) for url in URLS]
    home.run()  # one tick
    leases = home.rows("SELECT task_id, heartbeat_at, expires_at FROM leases ORDER BY task_id")
    assert leases == [(task_id, NOW, NOW + 1800) for task_id in tasks]


def test_a_replay_asks_the_harness_nothing_and_has_no_endpoint_or_self_test(make_home):
    home = make_home(passed=False)
    home.harness = NoHarness()
    # No endpoint in the config allows that label.
    task_id = home.add_eval_task("replay", label=TaskLabel.PRIVATE)
    home.run()
    columns = "task_id, endpoint, harness, harness_version, selftest_id"
    attempts = home.rows(f"SELECT {columns} FROM attempts")
    assert attempts == [(task_id, "replay", "replay", "2.1.358", None)]
    assert home.driver.fetched == [FIXTURE_URL]
    [spawned] = home.spawner.spawns
    ctx = build_context(*spawned, config=home.config, harness=home.harness)
    assert ctx.recording is not None


def test_a_replay_gets_the_empty_earlier_review_and_a_new_review_the_accepted_one(
    make_home, tmp_path
):
    decided = DecidedHome(tmp_path, make_home().conn)
    home = make_home(json.dumps({"signing": {"public_key": decided.signer.public_key}}))
    accepted = decided.add(source=FIXTURE_URL, raw=review("x", source=FIXTURE_URL))
    tasks = [home.add_eval_task("replay"), home.add_task()]
    home.run(lambda: home.write("DELETE FROM leases"))  # which lock the source
    assert len(home.spawner.spawns) == 2
    replayed, added = (
        json.loads((home.config.home / f"tasks/{id_}/work/earlier_review.json").read_bytes())
        for id_ in tasks
    )
    assert replayed == {"schema": "earlier_review.v1", "task_id": None, "comments": []}
    assert added["task_id"] == accepted


def test_a_replay_without_a_recording_fails_for_good(make_home, tmp_path):
    home = make_home()
    task_id = home.add_eval_task("replay")
    home.run(replay_dir=tmp_path / "missing")
    assert_refused(home, task_id, "PREFLIGHT_FAILED")
    assert home.store.get_task(task_id).fail_reason.startswith("recording: there is no usable")


@pytest.mark.parametrize("case", ["added", "text", "live"])
def test_no_other_task_replays(make_home, case):
    home = make_home(passed=False)
    if case == "live":
        task_id = home.add_eval_task("live")
    else:
        (home.config.home / "tasks").mkdir()
        params = {"class": "mr_review", "template": "mr", "source": FIXTURE_URL}
        params |= {"text": "replay"} if case == "text" else {}
        parts = (home.conn, home.clock, home.config.home, params)
        task_id = add_task(*parts, owner="user", rules=())["task_id"]
    home.run()
    assert_refused(home, task_id, "SELFTEST_REQUIRED")


def test_only_a_task_of_a_live_run_is_on_the_endpoint_of_the_run(make_home):
    home = make_home(BOTH_PUBLIC)  # both endpoints fit
    for report in (PASSING, PASSING, FAILING, PASSING):  # rows 2 to 5
        pass_self_test(home.store, home.config, index=1, report=report)
    pass_self_test(home.store, home.config)  # another endpoint's is the newest
    evaluated, own = home.add_eval_task("live", "two"), home.add_task()
    home.run(lambda: home.write("DELETE FROM leases"))
    attempts = home.rows("SELECT task_id, endpoint, selftest_id FROM attempts ORDER BY id")
    assert attempts == [(evaluated, "two", 5), (own, "one", 6)]


ONE = ("one", ["public"], "region-1")
TWO = ("two", ["public"], "region-2")


@pytest.mark.parametrize(
    ("config", "code", "reason"),
    [
        (
            endpoints_config(ONE),
            "LABEL_BLOCKED",
            "endpoint_label: the endpoint two isn't in the config",
        ),
        (
            endpoints_config(ONE, ("two", ["work_confidential"], "region-2")),
            "LABEL_BLOCKED",
            "endpoint_label: the endpoint two doesn't allow public for mr_review",
        ),
        (
            endpoints_config(ONE, ("two", ["public"], "region-3")),
            "SELFTEST_REQUIRED",
            "selftest_present: run: evalwright doctor --live --endpoint two",
        ),
        (
            None,
            "SELFTEST_REQUIRED",
            "selftest_present: run: evalwright doctor --live --endpoint two",
        ),
    ],
    ids=["removed", "label", "env", "newer-failure"],
)
def test_the_tasks_left_in_a_live_run_fail_if_its_endpoint_no_longer_fits(
    make_home, config, code, reason
):
    before = endpoints_config(ONE, TWO)
    home = make_home(before)
    pass_self_test(home.store, home.config, index=1)
    first = home.add_eval_task("live", "two")
    left = [home.add_task(eval_run_id=3) for _ in range(2)]
    home.run(lock=False)
    assert home.rows("SELECT task_id, endpoint FROM attempts") == [(first, "two")]
    home.write("DELETE FROM leases")

    if config is None:
        pass_self_test(home.store, home.config, index=1, report=FAILING)
    home = make_home(config or before)  # the daemon starts again, and ``one`` still fits
    home.run(nothing, nothing, lock=False)
    for task_id in left:
        task = home.store.get_task(task_id)
        assert (task.state, task.fail_code, task.fail_reason) == ("failed", code, reason)
    assert home.rows("SELECT task_id FROM attempts") == [(first,)]
    assert home.driver.fetched == home.spawner.spawns == []

    own = home.add_task()
    home.run(lock=False)
    assert home.rows("SELECT task_id, endpoint FROM attempts ORDER BY id")[1:] == [(own, "one")]


def test_a_live_run_stays_on_its_endpoint_if_the_config_puts_another_one_first(make_home):
    entries = json.loads(BOTH_PUBLIC)["endpoints"]
    home = make_home(BOTH_PUBLIC)
    pass_self_test(home.store, home.config, index=1)
    first = home.add_eval_task("live", "one")
    left, own = home.add_task(eval_run_id=3), home.add_task()

    def free_the_slot():
        home.write("DELETE FROM leases")

    home.run(lock=False)
    free_the_slot()
    home = make_home(json.dumps({"endpoints": entries[::-1]}), passed=False)
    home.run(free_the_slot, lock=False)
    attempts = home.rows("SELECT task_id, endpoint FROM attempts ORDER BY id")
    assert attempts == [(first, "one"), (left, "one"), (own, "two")]


def test_an_endpoint_with_the_id_replay_runs_the_real_harness(make_home):
    home = make_home(endpoints_config(("replay", ["public"], "region-1")))
    task_id = home.add_task()
    home.run()
    columns = "task_id, endpoint, harness, harness_version, selftest_id"
    assert home.rows(f"SELECT {columns} FROM attempts") == [(task_id, "replay", "fake", "1.2.3", 1)]
    [spawned] = home.spawner.spawns
    ctx = build_context(*spawned, config=home.config, harness=home.harness)
    assert (ctx.recording, ctx.auth_path) == (None, "cloud_profile")


def test_the_label_is_checked_again_on_an_endpoint_with_the_id_replay(make_home):
    home = make_home(endpoints_config(("replay", ["public"], "region-1")))
    home.driver = RecordingDriver(lambda: home.write("UPDATE tasks SET label = 'private'"))
    task_id = home.add_task()
    home.run()
    task = home.store.get_task(task_id)
    assert (task.state, task.fail_code) == ("failed", "LABEL_BLOCKED")
    assert home.spawner.spawns == []


def test_an_empty_queue_calls_no_method_of_the_harness(make_home):
    home = make_home()
    home.run(nothing)
    assert home.harness.calls == []


def test_the_status_of_an_attempt_whose_lease_expired_is_dropped(make_home):
    home = make_home()
    home.add_task()
    daemon = Daemon(home.config, home.store, home.clock)
    statuses = []

    def report():
        [(attempt_id,)] = home.rows("SELECT id FROM attempts")
        daemon.statuses[attempt_id] = "reading"

    def expire():
        statuses.append(dict(daemon.statuses))
        home.clock.advance(1500)

    home.run(report, expire, after_tick=daemon.drop_ended_statuses)
    assert home.rows("SELECT terminal_reason FROM attempts") == [("lease_lost",)]
    assert [len(seen) for seen in statuses] == [1]  # a tick before that has left it
    assert daemon.statuses == {}


# With the real daemon


def test_the_daemon_answers_while_a_fetch_blocks(short_tmp):
    blocked, released = threading.Event(), threading.Event()

    def block():
        blocked.set()
        released.wait(WAIT_S)

    driver = RecordingDriver(block)
    with serve(short_tmp, drivers=(driver,), after_call=lambda method: loop.wake()) as daemon:
        pass_self_test(daemon.store, daemon.config)
        spawner = FakeSpawner(daemon.clock)
        parts = (daemon.config, daemon.clock, ReviewHarness(), spawner)
        loop = SchedulerLoop(partial(open_scheduler, *parts, drivers=(driver,)), NEVER_S)
        with in_thread(loop):
            try:
                assert "result" in _add(daemon)
                assert blocked.wait(WAIT_S)
                assert daemon.call("daemon.ping")["result"]["ok"] is True
                assert spawner.spawns == []
            finally:
                loop.stop()
                released.set()


def _add(daemon, **changes):
    params = {"class": "mr_review", "template": "mr", "source": FIXTURE_URL} | changes
    return daemon.call("task.add", **params)


class WatchedDriver:
    """A driver that records the name of each method that is looked up on it."""

    def __init__(self, driver):
        self.calls = []
        self._driver = driver

    def __getattr__(self, name):
        self.calls.append(name)
        return getattr(self._driver, name)


@pytest.mark.usefixtures("no_hang")
def test_a_confidential_task_asks_nothing_of_its_host_without_an_endpoint_for_it(short_tmp):
    rule = {"id": "ours", "match": {"host": "example.com"}, "label": "work_confidential"}
    config = endpoints_config(("open", ["public"], "region-1"), labels={"rules": [rule]})
    (short_tmp / "config.yaml").write_text(config)
    source = FakeSource("t", "b", "main", "x", (), "", {}, "private")
    driver = WatchedDriver(FakeDriver({URLS[0]: source}))
    with serve(short_tmp, drivers=(driver,)) as daemon:
        pass_self_test(daemon.store, daemon.config)
        added = _add(daemon, source=URLS[0])["result"]
        assert added["label"] == "work_confidential"
        assert driver.calls != []
        driver.calls.clear()

        spawner = FakeSpawner(daemon.clock)
        parts = (daemon.config, daemon.clock, ReviewHarness(), spawner)
        run_steps(partial(open_scheduler, *parts, drivers=(driver,)), nothing)

        task = daemon.store.get_task(added["task_id"])
        assert (task.state, task.fail_code) == ("failed", "LABEL_BLOCKED")
        assert daemon.audit()[-1][2:] == (
            "core",
            "preflight_failed",
            {"check": "endpoint_label", "code": "LABEL_BLOCKED"},
        )
        assert driver.calls == []
        for table in ("attempts", "identities", "leases"):
            assert daemon.conn.execute(f"SELECT * FROM {table}").fetchall() == []
        assert spawner.spawns == []


def test_after_call_is_called_only_for_a_result(short_tmp, monkeypatch, capfd):
    calls = []
    with serve(short_tmp, after_call=calls.append) as daemon:
        assert "error" in _add(daemon, template="other")
        assert "error" in daemon.call("task.add", "ab" * 32)  # an unknown token
        assert "error" in daemon.call("worker.finish", attempt_id=1)
        assert "error" in daemon.call(MARKER)
        with monkeypatch.context() as patch:
            patch.setattr(server, "add_task", lambda *args, **options: 1 / 0)
            with pytest.raises(AssertionError, match="without an answer"):
                _add(daemon)
        assert calls == []
        assert "result" in _add(daemon)
        assert calls == ["task.add"]
        assert "result" in daemon.call("daemon.ping")
        assert calls == ["task.add", "daemon.ping"]
    assert capfd.readouterr().err.count("\n") == 1  # only the bug's line


def test_an_added_task_runs_to_its_gate(short_tmp):
    finished = threading.Event()
    runners = []

    def after_call(method):
        loop.wake()
        if method == "worker.finish":
            finished.set()

    def launch(argv, **options):
        assert argv[1:] == ["-m", "evalwright.worker"]
        runner = subprocess.Popen([argv[0], loop_processes.__file__, "worker"], **options)
        runners.append(runner)
        return runner

    with serve(short_tmp, after_call=after_call) as daemon:
        (short_tmp / "evidence").mkdir()  # as ``evalwright init`` does
        config, harness = daemon.config, ReviewHarness()
        pass_self_test(daemon.store, config)
        spawner = ProcessSpawner(
            partial(build_context, config=config, harness=harness),
            config.socket_path(),
            popen=launch,
        )
        parts = (config, daemon.clock, harness, spawner)
        loop = SchedulerLoop(
            partial(open_scheduler, *parts, drivers=(fixture_driver(),)),
            NEVER_S,
            db_path=config.db_path(),
            after_tick=daemon.daemon.drop_ended_statuses,
        )
        with in_thread(loop):
            try:
                task_id = _add(daemon)["result"]["task_id"]
                assert finished.wait(WAIT_S), "the worker did not finish"
                [runner] = runners
                assert runner.wait(WAIT_S) == 0
            finally:
                for runner in runners:
                    runner.kill()
        assert daemon.store.get_task(task_id).state == "waiting_gate"
        gates = daemon.conn.execute("SELECT task_id, status FROM gates").fetchall()
        assert gates == [(task_id, "open")]


def test_a_second_review_shows_the_comments_of_the_accepted_first(short_tmp):
    signer = Signer()
    (short_tmp / "config.yaml").write_text(
        json.dumps({"signing": {"public_key": signer.public_key}})
    )
    finished = threading.Semaphore(0)
    runners = []

    def after_call(method):
        loop.wake()
        if method == "worker.finish":
            finished.release()

    def launch(argv, **options):
        runner = subprocess.Popen([argv[0], loop_processes.__file__, "comment-worker"], **options)
        runners.append(runner)
        return runner

    def review_md():
        """The draft of a task that is added now, runs to its gate and is accepted."""
        task_id = _add(daemon)["result"]["task_id"]
        assert finished.acquire(timeout=WAIT_S), "the worker did not finish"
        assert runners[-1].wait(WAIT_S) == 0
        [gate] = daemon.call("gate.list")["result"]["gates"]
        assert (gate["task_id"], gate["status"]) == (task_id, "open")
        text = (daemon.task_dir(task_id) / "artifacts/review.md").read_text(encoding="utf-8")
        payload, signature = signer.sign(
            task_id, gate["gate_id"], gate["artifacts"], "accepted", NOW
        )
        sig = base64.b64encode(signature).decode("ascii")
        decided = daemon.call("gate.decide", payload=payload.decode(), sig=sig)["result"]
        assert (decided["task_id"], decided["state"]) == (task_id, "done")
        return text

    with serve(short_tmp, after_call=after_call) as daemon:
        (short_tmp / "evidence").mkdir()  # as ``evalwright init`` does
        config, harness = daemon.config, ReviewHarness()
        pass_self_test(daemon.store, config)
        spawner = ProcessSpawner(
            partial(build_context, config=config, harness=harness),
            config.socket_path(),
            popen=launch,
        )
        parts = (config, daemon.clock, harness, spawner)
        loop = SchedulerLoop(
            partial(open_scheduler, *parts, drivers=(fixture_driver(),)),
            NEVER_S,
            db_path=config.db_path(),
        )
        with in_thread(loop):
            try:
                first, second = review_md(), review_md()
            finally:
                for runner in runners:
                    runner.kill()

    heading, reply = "\n## Comments of the earlier review\n", "\n## Reply to copy\n"
    assert heading not in first
    before, rest = second.split(heading)
    section, after = rest.split(reply)
    assert "`review.json` of task 1," in section
    assert section.endswith(
        "### Earlier comment 1: major\n\nFile:\n\n    src/greet.py\n\nLine: 25\n\n"
        f"Comment:\n\n    {loop_processes.ON_THE_DIFF}\n"
    )
    assert before + reply + after == first


def test_the_next_task_starts_soon_after_a_worker_is_killed(short_tmp):
    (short_tmp / "config.yaml").write_text("scheduler: { lease_ttl_minutes: 25 }")
    launched = threading.Semaphore(0)
    runners = []

    def launch(argv, **options):
        # It never calls the daemon, and ends only when it is killed.
        runner = subprocess.Popen([argv[0], "-c", "import signal; signal.pause()"], **options)
        runners.append(runner)
        launched.release()
        return runner

    with serve(short_tmp) as daemon:  # its clock stands still, so no lease ever expires
        config, harness = daemon.config, ReviewHarness()
        pass_self_test(daemon.store, config)
        spawner = ProcessSpawner(
            partial(build_context, config=config, harness=harness),
            config.socket_path(),
            popen=launch,
        )
        parts = (config, daemon.clock, harness, spawner)
        loop = SchedulerLoop(
            partial(open_scheduler, *parts, drivers=(fixture_driver(),)),
            0.05,
            db_path=config.db_path(),
        )
        first, second = (_add(daemon)["result"]["task_id"] for _ in range(2))
        try:
            with in_thread(loop):
                assert launched.acquire(timeout=WAIT_S), "the first worker did not start"
                runners[0].kill()
                assert launched.acquire(timeout=WAIT_S), "the second worker did not start"
        finally:
            for runner in runners:
                runner.kill()
                runner.wait(WAIT_S)
        states = [daemon.store.get_task(task_id).state for task_id in (first, second)]
        assert states == ["queued", "running"]
        attempts = daemon.conn.execute(
            "SELECT task_id, terminal_reason FROM attempts ORDER BY id"
        ).fetchall()
        assert attempts == [(first, "worker_lost"), (second, None)]
        assert len(runners) == 2
