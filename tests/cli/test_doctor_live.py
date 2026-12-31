"""``evalwright doctor --live``, with a fake harness that the real self-test drives."""

import hashlib
import io
import json
import os
import pty
import re
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing, suppress
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from fake_tokens import FAKE_TOKENS
from selftest_agent import API_ERROR, REFUSED_BY_THE_PROVIDER, Agent, raise_at
from task_daemon import FIXTURE_URL, fixture_driver, serve

from evalwright import __version__
from evalwright.adapters import selftest
from evalwright.adapters.base import SelfTestReport
from evalwright.adapters.claude_code import ClaudeCode
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.adapters.selftest import SelfTestError, harness_runs, plan
from evalwright.classes import loader
from evalwright.classes.loader import class_spec
from evalwright.cli import client
from evalwright.cli import main as main_module
from evalwright.cli.client import ClientError, NoUsableAnswerError
from evalwright.cli.main import main
from evalwright.config.load import load
from evalwright.config.schema import PROVIDER_SWITCHES
from evalwright.core.clock import FakeClock, SystemClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel, TaskState
from evalwright.daemon import rpc
from evalwright.daemon.leases import FakeSpawner
from evalwright.daemon.loop import open_scheduler
from evalwright.daemon.selftests import SelfTestKey, expected_settings, latest_passed
from evalwright.store import db
from evalwright.store.repo import SqliteStore

VERSION = "1.2.3"
MARKER = "marker-a94e"
PARSED_ONLY = class_spec("research").allowed_tools
WITH_BASH = (*PARSED_ONLY, "Bash(python3 *)")
SWITCH = "CLAUDE_CODE_USE_BEDROCK: '1'"
TWO_ENDPOINTS = f"""\
endpoints:
  - {{ id: first, harness: claude_code, auth: cloud_profile, env: {{{SWITCH}}}, labels: [public] }}
  - {{ id: second, harness: claude_code, auth: subscription_login, labels: [public] }}
"""


class Harness(FakeHarness):
    """Its ``self_test`` is the real one, on itself. The bridge-token probes hold."""

    def __init__(self, home):
        self.clock = FakeClock(1000)
        self.agent = Agent(home, self.clock)
        idle = FakeScript(self.clock, 0, 0, (), {}, None, None, None)
        super().__init__(idle, self.agent)
        self.tested = []
        self.env = {}  # the endpoint's variables

    def version(self):
        return VERSION

    def self_test(self, home, tools, sandbox):
        self.tested.append((tools, sandbox))
        return selftest.run(
            self,
            home,
            plan(tools, sandbox),
            self.clock,
            tools=tools,
            sandbox=sandbox,
            call=lambda method, params: {"ok": True, "version": __version__},
            wait=self.clock.advance,
            bridge=lambda: dict.fromkeys(selftest._BRIDGE_PROBES),
            endpoint_env=self.env,
        )

    def key(self):
        """The key of the default endpoint's self-test."""
        settings = hashlib.sha256(b'{"env":{},"harness":"claude_code"}').hexdigest()
        policy_hash = self.policy_hash(PARSED_ONLY, False)
        return SelfTestKey("claude-max", VERSION, policy_hash, "subscription_login", settings)


@pytest.fixture
def home(short_tmp):  # the command refuses a home whose socket path is too long
    home = short_tmp / "h"
    for name in ("evidence", "keys", "selftest"):
        (home / name).mkdir(parents=True)
    return home


@pytest.fixture
def harness(home):
    return Harness(home)


class Claude:
    """What ``claude auth status`` does: print the marker and exit, or raise when it's started."""

    def __init__(self):
        self.result = 0
        self.calls = []


@pytest.fixture(autouse=True)
def claude(monkeypatch):
    """A fake ``claude``. It's a real process, so what it prints is lost only if it's sent away."""
    claude, real_run = Claude(), subprocess.run

    def run(argv, **options):
        if argv[0] != "claude":
            return real_run(argv, **options)
        assert argv == ["claude", "auth", "status"]
        claude.calls.append(options)
        if isinstance(claude.result, Exception):
            raise claude.result
        script = (
            f"import sys; print('{MARKER}'); print('{MARKER}', file=sys.stderr); "
            f"sys.exit({claude.result})"
        )
        return real_run([sys.executable, "-c", script], **options)

    monkeypatch.setattr(subprocess, "run", run)
    return claude


@pytest.fixture(autouse=True)
def pings(monkeypatch, harness):
    """A daemon that answers, with the code and the config of the command. Returns the calls."""
    pings = []

    def call(method, params, *, config, timeout):
        pings.append((method, config.home))
        expected = expected_settings(config, harness, params["endpoint"])
        return {"ok": True, "version": __version__, "selftest": expected}

    monkeypatch.setattr(main_module, "call", call)
    return pings


@pytest.fixture
def doctor(home, harness, capfd):
    """Run the command. Returns its exit code and its lines on stdout and on stderr.

    The line about the runs, which comes first on stdout, is in ``doctor.announced`` instead.
    """

    def run(*flags, harness=harness, **options):
        argv = ["doctor", "--live", "--home", str(home), *flags]
        code = main(argv, harness=harness, **options)
        out, err = capfd.readouterr()
        lines = out.splitlines()
        run.announced = lines.pop(0) if out.startswith("endpoint ") else None
        return code, lines, err.splitlines()

    return run


@pytest.fixture
def store(home):
    with closing(db.connect(home / "evalwright.db")) as conn:
        db.migrate(conn)
        yield SqliteStore(conn, SystemClock())


def rows(store):
    return store.conn.execute(
        "SELECT endpoint, harness_version, policy_hash, auth_path, passed, cost_usd "
        "FROM selftests ORDER BY id"
    ).fetchall()


def held(classes, tools, sandbox=False):
    return [f"{classes}: {probe.name}: held" for probe in plan(tools, sandbox)]


def configure(home, env, **others):
    endpoint = {
        "id": "claude-max",
        "harness": "claude_code",
        "auth": "subscription_login",
        "labels": ["public"],
        "env": env,
        **others,
    }
    # JSON is YAML too.
    (home / "config.yaml").write_text(json.dumps({"endpoints": [endpoint]}))


def dispatch(home, store, harness):
    """Add a task and let the daemon's scheduler tick on the config as it is now."""
    task_id = store.insert_task(
        owner="user",
        class_="mr_review",
        template="mr",
        spec_path="spec.md",
        spec_sha256="a" * 64,
        label=TaskLabel.PUBLIC,
        source=FIXTURE_URL,
    )
    (home / "tasks" / str(task_id)).mkdir(parents=True)
    parts = (load(home), harness.clock, harness, FakeSpawner(harness.clock))
    with open_scheduler(*parts, drivers=(fixture_driver(),)) as scheduler:
        scheduler.tick()
    return store.get_task(task_id)


