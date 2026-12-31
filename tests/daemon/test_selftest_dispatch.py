"""Dispatch needs a passing self-test, and a run without its sandbox takes that away again.

The scheduler, the daemon behind the socket and the runner are the real ones. Only the harness, the
clock and the start of the runner's process are fake.
"""

import hashlib
import json
from contextlib import closing
from functools import partial

import pytest
from task_daemon import NOW, serve

from evalwright.adapters.base import SelfTestReport, Trajectory, Usage
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.classes import loader
from evalwright.classes.loader import ClassSpec, class_spec
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel, TaskState
from evalwright.daemon import context, selftests
from evalwright.daemon.leases import FakeSpawner
from evalwright.daemon.loop import EndpointChooser
from evalwright.daemon.preflight import Preflight, fetch_source
from evalwright.daemon.scheduler import Scheduler
from evalwright.daemon.selftests import SelfTestKey, latest_passed, record_sandbox_off
from evalwright.store import db
from evalwright.store.repo import transaction
from evalwright.worker.runner import run_attempt

PARSED_ONLY = "research"
SANDBOXED = "builds"  # a class made up for these tests: no built-in one lists Bash
SANDBOXED_SPEC = ClassSpec(("Read", "Write", "Bash(python3 *)"), 5, 45, "Build it.", False)
VERSION = "1.2.3"
SANDBOX_IS_OFF = '{"type":"system","subtype":"init","sandbox_enabled":false}'
PASSING = SelfTestReport(True, '{"probes": []}', 0.5)
MARKER = "marker-6d0f"
ENV = {"EXAMPLE_BASE_URL": "http://endpoint.invalid", "EXAMPLE_REGION": "fictitious-1"}
KEYS = (
    "SELECT endpoint, harness_version, policy_hash, auth_path, endpoint_sha256, passed "
    "FROM selftests ORDER BY id"
)


class Harness(FakeHarness):
    """Its runs have no sandbox. Its policy hash covers ``template``, as the real one does."""

    template = "settings-1"

    def __init__(self, clock):
        summary = {"schema": 1, "source": "claude_stream", "complete": 1}
        usage = Usage(None, None, None, None, None, None, harness_version=VERSION)
        trajectory = Trajectory((), summary=summary)
        super().__init__(
            FakeScript(clock, 60, 0, (SANDBOX_IS_OFF,), {}, usage, trajectory, PASSING)
        )
        self.hashed = []  # the arguments of each policy_hash call
        self.installed = VERSION

    def version(self):
        return self.installed

    def policy_hash(self, tools, sandbox):
        self.hashed.append((tools, sandbox))
        policy = json.dumps([self.template, tools, sandbox])
        return hashlib.sha256(policy.encode()).hexdigest()


