"""Dispatch needs a passing self-test, and a run without its sandbox takes that away again.

The scheduler, the daemon behind the socket and the runner are the real ones. Only the harness, the
clock and the start of the runner's process are fake.
"""

import hashlib
import json
from functools import partial
from pathlib import Path

import pytest
from task_daemon import NOW, serve

from evalwright.adapters.base import RunSpec, SelfTestReport, Trajectory, Usage
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.classes import loader
from evalwright.classes.loader import ClassSpec, class_spec
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel, TaskState
from evalwright.daemon import selftests
from evalwright.daemon.leases import FakeSpawner
from evalwright.daemon.preflight import Preflight, SelfTestCheck, selftest_present
from evalwright.daemon.scheduler import Scheduler
from evalwright.daemon.selftests import SelfTestKey, record_sandbox_off
from evalwright.worker.runner import AttemptContext, run_attempt

PARSED_ONLY = "research"
SANDBOXED = "builds"  # a class made up for these tests: no built-in one lists Bash
SANDBOXED_SPEC = ClassSpec(("Read", "Write", "Bash(python3 *)"), 5, 45, "Build it.", False)
VERSION = "1.2.3"
SANDBOX_IS_OFF = '{"type":"system","subtype":"init","sandbox_enabled":false}'
PASSING = SelfTestReport(True, '{"probes": []}', 0.5)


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
    """A daemon that is serving, and a scheduler on its database that checks for a self-test."""

    def __init__(self, daemon):
        self.daemon = daemon
        self.conn, self.clock, self.store = daemon.conn, daemon.clock, daemon.store
        self.home = daemon.config.home
        self.harness = Harness(self.clock)
        self.spawner = FakeSpawner(self.clock)
        [endpoint] = daemon.config.data["endpoints"]
        self.check = partial(
            selftest_present, store=self.store, endpoint=endpoint, harness=self.harness
        )
        calls = iter(range(1, 1000))
        self.scheduler = Scheduler(
            self.conn,
            self.clock,
            daemon.config,
            Preflight([self.check]),
            self.spawner,
            endpoint=endpoint["id"],
            harness=self.harness.name,
            harness_version=self.harness.version,
            rng=lambda size: hashlib.shake_256(str(next(calls)).encode()).digest(size),
        )

    def key(self, class_, *, sandbox):
        policy_hash = self.harness.policy_hash(class_spec(class_).allowed_tools, sandbox)
        return SelfTestKey("claude-max", VERSION, policy_hash, "subscription_login")

    def passes(self, key):
        """Record a passing self-test for ``key``, a minute after what came before."""
        self.clock.advance(60)
        selftests.record(self.store, *key, PASSING, PASSING.cost_usd, home=self.home)

    def dispatch(self, class_):
        """Add a task and tick. Returns the task as it is then."""
        task_id = self.store.insert_task(
            owner="user",
            class_=class_,
            template=class_,
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=TaskLabel.PUBLIC,
        )
        self.scheduler.tick()
        return self.store.get_task(task_id)

    def run(self):
        """Do what the last started runner does: run its attempt to the end."""
        task, attempt, runner_token, bridge_token = self.spawner.spawns[-1]
        spec = class_spec(task.class_)
        sandbox = task.class_ == SANDBOXED
        task_dir = self.home / "tasks" / str(task.id)
        for folder in ("artifacts", "work", "run"):
            (task_dir / folder).mkdir(parents=True)
        (self.home / "evidence").mkdir(exist_ok=True)
        ctx = AttemptContext(
            attempt_id=attempt.id,
            attempt_uid=attempt.uid,
            n=attempt.n,
            home=self.home,
            db_path=self.daemon.config.db_path(),
            run_spec=RunSpec(
                task_dir=task_dir,
                prompt=spec.prompt_template,
                turn_cap=spec.turn_cap,
                allowed_tools=spec.allowed_tools,
                endpoint_env={},
                mcp_config=task_dir / "run/mcp.json",
                sandbox=sandbox,
                evidence_dir=Path(attempt.evidence_dir),
            ),
            fixture=False,
            class_outputs=("review.md",),
            endpoint=attempt.endpoint,
            auth_path="subscription_login",
            policy_hash=self.harness.policy_hash(spec.allowed_tools, sandbox),
            harness_version=attempt.harness_version,
            runner_token=runner_token,
            bridge_token=bridge_token,
            wall_clock_s=900,
            lease_ttl_s=1500,
            heartbeat_s=60,
        )
        run_attempt(ctx, self.harness, self, self.clock, self.clock.advance)
        return attempt.id

    def call(self, method, params):
        """The runner's calls to the daemon."""
        return self.daemon.call(method, **params)["result"]

    def rows(self, sql, *values):
        return self.conn.execute(sql, values).fetchall()

    def outlast_the_backoff(self):
        """Tick after every wait that a retry could have."""
        for minutes in self.daemon.config.data["scheduler"]["backoff_minutes"]:
            self.clock.advance(60 * minutes + 1)
            self.scheduler.tick()