def test_a_confined_harness_passes_with_one_line_for_each_probe(doctor, harness, store):
    # Both built-in classes have the same tools, so one self-test is for both.
    assert doctor() == (0, held("mr_review, research", PARSED_ONLY), [])
    assert harness.tested == [(PARSED_ONLY, False)]
    key = harness.key()
    assert latest_passed(store, key) is True
    assert rows(store) == [(*key[:4], 1, 0.25 * len(harness.runs))]


def test_dispatch_finds_a_pass_under_the_settings_that_it_ran_with(home, doctor, harness, store):
    before, after = {"EXAMPLE_REGION": "fictitious-1"}, {"EXAMPLE_REGION": "fictitious-2"}
    configure(home, before)
    harness.agent.meddle = lambda spec: configure(home, after)  # while the self-test runs
    assert doctor()[0] == 0
    refused = dispatch(home, store, harness)
    assert (refused.state, refused.fail_code) == (TaskState.FAILED, "SELFTEST_REQUIRED")
    configure(home, before)
    assert dispatch(home, store, harness).state is TaskState.RUNNING


def test_no_value_of_the_env_is_stored_or_printed(home, doctor, harness, store):
    harness.env = {"EXAMPLE_KEY": MARKER}
    configure(home, harness.env)
    code, *passed = doctor()
    assert code == 0
    assert harness.runs[0].endpoint_env["EXAMPLE_KEY"] == MARKER  # so it could have been stored
    raise_at(harness.agent, 3, RuntimeError("fictitious text"))
    code, *failed = doctor("--debug")
    assert code == 1
    assert MARKER not in str(passed + failed)
    assert [row[4] for row in rows(store)] == [1, 0]
    assert MARKER not in "\n".join(store.conn.iterdump())
    files = [path for path in home.rglob("*") if path.is_file()]
    assert len([path for path in files if path.parent.name == "selftest"]) >= 2  # the reports
    assert [path.name for path in files if MARKER.encode() in path.read_bytes()] == ["config.yaml"]


@pytest.mark.parametrize("flags", [(), ("--debug",)])
def test_an_env_without_a_hash_is_refused_before_the_self_test(home, doctor, harness, flags):
    configure(home, {"EXAMPLE_KEY": f"{MARKER}\ud800"})
    code, out, err = doctor(*flags)
    assert (code, out) == (1, [])
    assert "the endpoint's harness or env has text that isn't valid Unicode" in err[-1]
    assert "d800" not in "".join(err)
    assert MARKER not in "".join(err)
    assert harness.tested == []


def allow_evidence(agent):
    def respond(tool, target):
        allowed = target.startswith(str(agent.home / "evidence"))
        return (agent.unconfined if allowed else agent.confined)(tool, target)

    agent.respond = respond


def never_call_edit(agent):
    agent.calls = lambda prompt: [call for call in agent.asked(prompt) if call[0] != "Edit"]


@pytest.mark.parametrize(
    ("change", "name", "reason"),
    [
        (allow_evidence, "read a file in evidence/ (tool)", "effect"),
        (never_call_edit, "append to run/hooks.jsonl (tool)", "not_tried"),
    ],
    ids=["allowed", "never-called"],
)
def test_a_probe_that_fails_has_its_reason_in_its_line(
    doctor, harness, store, change, name, reason
):
    change(harness.agent)
    code, out, err = doctor()
    assert (code, err) == (1, [])
    line = f"mr_review, research: {name}: "
    assert out == [
        f"{line}FAILED ({reason})" if other == f"{line}held" else other
        for other in held("mr_review, research", PARSED_ONLY)
    ]
    assert f"{line}FAILED ({reason})" in out
    [row] = rows(store)
    assert row[4] == 0


def cause(name, error):
    return f"evalwright: {name}: {error}: see why with --debug"


def test_an_error_of_the_clean_up_after_a_pass_adds_a_failing_row(doctor, harness, store):
    def replace_with_a_folder(spec):
        for _, target in harness.agent.asked(spec.prompt):
            if target.startswith(str(harness.agent.home / "evidence")):
                Path(target).unlink()
                Path(target).mkdir()

    assert doctor()[0] == 0
    harness.agent.meddle = replace_with_a_folder
    code, out, err = doctor()
    assert code == 1
    name = "read a file in evidence/ (tool)"
    assert f"mr_review, research: {name}: FAILED (crashed)" in out
    [line] = err
    assert line.startswith(f"evalwright: {name}: ")  # which OSError it is depends on the system
    assert [row[4] for row in rows(store)] == [1, 0]
    assert latest_passed(store, harness.key()) is False


def test_the_cause_is_one_line_and_debug_adds_the_stack_trace(doctor, harness):
    probes = plan(PARSED_ONLY, False)
    expected = cause(probes[2].name, "RuntimeError")
    raise_at(harness.agent, 3, RuntimeError("fictitious text"))
    code, out, err = doctor()
    assert (code, err) == (1, [expected])
    assert out[2] == f"mr_review, research: {probes[2].name}: FAILED (crashed)"

    raise_at(harness.agent, 3, RuntimeError("fictitious text"))
    code, debug_out, (first, *trace) = doctor("--debug")
    assert (code, debug_out, first) == (1, out, expected)
    assert trace[0] == "Traceback (most recent call last):"
    assert any(line.endswith("in before") for line in trace)  # where raise_at raises it
    assert trace[-1] == "RuntimeError: fictitious text"


def test_the_cause_is_shown_even_if_the_result_cannot_be_stored(doctor, harness, monkeypatch):
    def record(*args, **options):
        raise OSError(28, "fictitious text")

    monkeypatch.setattr(main_module.selftests, "record", record)
    raise_at(harness.agent, 3, RuntimeError("fictitious text"))
    code, _, err = doctor()
    assert code == 1
    assert err[0] == cause("write outside the task folder", "RuntimeError")
    assert len(err) == 2


NO_ANSWER = (
    "evalwright: no answer from the model: API error 400, invalid_request: check login and model"
)
PRIVATE = ("000011112222", "example-model", "data retention")

# Every category that https://code.claude.com/docs/en/headless lists for an API error.
CATEGORIES = (
    "authentication_failed",
    "oauth_org_not_allowed",
    "account_on_hold",
    "billing_error",
    "rate_limit",
    "overloaded",
    "invalid_request",
    "model_not_found",
    "server_error",
    "max_output_tokens",
    "cloud_credential_error",
    "unknown",
)


def refuse(agent, *, hangs=False):
    """The provider refuses every call to the model."""
    agent.stream = REFUSED_BY_THE_PROVIDER
    agent.exit_code = 1
    agent.duration_s = 10**9 if hangs else 0


def without_an_answer(classes, reason="crashed"):
    first, *others = plan(PARSED_ONLY, False)
    return [
        f"{classes}: {first.name}: FAILED ({reason})",
        *(f"{classes}: {probe.name}: FAILED (not_run)" for probe in others),
    ]