class World:
    """A daemon that is serving, and a scheduler on its database that checks for a self-test.

    After that the scheduler runs ``checks``.
    """

    def __init__(self, daemon, checks=()):
        self.daemon = daemon
        self.conn, self.clock, self.store = daemon.conn, daemon.clock, daemon.store
        self.home = daemon.config.home
        self.harness = Harness(self.clock)
        self.spawner = FakeSpawner(self.clock)
        self.dies_at = None  # the method whose call the runner doesn't live to make
        [endpoint] = daemon.config.data["endpoints"]
        self.settings = selftests.endpoint_sha256(endpoint["harness"], endpoint.get("env", {}))
        self.chooser = EndpointChooser(daemon.config, self.store, self.harness)
        calls = iter(range(1, 1000))
        self.scheduler = Scheduler(
            self.conn,
            self.clock,
            daemon.config,
            Preflight(checks),
            self.spawner,
            choose_endpoint=self.chooser.choose_endpoint,
            endpoint_allows=self.chooser.endpoint_allows,
            harness=self.harness.name,
            harness_version=self.harness.version,
            tested_version=self.chooser.tested_version,
            selftest_id=self.chooser.selftest_id,
            rng=lambda size: hashlib.shake_256(str(next(calls)).encode()).digest(size),
        )

    def key(self, class_, *, sandbox):
        policy_hash = self.harness.policy_hash(class_spec(class_).allowed_tools, sandbox)
        auth = "subscription_login"
        return SelfTestKey("claude-max", VERSION, policy_hash, auth, self.settings)

    def passes(self, key):
        """Record a passing self-test for ``key``, a minute after what came before."""
        self.clock.advance(60)
        selftests.record(self.store, *key, PASSING, PASSING.cost_usd, home=self.home)

    def dispatch(self, class_, *, fixture=False):
        """Add a task and tick. Returns the task as it is then."""
        if fixture:
            with transaction(self.conn):
                self.conn.execute(
                    "INSERT INTO eval_runs (id, mode, suite, k, endpoint, harness_version, "
                    "started_at) VALUES (3, 'replay', 'mvp-v1', 1, 'claude-max', '1', 0)"
                )
        task_id = self.store.insert_task(
            owner="user",
            class_=class_,
            template=class_,
            source="fixture://mr-none-check" if fixture else None,
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=TaskLabel.PUBLIC,
            eval_run_id=3 if fixture else None,
        )
        self.scheduler.tick()
        return self.store.get_task(task_id)

    def context(self):
        """What the last started runner is told. Its task folder is ready."""
        task, attempt, runner_token, bridge_token = self.spawner.spawns[-1]
        task_dir = self.home / "tasks" / str(task.id)
        for folder in ("artifacts", "work", "run"):
            (task_dir / folder).mkdir(parents=True)
        (self.home / "evidence").mkdir(exist_ok=True)
        return context.build_context(
            task,
            attempt,
            runner_token,
            bridge_token,
            config=self.daemon.config,
            harness=self.harness,
        )

    def run(self, ctx=None, harness=None):
        """Do what a runner does, by default the last started one: run its attempt to the end."""
        ctx = ctx or self.context()
        run_attempt(ctx, harness or self.harness, self, self.clock, self.clock.advance)
        return ctx.attempt_id

    def call(self, method, params):
        """The runner's calls to the daemon."""
        if method == self.dies_at:
            raise SystemExit
        return self.daemon.call(method, **params)["result"]

    def rows(self, sql, *values):
        return self.conn.execute(sql, values).fetchall()

    def outlast_the_backoff(self):
        """Tick after every wait that a retry could have."""
        for minutes in self.daemon.config.data["scheduler"]["backoff_minutes"]:
            self.clock.advance(60 * minutes + 1)
            self.scheduler.tick()


@pytest.fixture(autouse=True)
def classes(monkeypatch):
    """The made-up class, and what a run of either class writes."""
    monkeypatch.setitem(loader._BUILT_IN, SANDBOXED, SANDBOXED_SPEC)
    for class_ in (PARSED_ONLY, SANDBOXED):
        monkeypatch.setitem(context._CLASS_OUTPUTS, class_, ("review.md",))


@pytest.fixture
def world(short_tmp):
    with serve(short_tmp) as daemon:
        yield World(daemon)


def configure(home, **changes):
    """Write a config with one endpoint: the default one, with ``changes``."""
    endpoint = {
        "id": "claude-max",
        "harness": "claude_code",
        "auth": "subscription_login",
        "labels": ["public"],
    }
    config = {"endpoints": [endpoint | changes]}
    (home / "config.yaml").write_text(json.dumps(config))  # JSON is YAML too


def assert_refused(world, class_=PARSED_ONLY, endpoint="claude-max"):
    """A new task must fail for good with ``SELFTEST_REQUIRED``, and nothing may run for it."""
    runs, spawns = len(world.harness.runs), len(world.spawner.spawns)
    task = world.dispatch(class_)
    world.outlast_the_backoff()

    assert world.store.get_task(task.id) == task
    assert task.state is TaskState.FAILED
    assert task.fail_code == "SELFTEST_REQUIRED"
    hint = f"run: evalwright doctor --live --endpoint {endpoint}"
    assert task.fail_reason == f"selftest_present: {hint}"
    events = [event[2:] for event in world.daemon.audit() if event[1] == task.id]
    assert events == [
        ("core", "preflight_started", {}),
        ("core", "preflight_failed", {"check": "selftest_present", "code": "SELFTEST_REQUIRED"}),
    ]
    for table in ("attempts", "leases", "identities"):
        assert world.rows(f"SELECT * FROM {table} WHERE task_id = ?", task.id) == []
    assert len(world.harness.runs) == runs
    assert len(world.spawner.spawns) == spawns