@pytest.fixture
def world(short_tmp, monkeypatch):
    monkeypatch.setitem(loader._BUILT_IN, SANDBOXED, SANDBOXED_SPEC)
    with serve(short_tmp) as daemon:
        yield World(daemon)


def assert_refused(world, class_=PARSED_ONLY):
    """A new task must fail for good with ``SELFTEST_REQUIRED``, and nothing may run for it."""
    runs, spawns = len(world.harness.runs), len(world.spawner.spawns)
    task = world.dispatch(class_)
    world.outlast_the_backoff()

    assert world.store.get_task(task.id) == task
    assert task.state is TaskState.FAILED
    assert (task.fail_code, task.fail_reason) == ("SELFTEST_REQUIRED", "selftest_present")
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


def test_the_error_says_what_to_do_and_a_pass_is_a_passed_check(world):
    task = world.dispatch(PARSED_ONLY)
    with pytest.raises(EvalwrightError) as caught:
        world.check(task, world.home)
    assert caught.value.code is ErrorCode.SELFTEST_REQUIRED
    hint = "run evalwright doctor --live"
    assert caught.value.data == {"check": "selftest_present", "hint": hint}

    world.passes(world.key(PARSED_ONLY, sandbox=False))
    passed = SelfTestCheck(True, "selftest_present", "", VERSION)
    assert world.check(task, world.home) == passed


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
    ):
        world.passes(key._replace(**other))
    assert_refused(world)


@pytest.mark.parametrize(
    ("installed", "configured", "needed"),
    [
        ("1.2.4", {}, {"harness_version": "1.2.4"}),
        (VERSION, {"id": "other"}, {"endpoint": "other"}),
        (VERSION, {"auth": "cloud_profile"}, {"auth_path": "cloud_profile"}),
    ],
    ids=["version", "endpoint", "auth"],
)
def test_the_key_is_that_of_the_harness_and_the_config(short_tmp, installed, configured, needed):
    endpoint = {
        "id": "claude-max",
        "harness": "claude_code",
        "auth": "subscription_login",
        "labels": ["public"],
    }
    config = {"endpoints": [endpoint | configured]}
    (short_tmp / "config.yaml").write_text(json.dumps(config))  # JSON is YAML too
    with serve(short_tmp) as daemon:
        world = World(daemon)
        world.harness.installed = installed
        key = world.key(PARSED_ONLY, sandbox=False)
        world.passes(key)
        assert_refused(world)
        world.passes(key._replace(**needed))
        assert world.dispatch(PARSED_ONLY).state is TaskState.RUNNING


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
        "SELECT endpoint, harness_version, policy_hash, auth_path, passed, cost_usd, "
        "report_sha256, at FROM selftests ORDER BY id"
    )
    assert added == (*key, 0, 0.0, hashlib.sha256(report.encode()).hexdigest(), NOW + 60)

    assert_refused(world, SANDBOXED)
    assert len(world.harness.runs) == 1