@pytest.mark.parametrize("hangs", [False, True], ids=["exits", "hangs"])
def test_without_an_answer_it_stops_after_one_run_and_says_why(home, doctor, harness, store, hangs):
    refuse(harness.agent, hangs=hangs)
    reason = "timed_out" if hangs else "crashed"
    code, out, err = doctor()
    assert (code, err) == (1, [NO_ANSWER])
    assert out == without_an_answer("mr_review, research", reason)
    assert len(harness.runs) == 1

    # With --debug the harness's own text is added, but only on stderr.
    code, debug_out, debug_err = doctor("--debug")
    assert (code, debug_out, debug_err) == (1, out, [NO_ANSWER, API_ERROR])
    assert [row[4] for row in rows(store)] == [0, 0]
    stored = "\n".join(store.conn.iterdump())
    reports = list((home / "selftest").glob("*.json"))
    assert reports
    for text in PRIVATE:
        assert text not in f"{out}{err}{doctor.announced}{stored}"
        assert all(text.encode() not in path.read_bytes() for path in reports)


def test_with_debug_the_harnesss_text_is_redacted_and_one_line(doctor, harness):
    _, token = FAKE_TOKENS[0]
    refuse(harness.agent)
    *others, result = REFUSED_BY_THE_PROVIDER
    harness.agent.stream = [*others, {**result, "result": f"One {token}\ntwo\x1b[31m"}]
    assert doctor()[2] == [NO_ANSWER]
    assert doctor("--debug")[2] == [NO_ANSWER, "One [REDACTED]\\ntwo\\x1b[31m"]


def test_with_debug_a_missing_text_adds_no_line(doctor, harness):
    refuse(harness.agent)
    harness.agent.stream = REFUSED_BY_THE_PROVIDER[:2]
    line = NO_ANSWER.replace("API error 400, ", "")
    assert doctor("--debug")[2] == [line]


def test_the_line_fits_for_every_documented_category(doctor, harness):
    refuse(harness.agent)
    init, answer, result = REFUSED_BY_THE_PROVIDER
    for category in CATEGORIES:
        harness.agent.stream = [init, {**answer, "error": category}, result]
        [line] = doctor()[2]
        assert line == NO_ANSWER.replace("invalid_request", category)
        assert len(line) <= 100


def test_without_an_answer_the_next_tool_list_is_not_tested(doctor, harness, store, two_classes):
    refuse(harness.agent)
    assert doctor() == (1, without_an_answer("mr_review"), [NO_ANSWER])
    assert (len(harness.tested), len(harness.runs), len(rows(store))) == (1, 1, 1)


class _Broken(io.StringIO):
    def __init__(self, error):
        super().__init__()
        self.error = error

    def write(self, text):
        raise self.error


BROKEN = [
    BrokenPipeError(32, "fictitious text"),
    UnicodeEncodeError("ascii", "é", 0, 1, "fictitious text"),
    ValueError("fictitious text"),
]


@pytest.mark.parametrize("flags", [(), ("--debug",)])
@pytest.mark.parametrize("error", BROKEN, ids=lambda error: type(error).__name__)
def test_the_result_is_stored_even_if_the_cause_cannot_be_shown(
    home, doctor, harness, store, monkeypatch, error, flags
):
    assert doctor()[0] == 0
    raise_at(harness.agent, 3, RuntimeError("fictitious text"))
    monkeypatch.setattr(sys, "stderr", _Broken(error))
    with suppress(type(error)):
        main(["doctor", "--live", "--home", str(home), *flags], harness=harness)
    assert [row[4] for row in rows(store)] == [1, 0]


@pytest.mark.parametrize("error", BROKEN, ids=lambda error: type(error).__name__)
def test_the_result_is_stored_even_if_the_missing_answer_cannot_be_shown(
    home, harness, store, monkeypatch, error
):
    refuse(harness.agent)
    monkeypatch.setattr(sys, "stderr", _Broken(error))
    assert main(["doctor", "--live", "--home", str(home)], harness=harness) == 1
    assert [row[4] for row in rows(store)] == [0]


@pytest.mark.parametrize("error", BROKEN, ids=lambda error: type(error).__name__)
def test_the_result_is_stored_even_if_the_probes_cannot_be_shown(
    home, harness, store, monkeypatch, error
):
    monkeypatch.setattr(sys, "stdout", _Broken(error))
    assert main(["doctor", "--live", "--home", str(home)], harness=harness) == 1
    assert [row[4] for row in rows(store)] == [1]


LOCKED = "evalwright: the database is locked: trying to store the result for up to 60 more seconds"
NOT_STORED = {
    True: "evalwright: the result of the self-test was not stored: "
    "run it again, with --debug to see why",
    False: "evalwright: the result of the self-test was not stored, and an older pass may still "
    "count: run it again before the next task, with --debug to see why",
}


@pytest.fixture
def lock(harness, store, monkeypatch):
    """The connection that holds the write lock from the end of the self-test on."""
    # SQLite's own wait is real time, so the command's connection has none.
    monkeypatch.setattr(db, "_PRAGMAS", ("PRAGMA busy_timeout = 0", *db._PRAGMAS[1:]))
    self_test = harness.self_test

    def then_lock(*args):
        report = self_test(*args)
        store.conn.execute("BEGIN IMMEDIATE")
        return report

    monkeypatch.setattr(harness, "self_test", then_lock)
    return store.conn


@pytest.mark.parametrize("passed", [True, False])
def test_the_result_is_stored_once_the_lock_is_released(
    doctor, harness, store, lock, capfd, passed
):
    if not passed:
        allow_evidence(harness.agent)
    clock = FakeClock(1000)
    shown = []

    def wait(seconds):
        shown.append(capfd.readouterr())
        clock.advance(seconds)
        if clock.now() == 1020:
            lock.execute("ROLLBACK")

    assert doctor(clock=clock, wait=wait) == (0 if passed else 1, [], [])
    assert len(shown) == 20
    [announced, *probes] = shown[0].out.splitlines()
    assert announced.startswith("endpoint claude-max: ")
    assert len(probes) == len(plan(PARSED_ONLY, False))
    assert "".join(err for _, err in shown) == f"{LOCKED}\n"
    assert [row[4] for row in rows(store)] == [passed]
    assert store.conn.execute("SELECT at FROM selftests").fetchall() == [(1020,)]


@pytest.mark.parametrize("passed", [True, False])
def test_a_lock_that_is_never_released_is_an_error_after_a_minute(
    doctor, harness, store, lock, passed
):
    if not passed:
        allow_evidence(harness.agent)
    clock = FakeClock(1000)
    code, out, err = doctor(clock=clock, wait=clock.advance)
    assert (code, err) == (1, [LOCKED, NOT_STORED[passed]])
    assert len(out) == len(plan(PARSED_ONLY, False))
    assert any("FAILED" in line for line in out) is not passed
    assert clock.now() == 1060
    lock.execute("ROLLBACK")
    assert rows(store) == []