def test_a_task_without_a_self_test_fails_for_good(world):
    assert_refused(world)


def test_the_error_says_what_to_do_and_a_pass_gives_the_endpoint_and_the_version(world):
    task = world.dispatch(PARSED_ONLY)
    with pytest.raises(EvalwrightError) as caught:
        world.chooser.choose_endpoint(task)
    assert caught.value.code is ErrorCode.SELFTEST_REQUIRED
    hint = "run: evalwright doctor --live --endpoint claude-max"
    assert caught.value.data == {"check": "selftest_present", "hint": hint}

    world.passes(world.key(PARSED_ONLY, sandbox=False))
    assert world.chooser.choose_endpoint(task) == "claude-max"
    assert world.chooser.tested_version() == VERSION


def test_a_named_endpoint_is_chosen_by_its_own_self_test(world):
    parts = (TaskLabel.PUBLIC, PARSED_ONLY)
    with pytest.raises(EvalwrightError) as caught:
        world.chooser.choose_named("claude-max", *parts)
    assert caught.value.code is ErrorCode.SELFTEST_REQUIRED
    hint = "run: evalwright doctor --live --endpoint claude-max"
    assert caught.value.data == {"check": "selftest_present", "hint": hint}

    world.passes(world.key(PARSED_ONLY, sandbox=False))
    assert world.chooser.choose_named("claude-max", *parts) == "claude-max"
    assert (world.chooser.tested_version(), world.chooser.selftest_id()) == (VERSION, 1)


@pytest.mark.parametrize(
    ("endpoint", "label", "problem"),
    [
        ("other", TaskLabel.PUBLIC, "isn't in the config"),
        ("claude-max", TaskLabel.PRIVATE, "doesn't allow private for research"),
    ],
    ids=["gone", "label"],
)
def test_a_named_endpoint_that_may_not_run_the_task_is_blocked(world, endpoint, label, problem):
    world.passes(world.key(PARSED_ONLY, sandbox=False))
    world.harness.hashed.clear()
    with pytest.raises(EvalwrightError) as caught:
        world.chooser.choose_named(endpoint, label, PARSED_ONLY)
    assert caught.value.code is ErrorCode.LABEL_BLOCKED
    hint = f"the endpoint {endpoint} {problem}"
    assert caught.value.data == {"check": "endpoint_label", "hint": hint}
    assert world.harness.hashed == []  # no self-test is looked up


class AskedDriver:
    """Handles every URL. ``asked`` is each URL it was asked about."""

    def __init__(self):
        self.asked = []

    def handles(self, url):
        self.asked.append(url)
        return True


@pytest.mark.parametrize(
    ("method", "error", "check", "reason"),
    [
        (
            "version",
            RuntimeError(MARKER),
            "harness_installed",
            "harness_installed: the daemon can't start claude: install it, or put it on the PATH "
            "that the daemon is started with",
        ),
        ("version", KeyError(MARKER), "KeyError", "KeyError"),
        ("policy_hash", RuntimeError(MARKER), "RuntimeError", "RuntimeError"),
    ],
    ids=["not-started", "bug-in-version", "bug-in-policy-hash"],
)
def test_a_harness_that_cannot_be_asked_fails_the_task_for_good(
    short_tmp, monkeypatch, capfd, caplog, method, error, check, reason
):
    def fail(*args):
        raise error

    driver = AskedDriver()
    with serve(short_tmp) as daemon:
        world = World(daemon, [partial(fetch_source, drivers=[driver])])
        monkeypatch.setattr(world.harness, method, fail)
        task = world.dispatch(PARSED_ONLY, fixture=True)
        world.outlast_the_backoff()

        assert world.store.get_task(task.id) == task  # it isn't retried
        assert task.state is TaskState.FAILED
        assert (task.fail_code, task.fail_reason) == ("PREFLIGHT_FAILED", reason)
        events = [event[2:] for event in daemon.audit() if event[1] == task.id]
        assert events == [
            ("core", "preflight_started", {}),
            ("core", "preflight_failed", {"check": check, "code": "PREFLIGHT_FAILED"}),
        ]
        assert driver.asked == []
        for table in ("attempts", "leases", "identities"):
            assert world.rows(f"SELECT * FROM {table} WHERE task_id = ?", task.id) == []
        assert world.spawner.spawns == []
        assert MARKER not in "\n".join(world.conn.iterdump())
    assert MARKER not in "".join(capfd.readouterr()) + caplog.text


