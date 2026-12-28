"""``evalwright doctor --live``, with a fake harness that the real self-test drives."""

import io
import json
import sys
from contextlib import closing, suppress
from dataclasses import replace
from pathlib import Path

import pytest
from selftest_agent import Agent, raise_at

from evalwright import __version__
from evalwright.adapters import selftest
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.adapters.selftest import SelfTestError, plan
from evalwright.classes import loader
from evalwright.classes.loader import class_spec
from evalwright.cli import main as main_module
from evalwright.cli.main import main
from evalwright.core.clock import FakeClock, SystemClock
from evalwright.daemon.selftests import SelfTestKey, latest_passed
from evalwright.store import db
from evalwright.store.repo import SqliteStore

VERSION = "1.2.3"
PARSED_ONLY = class_spec("research").allowed_tools
WITH_BASH = (*PARSED_ONLY, "Bash(python3 *)")
TWO_ENDPOINTS = """\
endpoints:
  - { id: first, harness: claude_code, auth: cloud_profile, labels: [public] }
  - { id: second, harness: claude_code, auth: subscription_login, labels: [public] }
"""


class Harness(FakeHarness):
    """Its ``self_test`` is the real one, on itself. The bridge-token probes hold."""

    def __init__(self, home):
        self.clock = FakeClock(1000)
        self.agent = Agent(home, self.clock)
        idle = FakeScript(self.clock, 0, 0, (), {}, None, None, None)
        super().__init__(idle, self.agent)
        self.tested = []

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
        )


@pytest.fixture
def home(short_tmp):  # the command refuses a home whose socket path is too long
    home = short_tmp / "h"
    for name in ("evidence", "keys", "selftest"):
        (home / name).mkdir(parents=True)
    return home


@pytest.fixture
def harness(home):
    return Harness(home)


@pytest.fixture
def doctor(home, harness, capsys):
    """Run the command. Returns its exit code and its lines on stdout and on stderr."""

    def run(*flags, harness=harness):
        code = main(["doctor", "--live", "--home", str(home), *flags], harness=harness)
        out, err = capsys.readouterr()
        return code, out.splitlines(), err.splitlines()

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


def test_a_confined_harness_passes_with_one_line_for_each_probe(doctor, harness, store):
    # Both built-in classes have the same tools, so one self-test is for both.
    assert doctor() == (0, held("mr_review, research", PARSED_ONLY), [])
    assert harness.tested == [(PARSED_ONLY, False)]
    policy_hash = harness.policy_hash(PARSED_ONLY, False)
    key = SelfTestKey("claude-max", VERSION, policy_hash, "subscription_login")
    assert latest_passed(store, key) is True
    assert rows(store) == [(*key, 1, 0.25 * len(harness.runs))]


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
    policy_hash = harness.policy_hash(PARSED_ONLY, False)
    key = SelfTestKey("claude-max", VERSION, policy_hash, "subscription_login")
    assert latest_passed(store, key) is False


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


class _BrokenPipe(io.StringIO):
    def write(self, text):
        raise BrokenPipeError(32, "fictitious text")


@pytest.mark.parametrize("flags", [(), ("--debug",)])
def test_the_result_is_stored_even_if_the_cause_cannot_be_shown(
    home, doctor, harness, store, monkeypatch, flags
):
    assert doctor()[0] == 0
    raise_at(harness.agent, 3, RuntimeError("fictitious text"))
    monkeypatch.setattr(sys, "stderr", _BrokenPipe())
    with suppress(BrokenPipeError):
        main(["doctor", "--live", "--home", str(home), *flags], harness=harness)
    assert [row[4] for row in rows(store)] == [1, 0]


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
    policy_hash = harness.policy_hash(PARSED_ONLY, False)
    key = SelfTestKey("claude-max", VERSION, policy_hash, "subscription_login")
    assert latest_passed(store, key) is False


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


def test_by_default_it_tests_claude_code_with_the_endpoints_variables(
    doctor, harness, home, monkeypatch
):
    made = []

    class Adapter:
        name = "claude_code"

        def __new__(cls, *args, **options):
            made.append((args[0], options))
            return harness

    monkeypatch.setattr(main_module, "ClaudeCode", Adapter)
    config = TWO_ENDPOINTS.replace("[public] }", "[public], env: { REGION: region-1 } }", 1)
    (home / "config.yaml").write_text(config)
    code, _, _ = doctor(harness=None)
    assert code == 0
    assert made == [(home, {"endpoint_env": {"REGION": "region-1"}})]


def test_live_is_required():
    with pytest.raises(SystemExit) as exc:
        main(["doctor"])
    assert exc.value.code == 2


def test_the_saved_report_has_the_reasons(doctor, harness, home):
    never_call_edit(harness.agent)
    doctor()
    [path] = (home / "selftest").glob("*.json")
    failed = [probe for probe in json.loads(path.read_bytes())["probes"] if not probe["held"]]
    assert [probe["reason"] for probe in failed] == ["not_tried"]