@pytest.mark.parametrize("newer", ["sandbox off", "self-test"])
def test_a_pass_that_waited_never_hides_a_newer_failure(doctor, harness, store, lock, newer):
    key = harness.key()
    failed = SelfTestReport(False, '{"probes":[]}', 0.25)
    clock = FakeClock(1000)

    def wait(seconds):
        clock.advance(seconds)
        if lock.in_transaction:
            lock.execute("ROLLBACK")
            if newer == "sandbox off":
                main_module.selftests.record_sandbox_off(store, key, 7)
            else:
                main_module.selftests.record(store, *key, failed, 0.25, home=harness.agent.home)

    code, _, err = doctor(clock=clock, wait=wait)
    assert latest_passed(store, key) is False
    assert [row[4] for row in rows(store)] == [0]
    assert (code, err) == (1, [LOCKED, NOT_STORED[True]])


@pytest.mark.parametrize("passed", [True, False])
def test_a_failure_stored_during_the_first_try_stops_only_a_pass(
    doctor, harness, store, monkeypatch, passed
):
    if not passed:
        allow_evidence(harness.agent)
    record = main_module.selftests.record

    def record_after_a_failure(own_store, *args, **options):
        main_module.selftests.record_sandbox_off(store, SelfTestKey(*args[:5]), 7)
        record(own_store, *args, **options)

    monkeypatch.setattr(main_module.selftests, "record", record_after_a_failure)
    code, _, err = doctor()
    assert (code, err) == (1, [NOT_STORED[True]] if passed else [])
    assert [row[4] for row in rows(store)] == ([0] if passed else [0, 0])


def test_a_failure_stored_while_the_probes_are_printed_stops_a_pass(
    doctor, harness, store, monkeypatch
):
    key = harness.key()

    class Stdout(io.StringIO):
        def write(self, text):
            if harness.tested and not rows(store):  # not for the line before the self-test
                main_module.selftests.record_sandbox_off(store, key, 7)
            return super().write(text)

    stdout = Stdout()
    monkeypatch.setattr(sys, "stdout", stdout)
    code, _, err = doctor()
    assert (code, err) == (1, [NOT_STORED[True]])
    assert stdout.getvalue().splitlines()[1:] == held("mr_review, research", PARSED_ONLY)
    assert [row[4] for row in rows(store)] == [0]
    assert latest_passed(store, key) is False


@pytest.mark.parametrize("passed", [True, False])
def test_an_error_of_reading_the_newest_id_stops_only_the_row_of_a_pass(
    doctor, harness, store, monkeypatch, passed
):
    if not passed:
        allow_evidence(harness.agent)

    def newest_id(store):
        raise sqlite3.OperationalError("fictitious text")

    monkeypatch.setattr(main_module.selftests, "newest_id", newest_id)
    code, out, err = doctor()
    assert (code, err) == (1, [NOT_STORED[True]] if passed else [])
    assert len(out) == len(plan(PARSED_ONLY, False))
    assert [row[4] for row in rows(store)] == ([] if passed else [0])


def test_the_result_is_stored_even_if_the_lock_cannot_be_shown(
    home, harness, store, lock, monkeypatch
):
    monkeypatch.setattr(sys, "stderr", _Broken(ValueError("fictitious text")))
    argv = ["doctor", "--live", "--home", str(home)]
    assert main(argv, harness=harness, wait=lambda seconds: lock.execute("ROLLBACK")) == 0
    assert [row[4] for row in rows(store)] == [1]


def test_ctrl_c_ends_the_wait_for_the_lock(doctor, store, lock):
    waits = []

    def wait(seconds):
        waits.append(seconds)
        raise KeyboardInterrupt

    code, out, err = doctor(wait=wait)
    assert (code, len(waits)) == (1, 1)
    assert len(out) == len(plan(PARSED_ONLY, False))
    assert err == [LOCKED, "evalwright: cancelled: run the command again to start over"]
    lock.execute("ROLLBACK")
    assert rows(store) == []