def test_a_newer_sandbox_off_takes_a_pass_away(world):
    key = world.key(PARSED_ONLY, sandbox=False)
    world.passes(key)
    world.clock.advance(60)
    record_sandbox_off(world.store, key, 7)
    assert_refused(world)


def test_a_newer_pass_replaces_a_failure(world):
    key = world.key(PARSED_ONLY, sandbox=False)
    record_sandbox_off(world.store, key, 7)
    world.passes(key)
    assert world.dispatch(PARSED_ONLY).state is TaskState.RUNNING


def test_changed_settings_need_a_new_self_test(world):
    world.passes(world.key(PARSED_ONLY, sandbox=False))
    world.harness.template = "settings-2"
    assert_refused(world)


def test_a_pass_for_another_key_does_not_count(world):
    key = world.key(PARSED_ONLY, sandbox=False)
    for other in (
        {"endpoint": "other"},
        {"harness_version": "1.2.4"},
        {"policy_hash": "cd" * 32},
        {"auth_path": "cloud_profile"},
        {"endpoint_sha256": "cd" * 32},
    ):
        world.passes(key._replace(**other))
    assert_refused(world)


@pytest.mark.parametrize(
    ("installed", "configured", "needed"),
    [
        ("1.2.4", {}, {"harness_version": "1.2.4"}),
        (VERSION, {"id": "other"}, {"endpoint": "other"}),
        (
            VERSION,
            {"auth": "cloud_profile", "env": {"CLAUDE_CODE_USE_BEDROCK": "1"}},
            {"auth_path": "cloud_profile"},
        ),
    ],
    ids=["version", "endpoint", "auth"],
)
def test_the_key_is_that_of_the_harness_and_the_config(short_tmp, installed, configured, needed):
    configure(short_tmp, **configured)
    with serve(short_tmp) as daemon:
        world = World(daemon)
        world.harness.installed = installed
        key = world.key(PARSED_ONLY, sandbox=False)
        world.passes(key)
        assert_refused(world, endpoint=configured.get("id", "claude-max"))
        world.passes(key._replace(**needed))
        assert world.dispatch(PARSED_ONLY).state is TaskState.RUNNING


@pytest.mark.parametrize(
    "changed",
    [
        {"env": ENV | {"EXAMPLE_REGION": "fictitious-2"}},
        {"env": {"EXAMPLE_BASE_URL": "http://endpoint.invalid", "EXAMPLE_ZONE": "fictitious-1"}},
        {"env": ENV | {"EXAMPLE_ADDED": ""}},
        {"env": {"EXAMPLE_BASE_URL": "http://endpoint.invalid"}},
        {"harness": "other"},
    ],
    ids=["value", "name", "one-more", "one-less", "harness"],
)
def test_changed_settings_of_the_endpoint_need_a_new_self_test(short_tmp, changed):
    before = {"env": ENV}
    configure(short_tmp, **before)
    with serve(short_tmp) as daemon:
        world = World(daemon)
        world.passes(world.key(PARSED_ONLY, sandbox=False))
    configure(short_tmp, **(before | changed))
    with serve(short_tmp) as daemon:
        assert_refused(World(daemon))
    configure(short_tmp, **before)  # the pass is still that of the old settings
    with serve(short_tmp) as daemon:
        assert World(daemon).dispatch(PARSED_ONLY).state is TaskState.RUNNING


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"env": ENV}, {"env": dict(reversed(ENV.items()))}),
        ({"env": ENV}, {"env": ENV, "labels": ["private", "public"]}),
        ({"env": ENV}, {"env": ENV, "classes": [PARSED_ONLY]}),
        ({}, {"env": {}}),
        ({"env": {}}, {}),
    ],
    ids=["order", "labels", "classes", "none-to-empty", "empty-to-none"],
)
def test_a_pass_still_counts_after_a_change_of_anything_else(short_tmp, before, after):
    configure(short_tmp, **before)
    with serve(short_tmp) as daemon:
        world = World(daemon)
        world.passes(world.key(PARSED_ONLY, sandbox=False))
    configure(short_tmp, **after)
    with serve(short_tmp) as daemon:
        assert World(daemon).dispatch(PARSED_ONLY).state is TaskState.RUNNING