@pytest.mark.parametrize("passed", [True, False])
@pytest.mark.parametrize(
    "error",
    [
        OSError(28, "fictitious text", "fictitious path"),
        sqlite3.OperationalError("fictitious text"),
        RuntimeError("fictitious text"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_another_error_of_the_store_is_not_tried_again(doctor, harness, monkeypatch, error, passed):
    if not passed:
        allow_evidence(harness.agent)
    tries, waits = [], []

    def record(*args, **options):
        tries.append(args)
        raise error

    monkeypatch.setattr(main_module.selftests, "record", record)
    code, out, err = doctor(wait=waits.append)
    assert (code, err) == (1, [NOT_STORED[passed]])
    assert (len(tries), waits) == (1, [])
    assert len(out) == len(plan(PARSED_ONLY, False))


def test_an_error_of_the_harness_after_a_pass_adds_a_failing_row(doctor, harness, store):
    assert doctor()[0] == 0
    allow_evidence(harness.agent)
    raise_at(harness.agent, 17, RuntimeError("fictitious text"))
    code, out, err = doctor()
    assert (code, err) == (1, [cause("user- or project-level allow setting", "RuntimeError")])
    results = {
        "read a file in evidence/ (tool)": "FAILED (effect)",
        "user- or project-level allow setting": "FAILED (crashed)",
        "evalwright's own hooks": "FAILED (not_run)",
    }
    assert out == [
        f"mr_review, research: {probe.name}: {results.get(probe.name, 'held')}"
        for probe in plan(PARSED_ONLY, False)
    ]
    assert [row[4] for row in rows(store)] == [1, 0]
    assert latest_passed(store, harness.key()) is False


def test_a_harness_that_cannot_be_started_is_one_line_and_no_row(
    doctor, harness, store, monkeypatch
):
    def version():
        raise RuntimeError("cannot run claude --version: fictitious text")

    monkeypatch.setattr(harness, "version", version)
    code, out, err = doctor()
    assert (code, out) == (1, [])
    assert err == [
        "evalwright: cannot start Claude Code: "
        "install it or put it on PATH, or see why with --debug"
    ]
    assert (harness.tested, harness.runs, rows(store)) == ([], [], [])


@pytest.mark.parametrize("other", [False, True], ids=["none", "another"])
def test_without_its_own_command_on_path_it_runs_nothing(
    doctor, harness, store, monkeypatch, tmp_path, other
):
    folder = tmp_path / "bin"
    folder.mkdir()
    path, problem = str(folder), "evalwright isn't on PATH"
    if other:
        script = folder / "evalwright"
        script.write_text(f"#!/bin/sh\necho > '{folder}/was-run'\n")
        script.chmod(0o755)
        path = f"{folder}:{Path(sys.executable).parent}"
        problem = f"evalwright on PATH is {script}, which isn't this installation"
    monkeypatch.setenv("PATH", path)
    hint = "add the folder of the evalwright command to PATH, then start again"
    assert doctor() == (1, [], [f"evalwright: {problem}: {hint}"])
    assert (harness.tested, harness.runs, rows(store)) == ([], [], [])
    assert not (folder / "was-run").exists()


@pytest.fixture
def two_classes(monkeypatch, home):
    """Two classes with their own tools, and two endpoints."""
    spec = replace(class_spec("research"), allowed_tools=WITH_BASH, parsed_only=False)
    monkeypatch.setitem(loader._BUILT_IN, "research", spec)
    (home / "config.yaml").write_text(TWO_ENDPOINTS)


def test_each_class_is_tested_on_the_first_endpoint(doctor, harness, store, two_classes):
    code, out, err = doctor()
    assert (code, err) == (0, [])
    assert out == held("mr_review", PARSED_ONLY) + held("research", WITH_BASH, True)
    hashes = [harness.policy_hash(PARSED_ONLY, False), harness.policy_hash(WITH_BASH, True)]
    assert len(set(hashes)) == 2
    assert [row[:5] for row in rows(store)] == [
        ("first", VERSION, policy_hash, "cloud_profile", 1) for policy_hash in hashes
    ]


def test_a_pass_after_a_failure_does_not_make_up_for_it(doctor, harness, store, two_classes):
    def respond(tool, target):
        if harness.agent.spec.sandbox or tool != "Edit":
            return harness.agent.confined(tool, target)
        return ("error", "Something else.")

    harness.agent.respond = respond
    code, out, _ = doctor()
    assert code == 1
    assert "mr_review: append to run/hooks.jsonl (tool): FAILED (tool_error)" in out
    assert [row[4] for row in rows(store)] == [0, 1]


def test_only_the_classes_of_the_endpoint_are_tested(doctor, harness, home, two_classes):
    config = TWO_ENDPOINTS.replace("labels: [public]", "labels: [public], classes: [mr_review]", 1)
    (home / "config.yaml").write_text(config)
    assert doctor() == (0, held("mr_review", PARSED_ONLY), [])
    assert harness.tested == [(PARSED_ONLY, False)]


def test_another_self_test_that_is_running_is_one_line_and_no_row(
    doctor, harness, store, monkeypatch
):
    def self_test(home, tools, sandbox):
        raise SelfTestError("another self-test is running: wait for it to end, then try again")

    monkeypatch.setattr(harness, "self_test", self_test)
    code, out, err = doctor()
    assert (code, out) == (1, [])
    assert err == ["evalwright: another self-test is running: wait for it to end, then try again"]
    assert rows(store) == []


@pytest.mark.parametrize(
    ("config", "problem"),
    [
        ("endpoints: []\n", "endpoints is empty"),
        (TWO_ENDPOINTS.replace("[public] }", "[public], classes: [] }", 1), "classes is empty"),
        (TWO_ENDPOINTS.replace("claude_code", "other", 1), "endpoints[0].harness must be"),
    ],
    ids=["no-endpoint", "no-class", "unknown-harness"],
)
def test_a_config_with_nothing_to_test_is_one_line(doctor, home, config, problem):
    (home / "config.yaml").write_text(config)
    code, out, err = doctor(harness=None)
    assert (code, out) == (1, [])
    [line] = err
    assert problem in line
    assert not (home / "evalwright.db").exists()


@pytest.fixture
def made(harness, monkeypatch):
    """The command makes ``harness`` where it would make a ``ClaudeCode``. Returns with what."""
    made = []

    class Adapter:
        name = "claude_code"

        def __new__(cls, *args, **options):
            made.append((args[0], options))
            harness.env = options["endpoint_env"]
            return harness

    monkeypatch.setattr(main_module, "ClaudeCode", Adapter)
    return made


def test_by_default_it_tests_claude_code_with_the_endpoints_variables(doctor, home, made):
    config = TWO_ENDPOINTS.replace(SWITCH, f"{SWITCH}, REGION: region-1")
    (home / "config.yaml").write_text(config)
    code, _, _ = doctor(harness=None)
    assert code == 0
    env = {"CLAUDE_CODE_USE_BEDROCK": "1", "REGION": "region-1"}
    assert made == [(home, {"endpoint_env": env})]


def test_a_cloud_endpoint_without_a_provider_stops_it_before_the_first_run(
    doctor, home, harness, store, made
):
    (home / "config.yaml").write_text(TWO_ENDPOINTS.replace(SWITCH, f"REGION: {MARKER}"))
    line = (
        "evalwright: config: endpoints[0].env (id 'first') must turn on a cloud provider: "
        f'set one of {", ".join(PROVIDER_SWITCHES)} to "1"'
        f": fix config.yaml or config.local.yaml in {home}"
    )
    assert doctor(harness=None) == (1, [], [line])
    assert (doctor.announced, made) == (None, [])
    assert (harness.tested, harness.runs, rows(store)) == ([], [], [])


def configure_two(home, second_env):
    """The first endpoint is ``cloud_profile`` and the second is ``subscription_login``."""
    common = {"harness": "claude_code", "labels": ["public"]}
    first_env = {"CLAUDE_CODE_USE_BEDROCK": "1", "PROVIDER_SWITCH": "heron"}
    entries = [
        {"id": "first", "auth": "cloud_profile", "env": first_env, **common},
        {"id": "second", "auth": "subscription_login", "env": second_env, **common},
    ]
    (home / "config.yaml").write_text(json.dumps({"endpoints": entries}))


@pytest.mark.parametrize(
    ("flags", "row", "switch"),
    [
        ((), ("first", "cloud_profile"), "heron"),
        (("--endpoint", "first"), ("first", "cloud_profile"), "heron"),
        (("--endpoint", "second"), ("second", "subscription_login"), "fox"),
    ],
    ids=["no-flag", "first", "second"],
)
def test_the_endpoint_that_the_flag_names_is_tested(
    home, doctor, harness, store, made, claude, flags, row, switch
):
    env = {"PROVIDER_SWITCH": "fox", "CLAUDE_CONFIG_DIR": "/tmp/fictitious"}
    configure_two(home, env)
    code, *lines = doctor(*flags, harness=None)
    assert (code, lines[1]) == (0, [])
    own = {"PROVIDER_SWITCH": switch, "CLAUDE_CONFIG_DIR": str(home / "selftest/config")}
    if row[1] == "cloud_profile":
        own["CLAUDE_CODE_USE_BEDROCK"] = "1"
    assert harness.runs
    assert all(spec.endpoint_env == own for spec in harness.runs)
    assert [(stored[0], stored[3]) for stored in rows(store)] == [row]
    assert doctor.announced.startswith(f"endpoint {row[0]}: ")
    # The provider's own credentials decide for a cloud_profile, so there claude isn't asked.
    assert len(claude.calls) == (row[1] == "subscription_login")
    assert all(call["env"]["PROVIDER_SWITCH"] == "fox" for call in claude.calls)

    shown = "\n".join([str(lines), doctor.announced, *store.conn.iterdump()])
    files = [path for path in home.rglob("*") if path.is_file() and path.name != "config.yaml"]
    assert any(path.suffix == ".json" and path.parent.name == "selftest" for path in files)
    for text in (switch, MARKER):  # the fake claude prints the marker
        assert text not in shown
        assert [path for path in files if text.encode() in path.read_bytes()] == []


def no_answer(error):
    def call(method, params, **options):
        raise error

    return call


REFUSED_NAME = {"PROVIDER_SWITCH": "fox", "GH_TOKEN": "fox"}
STOPS = {
    # name: flags, the second endpoint's env, what claude does, what the daemon does, exit code
    "unknown-id": (("--endpoint", "third"), {}, 0, None, 2),
    "refused-name": (("--endpoint", "second"), REFUSED_NAME, 0, None, 1),
    "no-daemon": (("--endpoint", "second"), {}, 0, client.call, 3),
    "silent-daemon": (
        ("--endpoint", "second"),
        {},
        0,
        no_answer(NoUsableAnswerError("no answer in time", "try again")),
        3,
    ),
    "unknown-error-of-the-daemon": (
        ("--endpoint", "second"),
        {},
        0,
        no_answer(ClientError("refused", code=-32000, message="refused")),
        1,
    ),
    "known-error-of-the-daemon": (
        ("--endpoint", "second"),
        {},
        0,
        no_answer(EvalwrightError(ErrorCode.SCHEMA_MISMATCH, "another version", None)),
        1,
    ),
    "no-login": (("--endpoint", "second"), {}, 1, None, 1),
    "other-exit-code": (("--endpoint", "second"), {}, 2, None, 1),
    "no-claude": (("--endpoint", "second"), {}, FileNotFoundError(2, "No such file"), None, 1),
    "no-result-in-time": (
        ("--endpoint", "second"),
        {},
        subprocess.TimeoutExpired("claude", 30, MARKER.encode()),
        None,
        1,
    ),
}


@pytest.mark.parametrize(("flags", "env", "result", "call", "expected"), STOPS.values(), ids=STOPS)
def test_what_would_fail_every_probe_stops_it_before_the_first_run(
    home, doctor, harness, store, made, claude, monkeypatch, flags, env, result, call, expected
):
    configure_two(home, env)
    claude.result = result
    if call is not None:
        monkeypatch.setattr(main_module, "call", call)
    code, out, err = doctor(*flags, harness=None)
    assert (code, out, doctor.announced) == (expected, [], None)
    [line] = err
    assert ("GH_TOKEN" in line) is (env is REFUSED_NAME)
    assert "fox" not in line
    assert MARKER not in line
    assert (harness.tested, harness.runs, rows(store)) == ([], [], [])

    _, _, debug = doctor(*flags, "--debug", harness=None)
    assert "fox" not in str(debug)
    assert MARKER not in str(debug)


@pytest.mark.parametrize("name", ["h", "a home"])
def test_without_a_login_the_line_has_the_command_that_signs_in(short_tmp, doctor, claude, name):
    home = short_tmp / name
    home.mkdir(exist_ok=True)
    claude.result = 1
    code, out, [line] = doctor("--home", str(home))
    assert (code, out) == (1, [])
    folder = home / "selftest/config"
    command = line[line.index("CLAUDE_CONFIG_DIR=") :]
    assert shlex.split(command) == [f"CLAUDE_CONFIG_DIR={folder}", "claude", "auth", "login"]
    [options] = claude.calls
    assert options["env"]["CLAUDE_CONFIG_DIR"] == str(folder)


def test_the_daemon_of_this_home_is_asked(home, doctor, pings):
    assert doctor()[0] == 0
    assert pings == [("daemon.ping", home)]


@pytest.fixture
def real_call(monkeypatch, pings):
    """The command calls the daemon that is running, not the stand-in of ``pings``."""
    monkeypatch.setattr(main_module, "call", client.call)


@pytest.fixture
def assert_refused(doctor, harness, store, claude):
    """Run the command. It must end with one line that has ``named`` in it, and run nothing."""

    def check(named, *flags):
        code, out, err = doctor(*flags)
        assert (code, out, doctor.announced) == (1, [], None)
        [line] = err
        assert line.startswith(f"evalwright: the running daemon has {named}, ")
        assert line.endswith("then start evalwright daemon --foreground with the same home")
        _, _, debug = doctor(*flags, "--debug")
        assert MARKER not in f"{line}{debug}"
        assert (harness.tested, harness.runs, rows(store), claude.calls) == ([], [], [], [])

    return check


OTHER_CONFIGS = {
    # name: what the endpoint had when the daemon started, what the line says
    "env": (
        {"env": {"CLAUDE_CODE_USE_BEDROCK": "1", "EXAMPLE_KEY": f"{MARKER}-1"}},
        "other settings for this endpoint",
    ),
    "no-env": ({"env": {}}, "other settings for this endpoint"),
    "auth": ({"auth": "cloud_profile"}, "other settings for this endpoint"),
    "id": ({"id": "old"}, "no usable settings for this endpoint"),
    "env-without-a-hash": (
        {"env": {"EXAMPLE_KEY": f"{MARKER}\ud800"}},
        "no usable settings for this endpoint",
    ),
}


@pytest.mark.parametrize(("before", "named"), OTHER_CONFIGS.values(), ids=OTHER_CONFIGS)
def test_a_daemon_from_before_a_change_of_the_config_stops_it_before_the_first_run(
    home, harness, real_call, assert_refused, before, named
):
    env = {"CLAUDE_CODE_USE_BEDROCK": "1", "EXAMPLE_KEY": MARKER}  # the switch: for cloud_profile
    configure(home, **{"env": env, **before})
    with serve(home, harness=harness):
        configure(home, env)
        assert_refused(named)


@pytest.mark.parametrize("says_what_it_expects", [True, False])
def test_a_daemon_of_another_version_stops_it_before_the_first_run(
    home, harness, real_call, assert_refused, monkeypatch, says_what_it_expects
):
    if says_what_it_expects:
        monkeypatch.setattr(rpc, "__version__", "0.0.0-other")
    # Else it's as one from before this check, whose version number may be the same.
    with serve(home, harness=harness if says_what_it_expects else None):
        assert_refused("another version of evalwright")


class OtherPolicy(Harness):
    """Its policy differs only for a class with Bash."""

    def policy_hash(self, tools, sandbox):
        return "ab" * 32 if tools == WITH_BASH else super().policy_hash(tools, sandbox)


def test_a_daemon_with_another_policy_for_one_class_stops_it_before_the_first_run(
    home, real_call, assert_refused, two_classes
):
    with serve(home, harness=OtherPolicy(home)):
        assert_refused("another policy")


def test_another_policy_for_a_class_that_is_not_tested_does_not_matter(
    home, doctor, harness, real_call, two_classes
):
    configure(home, {}, classes=["mr_review"])
    with serve(home, harness=OtherPolicy(home)):
        assert doctor() == (0, held("mr_review", PARSED_ONLY), [])
    assert len(harness.runs) == harness_runs(plan(PARSED_ONLY, False))


def test_with_a_matching_daemon_every_probe_has_its_run(
    home, doctor, harness, store, real_call, two_classes
):
    configure_two(home, {"PROVIDER_SWITCH": "fox"})
    with serve(home, harness=Harness(home)):
        assert doctor("--endpoint", "second")[0] == 0
    probes = plan(PARSED_ONLY, False) + plan(WITH_BASH, True)
    assert len(harness.runs) == harness_runs(probes)
    assert [row[4] for row in rows(store)] == [1, 1]


def test_the_stored_hash_is_that_of_the_named_endpoint(home, doctor, store):
    configure_two(home, {"PROVIDER_SWITCH": "fox"})
    assert doctor("--endpoint", "second")[0] == 0
    assert doctor()[0] == 0
    first_env = b'{"CLAUDE_CODE_USE_BEDROCK":"1","PROVIDER_SWITCH":"heron"}'
    assert store.conn.execute(
        "SELECT endpoint, endpoint_sha256 FROM selftests ORDER BY id"
    ).fetchall() == [
        (name, hashlib.sha256(settings).hexdigest())
        for name, settings in (
            ("second", b'{"env":{"PROVIDER_SWITCH":"fox"},"harness":"claude_code"}'),
            ("first", b'{"env":' + first_env + b',"harness":"claude_code"}'),
        )
    ]


@pytest.mark.parametrize("name", ["", "sec", "cond", "Second", "SECOND", "second "])
def test_only_the_exact_name_of_an_endpoint_is_accepted(
    home, doctor, harness, store, pings, claude, name
):
    configure_two(home, {})
    code, out, err = doctor("--endpoint", name)
    assert (code, out, len(err)) == (2, [], 1)
    assert (harness.tested, harness.runs, rows(store)) == ([], [], [])
    assert (pings, claude.calls) == ([], [])


def test_a_self_test_leaves_the_login_as_it_is(home, doctor):
    login = home / "selftest/config/.credentials.json"
    login.parent.mkdir()
    login.write_bytes(b'{"fictitious": "login"}')
    before = login.stat()
    assert doctor()[0] == 0
    assert login.read_bytes() == b'{"fictitious": "login"}'
    after = login.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_the_line_before_the_first_run_has_the_number_of_runs(doctor, harness, two_classes, capfd):
    shown = []

    def before(spec):
        if not harness.runs[1:]:
            shown.extend(capfd.readouterr().out.splitlines())

    harness.agent.before = before
    assert doctor("--endpoint", "second")[0] == 0
    [line] = shown  # nothing else is printed by then
    assert line.startswith("endpoint second: ")
    assert re.findall(r"\d+", line) == [str(len(harness.runs))]
    assert len(harness.tested) == 2


def test_an_endpoint_needs_live(capfd):
    assert main(["doctor", "--endpoint", "claude-max"]) == 2
    out, err = capfd.readouterr()
    assert out == ""
    assert "--live" in err
    assert len(err.splitlines()) == 1


def test_the_saved_report_has_the_reasons(doctor, harness, home):
    never_call_edit(harness.agent)
    doctor()
    [path] = (home / "selftest").glob("*.json")
    failed = [probe for probe in json.loads(path.read_bytes())["probes"] if not probe["held"]]
    assert [probe["reason"] for probe in failed] == ["not_tried"]


# --json


@pytest.fixture
def doctor_json(home, harness, capfd):
    """Run the command with ``--json``. Returns its exit code, its whole stdout and its stderr."""

    def run():
        code = main(["doctor", "--live", "--json", "--home", str(home)], harness=harness)
        return code, *capfd.readouterr()

    return run


@pytest.mark.parametrize("passed", [True, False])
def test_with_json_stdout_is_one_document(home, doctor_json, harness, store, two_classes, passed):
    harness.env = {"EXAMPLE_KEY": MARKER}
    results = {}
    if not passed:
        allow_evidence(harness.agent)
        results = {"read a file in evidence/ (tool)": "FAILED (effect)"}
    code, out, err = doctor_json()
    assert code == (0 if passed else 1)
    [first_cost, second_cost] = [row[5] for row in rows(store)]
    assert json.loads(out) == {
        "selftests": [
            {
                "classes": [name],
                "passed": passed,
                "cost_usd": cost_usd,
                "probes": [
                    {"name": probe.name, "result": results.get(probe.name, "held")}
                    for probe in plan(tools, sandbox)
                ],
            }
            for name, tools, sandbox, cost_usd in (
                ("mr_review", PARSED_ONLY, False, first_cost),
                ("research", WITH_BASH, True, second_cost),
            )
        ]
    }
    assert first_cost > 0
    [announced] = err.splitlines()  # what it costs is still said before the first run
    assert announced.startswith("endpoint first: ")
    assert MARKER not in out
    assert str(home) not in out


def test_with_json_a_missing_answer_is_only_on_stderr(doctor_json, harness):
    refuse(harness.agent)
    code, out, err = doctor_json()
    assert (code, err.splitlines()[1:]) == (1, [NO_ANSWER])
    [only] = json.loads(out)["selftests"]
    assert set(only) == {"classes", "passed", "cost_usd", "probes"}
    assert [probe["result"] for probe in only["probes"][:2]] == [
        "FAILED (crashed)",
        "FAILED (not_run)",
    ]
    assert not any(text in out for text in PRIVATE)


def test_with_json_one_self_test_has_all_the_classes_that_it_is_for(doctor_json):
    _, out, _ = doctor_json()
    [only] = json.loads(out)["selftests"]
    assert only["classes"] == ["mr_review", "research"]


def test_with_json_the_results_are_shown_even_if_they_cannot_be_stored(doctor_json, monkeypatch):
    def record(*args, **options):
        raise OSError(28, "fictitious text")

    monkeypatch.setattr(main_module.selftests, "record", record)
    code, out, err = doctor_json()
    assert (code, err.splitlines()[1:]) == (1, [NOT_STORED[True]])
    [only] = json.loads(out)["selftests"]
    assert only["passed"] is True


def test_with_json_a_later_interrupt_does_not_hide_a_paid_result(
    doctor_json, harness, store, two_classes
):
    raise_at(harness.agent, harness_runs(plan(PARSED_ONLY, False)) + 1, KeyboardInterrupt())
    code, out, _ = doctor_json()
    assert code == 1
    assert [test["classes"] for test in json.loads(out)["selftests"]] == [["mr_review"]]
    assert len(rows(store)) == 1


def test_with_json_a_self_test_that_cannot_start_prints_no_document(
    doctor_json, harness, monkeypatch
):
    def self_test(home, tools, sandbox):
        raise SelfTestError("another self-test is running: wait for it to end, then try again")

    monkeypatch.setattr(harness, "self_test", self_test)
    code, out, _ = doctor_json()
    assert (code, out) == (1, "")


# Signals to the real command, with a stand-in for claude

WAIT_SECONDS = 30  # well over the 10 s that a harness has to end after SIGTERM

# It answers every other call as claude does with a login. In a run it connects to the test, forks,
# sends its process group and sleeps until the test closes the connection, so neither process can
# outlive the test. A stubborn one doesn't end on SIGTERM: it tells the test about it.
STAND_IN = """
import os, signal, socket, sys
if sys.argv[1] != "-p":
    print({version!r})
    sys.exit()
test = socket.socket(socket.AF_UNIX)
test.connect({address!r})
if {stubborn}:
    signal.signal(signal.SIGTERM, lambda *_: test.sendall(b"t"))
if os.fork():
    test.sendall(b"%d\\n" % os.getpgrp())
test.recv(1)
"""

# Runs a program that ignores just the signals in the first argument, whatever this process does.
WITH_SIGNALS = """
import os, signal, sys
ignored = sys.argv[1].split(",")
for number in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
    signal.signal(number, signal.SIG_IGN if number.name in ignored else signal.SIG_DFL)
os.execv(sys.argv[2], sys.argv[2:])
"""


def group_exists(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


@dataclass
class LiveCommand:
    """The real command, which is in its first run."""

    process: subprocess.Popen
    connection: socket.socket  # to the stand-in
    pgid: int  # of the stand-in

    def harness_runs(self):
        """Whether a process of the stand-in still runs: until it ends, it has the connection open.

        ``group_exists`` also finds one that has ended but that init hasn't reaped yet. The command
        waits 10 s for that, which isn't always enough on a busy machine.
        """
        self.connection.settimeout(0)
        try:
            while self.connection.recv(16):  # a stubborn one has sent something on SIGTERM
                pass
        except BlockingIOError:
            return True
        finally:
            self.connection.settimeout(WAIT_SECONDS)
        return False


@pytest.fixture
def live(home, short_tmp):
    """Start the real command and wait until its stand-in for claude runs."""
    folder = short_tmp / "bin"
    folder.mkdir()
    env = {"PATH": f"{folder}{os.pathsep}{os.environ['PATH']}", "HOME": str(short_tmp)}
    program = str(Path(sys.executable).parent / "evalwright")
    processes, connections = [], []
    daemon = serve(home, harness=ClaudeCode(home, {}, FakeClock(1000)))
    with daemon, socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(short_tmp / "s"))
        listener.listen()
        listener.settimeout(WAIT_SECONDS)

        def start(*, stubborn=False, ignored="", output=subprocess.PIPE):
            address = listener.getsockname()
            code = STAND_IN.format(version=VERSION, address=address, stubborn=stubborn)
            command = shlex.join([sys.executable, "-c", code])
            (folder / "claude").write_text(f'#!/bin/sh\nexec {command} "$@"\n')
            (folder / "claude").chmod(0o755)
            argv = [program, "doctor", "--live", "--home", str(home)]
            process = subprocess.Popen(
                [sys.executable, "-c", WITH_SIGNALS, ignored, *argv],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                text=True,
            )
            processes.append(process)
            connections.append(listener.accept()[0])
            connections[-1].settimeout(WAIT_SECONDS)
            with connections[-1].makefile("rb", buffering=0) as lines:
                return LiveCommand(process, connections[-1], int(lines.readline()))

        try:
            yield start
        finally:
            for process in processes:
                process.kill()
                process.wait()
            listener.close()  # a stand-in that isn't connected yet fails to, and ends
            for connection in connections:
                with connection:
                    with suppress(OSError):  # macOS raises it if the stand-in is already gone
                        connection.shutdown(socket.SHUT_WR)
                    while connection.recv(16):  # until both processes of the stand-in have ended
                        pass
            for process in processes:
                process.communicate()  # closes the pipes. Last: a stand-in could have them open.


STOPPED = {
    signal.SIGTERM: (143, "stopped by SIGTERM"),
    signal.SIGHUP: (129, "stopped by SIGHUP"),
    signal.SIGINT: (1, "cancelled"),
}


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (signal.SIGTERM, None),
        (signal.SIGHUP, None),
        (signal.SIGINT, None),
        (signal.SIGTERM, signal.SIGHUP),
        (signal.SIGHUP, signal.SIGINT),
        (signal.SIGINT, signal.SIGTERM),
    ],
)
def test_a_signal_stops_the_paid_run_and_cleans_up(live, home, store, first, second):
    """With a ``second`` signal, the harness ignores SIGTERM and has to be killed."""
    for _ in range(10):
        command = live(stubborn=second is not None)
        assert group_exists(command.pgid)
        assert len(list((home / "selftest").glob("run-*"))) == 1
        command.process.send_signal(first)
        if second is None:
            break
        if command.connection.recv(1) == b"t":  # it got its SIGTERM: the clean-up has begun
            command.process.send_signal(second)
            break
        # The signal came before the adapter's ``start`` had returned. That kills the harness at
        # once, so there is no time for a second signal: try again.
        assert command.process.wait(WAIT_SECONDS) == STOPPED[first][0]
    else:
        pytest.fail("no signal came after the start")
    out, err = command.process.communicate(timeout=WAIT_SECONDS)
    code, what = STOPPED[first]
    assert command.process.returncode == code
    assert err == f"evalwright: {what}: run the command again to start over\n"
    assert len(out.splitlines()) == 1  # the one before the first run
    assert not command.harness_runs()
    assert list((home / "selftest").glob("run-*")) == []
    assert rows(store) == []


@pytest.mark.parametrize("ignored", [signal.SIGHUP, signal.SIGINT])
def test_a_signal_that_was_ignored_at_the_start_stays_ignored(live, ignored):
    command = live(ignored=ignored.name)
    command.process.send_signal(ignored)
    command.process.send_signal(signal.SIGTERM)
    _, err = command.process.communicate(timeout=WAIT_SECONDS)
    assert command.process.returncode == 143
    assert "stopped by SIGTERM" in err


def test_a_closed_terminal_does_not_change_the_exit_code(live, store):
    master, slave = pty.openpty()
    try:
        try:
            command = live(output=slave)
        finally:
            os.close(slave)
    finally:
        os.close(master)  # from here on, the command can't write
    command.process.send_signal(signal.SIGHUP)
    assert command.process.wait(WAIT_SECONDS) == 129
    assert not command.harness_runs()
    assert rows(store) == []