def test_a_pass_from_before_the_settings_were_stored_does_not_count(short_tmp, monkeypatch):
    tools = class_spec(PARSED_ONLY).allowed_tools
    policy_hash = Harness(FakeClock(NOW)).policy_hash(tools, False)
    old = ("claude-max", VERSION, policy_hash, "subscription_login")
    with (
        monkeypatch.context() as patch,
        closing(db.connect(short_tmp / "evalwright.db")) as conn,
    ):
        patch.setattr(db, "SCHEMA_VERSION", 1)
        assert db.migrate(conn) == 1
        conn.execute(
            "INSERT INTO selftests (endpoint, harness_version, policy_hash, auth_path, passed, "
            "report_sha256, at) VALUES (?, ?, ?, ?, 1, ?, ?)",
            (*old, "ab" * 32, NOW),
        )
        conn.commit()
    with serve(short_tmp) as daemon:  # it migrates the database
        world = World(daemon)
        key = world.key(PARSED_ONLY, sandbox=False)
        assert key[:4] == old
        assert world.rows(KEYS) == [(*old, None, 1)]
        assert_refused(world)
        world.passes(key)
        assert world.dispatch(PARSED_ONLY).state is TaskState.RUNNING


def test_no_value_of_the_env_is_stored_or_logged(short_tmp, capsys):
    configure(short_tmp, env={"EXAMPLE_KEY": MARKER})
    with serve(short_tmp) as daemon:
        world = World(daemon)
        assert_refused(world, SANDBOXED)
        key = world.key(SANDBOXED, sandbox=True)
        world.passes(key)
        assert world.dispatch(SANDBOXED).state is TaskState.RUNNING
        world.run()
        [run] = world.harness.runs
        assert run.endpoint_env == {"EXAMPLE_KEY": MARKER}  # so it could have been stored
        assert world.rows(KEYS) == [(*key, 1), (*key, 0)]
        assert_refused(world, SANDBOXED)
        stored = "\n".join(world.conn.iterdump())
        assert key.endpoint_sha256 in stored
        assert MARKER not in stored
    files = [path for path in short_tmp.rglob("*") if path.is_file()]
    assert [path.name for path in files if MARKER.encode() in path.read_bytes()] == ["config.yaml"]
    assert MARKER not in "".join(capsys.readouterr())


def test_a_harness_updated_after_the_dispatch_is_not_started(world):
    world.passes(world.key(PARSED_ONLY, sandbox=False))
    task = world.dispatch(PARSED_ONLY)
    assert task.state is TaskState.RUNNING
    world.harness.installed = "1.2.4"
    attempt_id = world.run()

    world.outlast_the_backoff()  # it isn't retried
    assert world.harness.runs == []
    assert len(world.spawner.spawns) == 1
    attempts = world.rows("SELECT id, state, terminal_reason, error_code FROM attempts")
    assert attempts == [(attempt_id, "error", "error", "SELFTEST_REQUIRED")]
    task = world.store.get_task(task.id)
    assert task.state is TaskState.FAILED
    assert (task.fail_code, task.fail_reason) == ("SELFTEST_REQUIRED", "preflight_failed")
    assert world.rows("SELECT * FROM gates") == []


def test_a_parsed_only_class_is_looked_up_without_the_sandbox(world):
    config = world.daemon.config.data["harness"]["claude_code"]
    assert config["sandbox"] == "auto"  # the config asks for it, and allows nothing else
    world.passes(world.key(PARSED_ONLY, sandbox=False))
    record_sandbox_off(world.store, world.key(PARSED_ONLY, sandbox=True), 7)
    world.harness.hashed.clear()
    assert world.dispatch(PARSED_ONLY).state is TaskState.RUNNING
    assert world.harness.hashed == [(class_spec(PARSED_ONLY).allowed_tools, False)]


def test_a_class_with_bash_is_looked_up_with_the_sandbox(world):
    world.passes(world.key(SANDBOXED, sandbox=False))
    assert_refused(world, SANDBOXED)
    world.passes(world.key(SANDBOXED, sandbox=True))
    assert world.dispatch(SANDBOXED).state is TaskState.RUNNING


def test_a_run_without_its_sandbox_blocks_the_next_dispatch(world):
    key = world.key(SANDBOXED, sandbox=True)
    world.passes(key)
    task = world.dispatch(SANDBOXED)
    assert task.state is TaskState.RUNNING
    attempt_id = world.run()

    assert len(world.harness.cancels) == 1
    world.outlast_the_backoff()  # it isn't retried
    attempts = world.rows("SELECT id, state, terminal_reason, error_code FROM attempts")
    assert attempts == [(attempt_id, "error", "error", "SANDBOX_OFF")]
    assert world.store.get_task(task.id).state is TaskState.FAILED

    report = json.dumps({"attempt": attempt_id, "reason": "SANDBOX_OFF"}, separators=(",", ":"))
    [_, added] = world.rows(
        "SELECT endpoint, harness_version, policy_hash, auth_path, endpoint_sha256, passed, "
        "cost_usd, report_sha256, at FROM selftests ORDER BY id"
    )
    assert added == (*key, 0, 0.0, hashlib.sha256(report.encode()).hexdigest(), NOW + 60)

    assert_refused(world, SANDBOXED)
    assert len(world.harness.runs) == 1


def test_an_attempt_has_the_id_of_the_newest_row_of_its_key(world):
    key = world.key(PARSED_ONLY, sandbox=False)
    world.passes(key)
    world.passes(key)
    world.passes(world.key(SANDBOXED, sandbox=True))
    world.dispatch(PARSED_ONLY)
    assert world.rows("SELECT selftest_id FROM attempts") == [(2,)]


@pytest.mark.parametrize(
    ("changed", "template"),
    [({"env": ENV}, "settings-1"), ({"id": "other"}, "settings-1"), ({}, "settings-2")],
    ids=["env", "endpoint-gone", "policy"],
)
def test_the_failing_row_has_the_key_of_the_dispatch_whatever_has_changed(
    short_tmp, changed, template
):
    configure(short_tmp)
    with serve(short_tmp) as daemon:
        world = World(daemon)
        key = world.key(SANDBOXED, sandbox=True)
        world.passes(key)
        world.dispatch(SANDBOXED)
        ctx = world.context()
    configure(short_tmp, **changed)
    with serve(short_tmp) as daemon:
        world = World(daemon)
        world.harness.template = template
        world.run(ctx, Harness(world.clock))  # the runner still has the old settings
        assert world.rows(KEYS) == [(*key, 1), (*key, 0)]
        assert latest_passed(world.store, key) is False


@pytest.mark.parametrize("fixture", [False, True], ids=["real", "fixture"])
@pytest.mark.parametrize("restart", [False, True], ids=["same-daemon", "restarted"])
def test_a_worker_that_dies_after_its_report_does_not_run_again(short_tmp, restart, fixture):
    def assert_over(world):
        """The dead worker's lease expires, and nothing runs with its key again."""
        world.spawner.processes.clear()
        world.clock.advance(3000)
        world.outlast_the_backoff()
        attempts = world.rows("SELECT terminal_reason, error_code FROM attempts")
        assert attempts == [("error", "SANDBOX_OFF")]
        assert world.rows(KEYS) == [(*key, 1), (*key, 0)]
        task = world.store.get_task(task_id)
        assert task.state is TaskState.FAILED
        assert (task.fail_code, task.fail_reason) == ("SANDBOX_OFF", "sandbox_off")
        assert_refused(world, SANDBOXED)

    with serve(short_tmp) as daemon:
        world = World(daemon)
        key = world.key(SANDBOXED, sandbox=True)
        world.passes(key)
        task_id = world.dispatch(SANDBOXED, fixture=fixture).id
        world.dies_at = "worker.finish"
        with pytest.raises(SystemExit):
            world.run()
        assert world.rows(KEYS) == [(*key, 1)]  # so far only the attempt knows
        if not restart:
            assert_over(world)
    if restart:
        with serve(short_tmp) as daemon:
            assert_over(World(daemon))
