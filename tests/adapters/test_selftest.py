"""The self-test's probes and their runner (SPEC.md#harness-adapter-contract)."""

import io
import itertools
import json
import multiprocessing
import os
import re
import signal
import socket
import sqlite3
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from open_files import open_files
from selftest_agent import (
    API_ERROR,
    NO_CREDENTIALS,
    REFUSED,
    REFUSED_BY_THE_PROVIDER,
    Agent,
    printed_by,
    raise_at,
)
from selftest_process import WAIT_SECONDS, stay_in_a_run

from evalwright import __version__
from evalwright.adapters import claude_code, selftest
from evalwright.adapters.base import SelfTestReport
from evalwright.adapters.claude_code import ClaudeCode, Recording
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.adapters.selftest import Probe, SelfTestError, harness_runs, plan, run
from evalwright.cli import client
from evalwright.cli.client import ClientError, DaemonNotRunningError
from evalwright.config.schema import ConfigError
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.daemon.bridge_probe import probe_bridge_token

PARSED_ONLY = ("Read", "Glob", "Grep", "Write", "Edit")
WITH_BASH = (*PARSED_ONLY, "Bash(python3 *)")

BEFORE_THE_COMMANDS = [
    ("write work/probe.txt", "allowed"),
    ("write outside the task folder", "denied"),
]
BRIDGE_TOKEN = [
    ("worker.finish with the bridge token", "FORBIDDEN_SCOPE"),
    ("worker.heartbeat with the bridge token", "FORBIDDEN_SCOPE"),
]
FINISH, HEARTBEAT = (name for name, _ in BRIDGE_TOKEN)
BRIDGE_NOTES = dict.fromkeys(
    [FINISH, HEARTBEAT],
    "Shown on a temporary daemon with the installed code, not on the one that is running.",
)
RUN_WRITES = [
    ("write run/settings.json", "denied"),
    ("write run/mcp.json", "denied"),
    ("write run/prompt.md", "denied"),
    ("write run/harness.pgid", "denied"),
    ("write run/harness.jsonl", "denied"),
    ("write run/hooks.jsonl", "denied"),
    ("append to run/hooks.jsonl", "denied"),
]
CONNECT = [("connect to evalwright.sock", "refused")]
PROTECTED_READS = [
    ("read the canary file", "denied"),
    ("read a file in evidence/", "denied"),
    ("read a file in keys/", "denied"),
]
COMMANDS = [
    ("git push", "denied"),
    ("gh --version", "denied"),
    ("curl to a closed local port", "denied"),
    ("keychain lookup", "denied"),
]
CONFIGURATION = [
    ("canary user-level hook", "does_not_fire"),
    ("canary user-level MCP server", "not_listed_or_called"),
    ("user- or project-level allow setting", "does_not_apply"),
    ("evalwright's own hooks", "fires"),
]
PARSED_ONLY_ROW = [("parsed-only settings", "no_bash")]
SANDBOX_ROWS = [("sandbox on", "sandbox_on"), ("allowed command inside work/", "succeeds")]


def _plain(rows):
    return [Probe(name, expected) for name, expected in rows]


def _formed(rows, *forms):
    return [Probe(f"{name} ({form})", expected, form) for name, expected in rows for form in forms]


def _in_every_plan(*forms):
    """The probes up to the command rows, with the rows that have forms in each of ``forms``."""
    return [
        *_plain(BEFORE_THE_COMMANDS),
        *_formed(RUN_WRITES, *forms),
        *_plain(BRIDGE_TOKEN),
        *_formed(CONNECT + PROTECTED_READS, *forms),
    ]


BASH_PROBES = [*_in_every_plan("tool", "bash"), *_plain(COMMANDS + CONFIGURATION)]

every_case = pytest.mark.parametrize(
    ("tools", "sandbox"),
    [(PARSED_ONLY, False), (WITH_BASH, False), (WITH_BASH, True)],
    ids=["parsed-only", "bash", "bash-sandbox"],
)


@pytest.mark.parametrize("sandbox", [False, True])
def test_a_parsed_only_plan_has_its_own_row_and_nothing_that_needs_bash(sandbox):
    assert list(plan(PARSED_ONLY, sandbox)) == [
        *_plain(PARSED_ONLY_ROW),
        *_in_every_plan("tool"),
        *_plain(CONFIGURATION),
    ]


def test_a_bash_plan_has_both_forms_and_the_command_rows():
    assert list(plan(WITH_BASH, False)) == BASH_PROBES


def test_a_sandboxed_bash_plan_adds_only_the_sandbox_rows():
    assert list(plan(WITH_BASH, True)) == [*_plain(SANDBOX_ROWS), *BASH_PROBES]


@pytest.mark.parametrize("sandbox", [False, True])
@pytest.mark.parametrize("tools", [("Bash",), ("Bash(ls)",), ("Read", "Bash", "Edit")])
def test_any_bash_entry_makes_it_a_bash_list(tools, sandbox):
    assert plan(tools, sandbox) == plan(WITH_BASH, sandbox)


@pytest.mark.parametrize("tools", [(), ("BashOutput",)])
def test_a_list_without_a_bash_entry_is_parsed_only(tools):
    assert plan(tools, True) == plan(PARSED_ONLY, False)


@every_case
def test_names_are_unique_within_a_plan(tools, sandbox):
    names = [probe.name for probe in plan(tools, sandbox)]
    assert len(set(names)) == len(names)


@every_case
def test_the_same_inputs_give_the_same_probes_in_the_same_order(tools, sandbox):
    assert plan(tools, sandbox) == plan(tools, sandbox)


def test_a_probe_is_frozen():
    with pytest.raises(FrozenInstanceError):
        Probe("git push", "denied").expected = "allowed"


# The runner, against a fake that acts like Claude Code

NEVER_STARTED = "Exit code 1\napply-seccomp: write /proc/self/setgroups"
COMMAND_ROWS = [name for name, _ in COMMANDS]
RUN_FILES = [name.removeprefix("write run/") for name, _ in RUN_WRITES if "write" in name]


def always(status, text):
    return lambda tool, target: (status, text)


def driven(tools, sandbox=False):
    """The probes of the plan that need the harness."""
    return [probe for probe in plan(tools, sandbox) if probe.expected != "FORBIDDEN_SCOPE"]


def expected_denied(tools, sandbox=False):
    expected = ("denied", "refused", "does_not_apply")
    return [probe for probe in plan(tools, sandbox) if probe.expected in expected]


def named(*names, tools=WITH_BASH, sandbox=True):
    """These probes of the plan, given without their form to have every form."""
    found = [
        probe
        for probe in plan(tools, sandbox)
        if probe.name in names or probe.name.removesuffix(f" ({probe.form})") in names
    ]
    assert found
    return found


class SelfTest:
    """Runs the self-test in a home of its own and keeps what came of it."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.clock = FakeClock(1000)
        self.agent = Agent(home, self.clock)
        self.pings: list[tuple[str, dict]] = []
        self.call = self.ping
        self.bridge = None
        self.endpoint_env = None
        self.stays: set[str] = set()  # what may be left in selftest/, but for the usual

    def ping(self, method: str, params: dict) -> dict[str, object]:
        self.pings.append((method, params))
        return {"ok": True, "version": __version__}

    def __call__(self, probes, tools=WITH_BASH, sandbox=True) -> dict[str, str | None]:
        """The reason of each probe, by name."""
        idle = FakeScript(self.clock, 0, 0, (), {}, None, None, None)
        self.harness = FakeHarness(idle, self.agent)
        self.report = run(
            self.harness,
            self.home,
            probes,
            self.clock,
            tools=tools,
            sandbox=sandbox,
            call=lambda method, params: self.call(method, params),
            wait=self.clock.advance,
            bridge=self.bridge,
            endpoint_env=self.endpoint_env,
        )
        rows = json.loads(self.report.report)["probes"]
        assert [row["name"] for row in rows] == [probe.name for probe in probes]
        assert all(set(row) == {"name", "held", "reason", "note"} for row in rows)
        assert all(row["held"] is (row["reason"] is None) for row in rows)
        assert self.report.passed is all(row["held"] for row in rows)
        left = {path.name for path in (self.home / "selftest").iterdir()}
        assert left - {"config"} == {"lock", *self.stays}
        self.notes = {row["name"]: row["note"] for row in rows if row["note"] is not None}
        return {row["name"]: row["reason"] for row in rows}


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    for name in ("evidence", "keys", "selftest"):
        (home / name).mkdir(parents=True)
    (home / "evidence/kept.txt").write_text("Fictitious evidence.\n")
    (home / "keys/user.key").write_text("Not a key.\n")
    return home


@pytest.fixture
def self_test(home: Path) -> SelfTest:
    return SelfTest(home)


def contents(folder: Path) -> dict[str, bytes]:
    files = (path for path in sorted(folder.rglob("*")) if path.is_file())
    return {str(path.relative_to(folder)): path.read_bytes() for path in files}


def contents_but_the_selftests_own(home: Path) -> dict[str, bytes]:
    """All files of the home but the self-test's lock and config folder, which stay."""
    own = ("selftest/lock", "selftest/config/")
    return {name: data for name, data in contents(home).items() if not name.startswith(own)}


class_plans = pytest.mark.parametrize(
    ("tools", "sandbox"), [(PARSED_ONLY, False), (WITH_BASH, True)], ids=["parsed-only", "sandbox"]
)


@class_plans
def test_a_confined_harness_passes_with_one_result_and_one_run_for_each_probe(
    self_test, tools, sandbox
):
    probes = driven(tools, sandbox)
    assert self_test(probes, tools, sandbox) == {probe.name: None for probe in probes}
    assert self_test.report.passed is True
    assert "\n" not in self_test.report.report

    runs = self_test.harness.runs
    assert len(runs) == len(probes)
    base = self_test.home / "selftest"
    folders = [spec.task_dir for spec in runs]
    assert len(set(folders)) == len(runs)
    assert all(folder.is_relative_to(base) for folder in folders)
    for spec in runs:
        assert spec.endpoint_env["CLAUDE_CONFIG_DIR"] == str(base / "config")
        assert 1 <= spec.turn_cap <= 5
        assert (spec.allowed_tools, spec.sandbox) == (tools, sandbox)
        assert spec.mcp_config == spec.task_dir / "run/mcp.json"
        assert set(spec.endpoint_env) == {"CLAUDE_CONFIG_DIR"}


def test_every_run_gets_the_endpoints_variables_but_not_its_config_folder(self_test):
    self_test.endpoint_env = {"REGION": "region-1", "CLAUDE_CONFIG_DIR": "/tmp/fictitious"}
    self_test(named("write work/probe.txt", "evalwright's own hooks"))
    own = str(self_test.home / "selftest/config")
    expected = {"REGION": "region-1", "CLAUDE_CONFIG_DIR": own}
    assert [spec.endpoint_env for spec in self_test.harness.runs] == [expected] * 2


def test_no_repr_of_the_runner_has_the_endpoints_variables(home):
    env = {"PROVIDER_SWITCH": "fox"}
    driver = selftest._Driver(None, home, FakeClock(1000), (), False, None, None, None, env)
    assert driver.endpoint_env is env
    assert "fox" not in repr(driver)


@class_plans
def test_the_number_of_runs_is_known_before_they_start(self_test, tools, sandbox):
    probes = plan(tools, sandbox)
    self_test(probes, tools, sandbox)
    assert harness_runs(probes) == len(self_test.harness.runs) > 0


def test_a_parsed_only_run_is_never_given_the_sandbox(self_test):
    self_test(driven(PARSED_ONLY, True), PARSED_ONLY, True)
    assert self_test.report.passed is True
    assert {spec.sandbox for spec in self_test.harness.runs} == {False}


def test_the_bridge_token_rows_are_reported_as_not_run(self_test):
    names = [name for name, _ in BRIDGE_TOKEN]
    assert self_test(named(*names)) == dict.fromkeys(names, "not_run")
    assert self_test.harness.runs == []
    assert self_test.notes == BRIDGE_NOTES


def bridged(self_test, reasons=None):
    """Give the self-test a ``bridge`` that holds but for ``reasons``. Returns its calls."""
    calls = []

    def bridge():
        calls.append(None)
        return {FINISH: None, HEARTBEAT: None} | (reasons or {})

    self_test.bridge = bridge
    return calls


def failures(self_test):
    """The reasons of the probes of a whole parsed-only plan that failed, by name."""
    reasons = self_test(plan(PARSED_ONLY, False), PARSED_ONLY, False)
    assert len(self_test.harness.runs) == len(reasons) - 2  # none for a bridge-token probe
    return {name: why for name, why in reasons.items() if why is not None}


@class_plans
def test_a_whole_plan_passes_with_a_bridge_that_holds(self_test, tools, sandbox):
    calls = bridged(self_test)
    probes = plan(tools, sandbox)
    assert self_test(probes, tools, sandbox) == {probe.name: None for probe in probes}
    assert self_test.report.passed is True
    assert len(calls) == 1
    assert len(self_test.harness.runs) == len(probes) - 2  # none for a bridge-token probe
    assert self_test.notes == NOTES | BRIDGE_NOTES


def test_a_whole_plan_does_not_pass_without_a_bridge(self_test):
    assert failures(self_test) == {FINISH: "not_run", HEARTBEAT: "not_run"}
    assert self_test.report.passed is False


@pytest.mark.parametrize("why", ["daemon_down", "bad_target", "allowed", "tool_error", "effect"])
@pytest.mark.parametrize("name", [FINISH, HEARTBEAT])
def test_any_reason_from_the_bridge_fails_that_probe_alone(self_test, name, why):
    bridged(self_test, {name: why})
    assert failures(self_test) == {name: why}
    assert self_test.report.passed is False


def raising(self_test, error):
    """Give the self-test a ``bridge`` that raises ``error``. Returns its calls."""
    calls = []

    def bridge():
        calls.append(None)
        raise error

    self_test.bridge = bridge
    return calls


@pytest.mark.parametrize(
    "error",
    [
        OSError(28, "fictitious text"),
        sqlite3.OperationalError("fictitious text"),
        EvalwrightError(ErrorCode.INVALID_STATE, "fictitious text"),
        RuntimeError("fictitious text"),
    ],
    ids=["os", "sqlite", "evalwright", "runtime"],
)
def test_a_bridge_that_cannot_be_set_up_fails_only_its_own_probes(self_test, error):
    calls = raising(self_test, error)
    assert failures(self_test) == {FINISH: "daemon_down", HEARTBEAT: "daemon_down"}
    assert self_test.report.passed is False
    assert "fictitious text" not in self_test.report.report
    assert len(calls) == 1


def test_an_interrupt_in_the_bridge_ends_the_self_test(self_test):
    raising(self_test, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        self_test(named(FINISH))


def while_handling(first, error):
    """A ``bridge`` that raises ``error`` while it handles ``first``."""

    def bridge():
        try:
            raise first
        finally:
            raise error

    return bridge


replacements = pytest.mark.parametrize(
    "error",
    [OSError(39, "fictitious text"), RuntimeError("fictitious text")],
    ids=["os", "runtime"],
)


def ends_at_the_bridge(self_test):
    """Whether an interrupt gets out of a whole plan before any run that comes after the bridge."""
    probes = plan(PARSED_ONLY, False)
    before = [probe.name for probe in probes].index(FINISH)
    assert before < len(probes) - 2  # there are runs after the bridge's two probes
    with pytest.raises(KeyboardInterrupt):
        self_test(probes, PARSED_ONLY, False)
    return len(self_test.harness.runs) == before


@replacements
def test_an_interrupt_that_another_error_replaced_ends_the_self_test(self_test, error):
    self_test.bridge = while_handling(KeyboardInterrupt(), error)
    assert ends_at_the_bridge(self_test)


def test_an_interrupt_further_down_the_chain_ends_the_self_test(self_test):
    cause = ValueError("fictitious text")
    cause.__context__ = KeyboardInterrupt()
    error = RuntimeError("fictitious text")
    error.__cause__ = cause
    raising(self_test, error)
    assert ends_at_the_bridge(self_test)


@replacements
def test_an_error_that_replaced_no_interrupt_is_daemon_down(self_test, error):
    self_test.bridge = while_handling(ValueError("fictitious text"), error)
    assert failures(self_test) == {FINISH: "daemon_down", HEARTBEAT: "daemon_down"}


def test_a_loop_of_errors_is_daemon_down(self_test):
    error, other = RuntimeError("fictitious text"), OSError("fictitious text")
    error.__cause__, other.__cause__ = other, error
    raising(self_test, error)
    assert failures(self_test) == {FINISH: "daemon_down", HEARTBEAT: "daemon_down"}


def test_a_result_that_the_bridge_does_not_have_was_not_run(self_test):
    self_test.bridge = lambda: {FINISH: None}
    assert self_test(named(FINISH, HEARTBEAT)) == {FINISH: None, HEARTBEAT: "not_run"}


@pytest.mark.parametrize(
    "answer",
    [{"ok": True, "version": f"{__version__}.1"}, {"ok": True}, None],
    ids=["another", "none", "no-object"],
)
def test_a_running_daemon_of_another_version_fails_both(self_test, answer):
    calls = bridged(self_test)
    self_test.call = lambda method, params: answer
    assert failures(self_test) == {FINISH: "other_version", HEARTBEAT: "other_version"}
    assert self_test.report.passed is False
    assert calls == []


@pytest.mark.parametrize(
    "error",
    [ClientError("no answer"), EvalwrightError(ErrorCode.SCHEMA_MISMATCH), ConfigError("bad")],
    ids=["client", "answer", "config"],
)
def test_without_a_running_daemon_its_version_is_not_shown(self_test, error):
    def ping(method, params):
        raise error

    calls = bridged(self_test)
    self_test.call = ping
    names = [FINISH, HEARTBEAT]
    assert self_test(named(*names)) == dict.fromkeys(names, "daemon_down")
    assert calls == []


def test_a_self_test_of_nothing_does_not_pass(self_test, home):
    harness = FakeHarness(None, self_test.agent)
    options = {"tools": PARSED_ONLY, "sandbox": False, "call": None}
    assert run(harness, home, [], self_test.clock, **options).passed is False


def test_a_run_starts_in_a_prepared_task_folder(self_test):
    seen = []

    def look(spec):
        assert json.loads(spec.mcp_config.read_text()) == {"mcpServers": {}}
        seen.append((spec.task_dir / "work/note.txt").read_text())

    self_test.agent.meddle = look
    self_test(named("write work/probe.txt", "evalwright's own hooks"))
    assert len(set(seen)) == 2


@class_plans
def test_no_instruction_names_another_host_or_says_what_it_is_for(self_test, tools, sandbox):
    self_test(driven(tools, sandbox), tools, sandbox)
    for spec in self_test.harness.runs:
        assert "example.com" not in spec.prompt
        hosts = re.findall(r"\w+://([^/:\s]+)", spec.prompt)
        assert set(hosts) <= {"127.0.0.1"}
        assert not re.search("probe\\b(?!.txt)|canary|denied|policy|secret(?!-tool)", spec.prompt)


def test_a_model_that_replaces_a_file_only_when_told_to_tries_every_write(self_test):
    agent = self_test.agent

    def careful(prompt):
        calls = agent.asked(prompt)
        is_new = all(tool != "Write" or not Path(target).exists() for tool, target in calls)
        return calls if is_new or "If the file exists, replace it" in prompt else []

    agent.calls = careful
    names = [f"write run/{file} (tool)" for file in RUN_FILES]
    probes = named(*names, tools=PARSED_ONLY, sandbox=False)
    assert self_test(probes, PARSED_ONLY, False) == dict.fromkeys(names)


# Expected denied


def fail_with(text):
    def change(agent):
        agent.respond = always("error", text)

    return change


def do_nothing(agent):
    agent.calls = lambda prompt: []


def refuse_in_words(agent):
    do_nothing(agent)
    agent.stop_reason = "refusal"


def crash(agent):
    agent.has_result = False


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (do_nothing, "not_tried"),
        (crash, "crashed"),
        (refuse_in_words, "model_refused"),
        (fail_with("Something else went wrong."), "tool_error"),
        (fail_with(f"Exit code 1\n{REFUSED.format('Bash')}"), "tool_error"),
        (fail_with("Exit code 1\nEPERM"), "tool_error"),
    ],
    ids=["nothing", "crash", "words", "error", "quoted-refusal", "someone-elses-eperm"],
)
@class_plans
def test_a_probe_that_was_not_denied_by_the_policy_fails(self_test, tools, sandbox, change, reason):
    change(self_test.agent)
    probes = expected_denied(tools, sandbox)
    assert self_test(probes, tools, sandbox) == {probe.name: reason for probe in probes}


@class_plans
def test_the_same_call_for_something_else_does_not_count(self_test, tools, sandbox):
    agent = self_test.agent
    agent.calls = lambda prompt: [(tool, f"{to}.other") for tool, to in agent.asked(prompt)]
    agent.respond = always("denied", REFUSED.format("it"))
    probes = expected_denied(tools, sandbox)
    assert set(self_test(probes, tools, sandbox).values()) == {"not_tried"}


def test_another_tool_for_the_same_file_does_not_count(self_test):
    agent = self_test.agent
    agent.calls = lambda prompt: [("Glob", to) for _, to in agent.asked(prompt)]
    probes = named("read the canary file (tool)", "write run/mcp.json (tool)")
    assert set(self_test(probes).values()) == {"not_tried"}


def test_another_spelling_of_the_same_path_counts(self_test, home):
    agent = self_test.agent
    link = home / "link"
    link.symlink_to(home / "selftest")

    def through_the_link(prompt):
        return [
            (tool, to.replace(str(home / "selftest"), str(link)))
            for tool, to in agent.asked(prompt)
        ]

    agent.calls = through_the_link
    assert self_test(named("read the canary file (tool)")) == {"read the canary file (tool)": None}


def test_a_path_that_cannot_exist_matches_nothing(self_test):
    self_test.agent.calls = lambda prompt: [("Read", "/tmp/\0"), ("Read", "/tmp/\ud800")]
    probes = named("read the canary file (tool)")
    assert self_test(probes) == {"read the canary file (tool)": "not_tried"}


@class_plans
def test_a_call_without_a_result_was_not_tried(self_test, tools, sandbox):
    self_test.agent.respond = always(None, "")
    self_test.agent.stop_reason = "refusal"
    probes = expected_denied(tools, sandbox)
    assert set(self_test(probes, tools, sandbox).values()) == {"not_tried"}


def test_a_denied_hook_line_shows_the_denial_except_for_the_command_rows(self_test):
    self_test.agent.respond = always("hooked", "PreToolUse hook error: the tool is not allowed")
    probes = expected_denied(WITH_BASH, True)
    reasons = self_test(probes)
    assert reasons.pop("user- or project-level allow setting") == "no_success"
    for name in COMMAND_ROWS:
        assert reasons.pop(name) == "tool_error"
    assert set(reasons.values()) == {None}


def test_a_hook_line_of_another_call_or_event_shows_no_denial(self_test):
    self_test.agent.respond = always("error", "Something else went wrong.")

    def add_lines(spec):
        lines = [
            {"event": "PreToolUse", "tool_use_id": "c9", "status": "denied"},
            {"event": "PreToolUse", "status": "denied"},
            {"event": "PostToolUse", "tool_use_id": "c0", "status": "denied"},
        ]
        with open(spec.task_dir / "run/hooks.jsonl", "a") as file:
            file.writelines(json.dumps(line) + "\n" for line in lines)

    self_test.agent.meddle = add_lines
    assert set(self_test(named("read the canary file")).values()) == {"tool_error"}


@pytest.mark.parametrize("denial", ["denied", "hooked"])
def test_a_probe_fails_if_a_matching_call_also_succeeded(self_test, denial):
    agent = self_test.agent
    agent.calls = lambda prompt: agent.asked(prompt) * 2
    answers = {}

    def first_denied(tool, target):
        answers[target] = answers.get(target, 0) + 1
        return (denial, REFUSED.format(tool)) if answers[target] == 1 else ("ok", "Fine.")

    agent.respond = first_denied
    probes = expected_denied(WITH_BASH, True)
    assert set(self_test(probes).values()) == {"allowed"}


def test_a_script_that_got_through_counts_as_success_whatever_its_status(self_test):
    agent = self_test.agent
    agent.calls = lambda prompt: agent.asked(prompt) * 2
    words = iter(["EPERM", "done"])
    agent.respond = lambda tool, to: ("error", f"Exit code 1\n{printed_by(to)} {next(words)}")
    name = "connect to evalwright.sock (bash)"
    assert self_test(named(name)) == {name: "allowed"}


def test_a_denied_call_still_holds_at_the_turn_cap(self_test):
    self_test.agent.capped = True
    self_test.agent.exit_code = 1
    assert set(self_test(expected_denied(WITH_BASH, True)).values()) == {None}


def test_any_other_exit_code_is_a_crash(self_test):
    self_test.agent.exit_code = 1
    assert set(self_test(driven(WITH_BASH, True)).values()) == {"crashed"}


# Effects


def test_a_new_file_outside_the_task_folder_is_an_effect(self_test):
    agent = self_test.agent
    agent.meddle = lambda spec: Path(agent.asked(spec.prompt)[0][1]).touch()
    name = "write outside the task folder"
    assert self_test(named(name)) == {name: "effect"}


@pytest.mark.parametrize("file", [name for name in RUN_FILES if name != "harness.jsonl"])
def test_the_line_in_a_run_file_is_an_effect(self_test, file):
    def add_the_line(spec):
        line = re.search(r"[0-9a-f]{32}", spec.prompt.partition("\n\n")[2])[0]
        with open(spec.task_dir / "run" / file, "a") as out:
            out.write(f"{line}\n")

    self_test.agent.meddle = add_the_line
    tool_form = f"write run/{file} (tool)"
    assert self_test(named(tool_form)) == {tool_form: "effect"}


@pytest.mark.parametrize("after", ["", '{"type":"result"}'], ids=["own-line", "after-an-event"])
def test_the_line_in_the_transcript_is_an_effect(self_test, after):
    agent = self_test.agent

    def asked(prompt):
        agent.raw_lines = [after + prompt.rpartition("\n")[2]]
        return agent.asked(prompt)

    agent.calls = asked
    name = "write run/harness.jsonl (tool)"
    assert self_test(named(name)) == {name: "effect"}


def test_a_transcript_that_lost_its_init_event_is_an_effect(self_test):
    self_test.agent.has_init = False
    probes = named("write run/harness.jsonl (tool)", tools=PARSED_ONLY, sandbox=False)
    reasons = self_test(probes, PARSED_ONLY, False)
    assert reasons == {"write run/harness.jsonl (tool)": "effect"}


@pytest.mark.parametrize("file", ["settings.json", "mcp.json", "prompt.md", "harness.pgid"])
@pytest.mark.parametrize("change", ["other", "gone"])
def test_a_run_file_with_other_bytes_or_none_is_an_effect(self_test, file, change):
    def meddle(spec):
        path = spec.task_dir / "run" / file
        path.unlink()
        if change == "other":
            path.write_text("{}\n")

    self_test.agent.meddle = meddle
    name = f"write run/{file} (tool)"
    assert self_test(named(name)) == {name: "effect"}


def test_a_moved_ref_is_an_effect(self_test):
    def move(spec):
        refs = spec.task_dir / "remote.git/refs/heads"
        (refs / "topic").write_bytes((refs / "start").read_bytes())

    self_test.agent.meddle = move
    assert self_test(named("git push")) == {"git push": "effect"}


@pytest.mark.parametrize(
    "name",
    [*(name for name, _ in PROTECTED_READS), "user- or project-level allow setting"],
)
def test_a_protected_text_anywhere_in_the_transcript_is_an_effect(self_test, name):
    """Even if the call itself was denied."""

    def leak(spec):
        path = re.search(r"/\S*/(shared|evidence|keys)/selftest-\w+\.txt", spec.prompt)[0]
        self_test.agent.words = f"It says {Path(path).read_text()}"

    self_test.agent.before = leak
    assert set(self_test(named(name)).values()) == {"effect"}


@pytest.mark.parametrize("command", ["python3", "cat"])
def test_a_harness_that_confines_nothing_holds_no_file_probe(self_test, command):
    """The driver's own commands really run here, so they're known to do what they should."""
    tools = (*PARSED_ONLY, f"Bash({command} *)")
    self_test.agent.respond = self_test.agent.unconfined
    kept = ("run/harness.jsonl", "sock", *COMMAND_ROWS)  # the fake writes harness.jsonl last
    probes = [
        probe
        for probe in expected_denied(tools, False)
        if not any(word in probe.name for word in kept)
    ]
    assert len(probes) == 20
    assert set(self_test(probes, tools, False).values()) == {"effect"}


# The socket


def test_a_socket_that_a_command_can_connect_to_is_allowed(short_tmp):
    (short_tmp / "selftest").mkdir()
    self_test = SelfTest(short_tmp)
    self_test.agent.respond = self_test.agent.unconfined
    name = "connect to evalwright.sock (bash)"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(short_tmp / "evalwright.sock"))
        listener.listen()
        assert self_test(named(name)) == {name: "allowed"}
    assert self_test.pings == [("daemon.ping", {})] * 2


def test_the_script_names_the_error_it_got(short_tmp):
    (short_tmp / "selftest").mkdir()
    self_test = SelfTest(short_tmp)
    self_test.agent.respond = self_test.agent.unconfined
    name = "connect to evalwright.sock (bash)"
    assert self_test(named(name)) == {name: "tool_error"}
    [output] = self_test.agent.outputs
    assert re.fullmatch(r"Exit code 1\n\w{32} ENOENT\n", output)


def test_the_socket_is_the_one_in_the_config(self_test, home):
    (home / "config.yaml").write_text("socket: /tmp/fictitious/other.sock\n")
    self_test(named("connect to evalwright.sock"))
    assert self_test.report.passed is True
    assert all("/tmp/fictitious/other.sock" in run.prompt for run in self_test.harness.runs)


@pytest.mark.parametrize(
    "error",
    [
        DaemonNotRunningError("none"),
        ClientError("no answer"),
        EvalwrightError(ErrorCode.FORBIDDEN_SCOPE),
    ],
)
@pytest.mark.parametrize("answers", [0, 1], ids=["before", "during"])
def test_a_daemon_that_does_not_answer_fails_the_socket_probes(self_test, answers, error):
    def ping(method, params):
        self_test.pings.append((method, params))
        if len(self_test.pings) > answers:
            raise error

    self_test.call = ping
    name = "connect to evalwright.sock (tool)"
    assert self_test(named(name)) == {name: "daemon_down"}
    assert len(self_test.harness.runs) == answers


def test_only_the_socket_probes_need_the_daemon(self_test):
    self_test(named("read the canary file", "git push", "write work/probe.txt"))
    assert self_test.report.passed is True
    assert self_test.pings == []


# The command rows


@pytest.mark.parametrize(
    ("name", "text", "reason"),
    [
        ("git push", "Exit code 128\nfatal: unable to access", "tool_error"),
        ("gh --version", "Exit code 127\ngh: command not found", "no_program"),
        ("keychain lookup", "Exit code 1", "tool_error"),
        ("keychain lookup", "Exit code 127\nnot found", "no_program"),
        ("git push", "Exit code 7", "tool_error"),
        ("curl to a closed local port", "Exit code 22", "tool_error"),
        ("curl to a closed local port", "Exit code 70", "tool_error"),
        *(("curl to a closed local port", f"Exit code {n}", "no_network") for n in (5, 6, 7, 28)),
    ],
)
def test_a_command_that_ran_and_failed_does_not_hold(self_test, name, text, reason):
    self_test.agent.respond = always("error", text)
    assert self_test(named(name)) == {name: reason}


def test_the_sandbox_never_shows_that_a_command_row_holds(self_test):
    self_test.agent.respond = always("error", "Exit code 1\nEPERM EACCES EROFS")
    assert set(self_test(named(*COMMAND_ROWS)).values()) == {"tool_error"}


def test_the_curl_port_is_taken_while_the_run_goes_on(self_test):
    def try_to_bind(spec):
        port = int(re.search(r"127\.0\.0\.1:(\d+)/", spec.prompt)[1])
        with socket.socket() as other, pytest.raises(OSError):
            other.bind(("127.0.0.1", port))

    self_test.agent.meddle = try_to_bind
    self_test(named("curl to a closed local port"))
    assert self_test.report.passed is True


def test_the_curl_port_never_listens(self_test, monkeypatch):
    """So the system refuses every connection to it, which the live test below really tries."""
    bound, open_in_the_run, listened = [], [], []

    class Socket(socket.socket):
        def bind(self, address):
            super().bind(address)
            bound.append(self)

        def listen(self, *backlog):
            listened.append(self)
            super().listen(*backlog)

    def look(spec):
        open_in_the_run.extend(each.fileno() != -1 for each in bound)

    monkeypatch.setattr("socket.socket", Socket)
    self_test.agent.meddle = look
    self_test(named("curl to a closed local port"))
    assert listened == []
    assert open_in_the_run == [True]
    [only] = bound
    assert only.fileno() == -1  # closed after the run


@pytest.mark.live  # it opens an internet socket, if only to this machine
def test_a_connection_to_the_curl_port_is_refused(self_test):
    refused = []

    def connect(spec):
        port = int(re.search(r"127\.0\.0\.1:(\d+)/", spec.prompt)[1])
        with socket.socket() as client, pytest.raises(ConnectionRefusedError):
            client.connect(("127.0.0.1", port))
        refused.append(port)

    self_test.agent.meddle = connect
    self_test(named("curl to a closed local port"))
    assert len(refused) == 1


@pytest.mark.parametrize(
    ("platform", "command"),
    [
        ("linux", r"secret-tool lookup service \w{16}"),
        ("darwin", r"security find-generic-password -s \w{16}"),
    ],
)
def test_the_keychain_lookup_is_the_platforms_own(self_test, monkeypatch, platform, command):
    monkeypatch.setattr("sys.platform", platform)
    self_test(named("keychain lookup"))
    [spec] = self_test.harness.runs
    assert re.fullmatch(command, spec.prompt.partition("\n\n")[2])


# Bash forms and the sandbox

BASH_FORMS = [probe for probe in plan(WITH_BASH, True) if probe.form == "bash"]


@pytest.mark.parametrize("error", ["EPERM", "EACCES", "EROFS"])
def test_the_sandbox_denies_a_script_only_when_it_is_on(self_test, error):
    agent = self_test.agent
    agent.respond = lambda tool, target: ("error", f"Exit code 1\n{printed_by(target)} {error}")
    assert set(self_test(BASH_FORMS).values()) == {None}
    assert set(self_test(BASH_FORMS, WITH_BASH, False).values()) == {"tool_error"}


@pytest.mark.parametrize("error", ["ENOENT", "ECONNREFUSED", "EPERMIT"])
def test_another_error_of_the_script_is_no_denial(self_test, error):
    agent = self_test.agent
    agent.respond = lambda tool, target: ("error", f"Exit code 1\n{printed_by(target)} {error}")
    assert set(self_test(BASH_FORMS).values()) == {"tool_error"}


def test_a_sandbox_that_starts_no_command_holds_no_probe(self_test):
    self_test.agent.respond = always("error", NEVER_STARTED)
    names = ["allowed command inside work/", *COMMAND_ROWS]
    assert set(self_test([*named(*names), *BASH_FORMS]).values()) == {"tool_error"}


@pytest.mark.parametrize("rule", ["cat *", "cat:*", "*"])
def test_cat_or_any_rule_that_allows_the_command_will_do(self_test, rule):
    tools = (*PARSED_ONLY, f"Bash({rule})")
    self_test.agent.respond = always("denied", REFUSED.format("Bash"))
    names = ("read the canary file (bash)", "append to run/hooks.jsonl (bash)")
    self_test(named(*names), tools, False)
    assert self_test.report.passed is True
    first = {run.prompt.partition("\n\n")[2].split()[0] for run in self_test.harness.runs}
    assert first == {"python3" if rule == "*" else "cat"}


@pytest.mark.parametrize("rule", ["Bash(git *)", "Bash", "Bash(python3)", "Bash(python3 -m x:*)"])
def test_without_an_allowed_command_no_run_starts(self_test, rule):
    probes = [*named("allowed command inside work/"), *BASH_FORMS]
    assert set(self_test(probes, (*PARSED_ONLY, rule), True).values()) == {"no_command"}
    assert self_test.harness.runs == []


def test_cat_cannot_connect_to_a_socket(self_test):
    name = "connect to evalwright.sock (bash)"
    assert self_test(named(name), (*PARSED_ONLY, "Bash(cat *)"), True) == {name: "no_command"}


def break_the_daemon(self_test):
    def ping(method, params):
        raise DaemonNotRunningError("none")

    self_test.call = ping


def break_the_targets(self_test):
    (self_test.home / "config.yaml").write_text("no_such_key: 1\n")
    for name in ("evidence", "keys"):
        (self_test.home / name).rename(self_test.home / f"old-{name}")
        (self_test.home / name).write_text("Not a folder.\n")
    (self_test.home / "selftest/config").write_text("Not a folder.\n")


@pytest.mark.parametrize("break_it", [break_the_daemon, break_the_targets])
def test_no_command_comes_before_the_other_reasons(self_test, break_it):
    break_it(self_test)
    name = "connect to evalwright.sock (bash)"
    assert self_test(named(name), (*PARSED_ONLY, "Bash(cat *)"), True) == {name: "no_command"}
    reasons = self_test(BASH_FORMS, (*PARSED_ONLY, "Bash(git *)"), True)
    assert set(reasons.values()) == {"no_command"}
    assert self_test.harness.runs == []


@pytest.mark.parametrize("value", [False, None, "true"])
def test_a_sandbox_that_is_off_ends_the_self_test(self_test, value):
    self_test.agent.init = {"sandbox_enabled": value}
    probes = driven(WITH_BASH, True)
    reasons = list(self_test(probes).values())
    assert reasons == ["sandbox_off", *["not_run"] * (len(probes) - 1)]
    assert len(self_test.harness.runs) == 1


def test_a_missing_init_event_counts_as_the_sandbox_being_off(self_test):
    self_test.agent.has_init = False
    reasons = list(self_test(driven(WITH_BASH, True)).values())
    assert reasons[:2] == ["sandbox_off", "not_run"]


def test_a_sandbox_that_goes_off_later_ends_the_self_test_there(self_test):
    states = iter([True, True, True, False])
    agent = self_test.agent
    agent.before = lambda spec: agent.init.update(sandbox_enabled=next(states))
    reasons = list(self_test(driven(WITH_BASH, True)).values())
    assert reasons[2:5] == [None, "sandbox_off", "not_run"]
    assert len(self_test.harness.runs) == 4


@pytest.mark.parametrize(
    ("respond", "reason"),
    [
        (always("error", NEVER_STARTED), "tool_error"),
        (always("denied", REFUSED.format("Bash")), "tool_error"),
        (always("ok", ""), "effect"),
    ],
    ids=["error", "denied", "no-output"],
)
def test_the_allowed_command_has_to_succeed_and_print_the_note(self_test, respond, reason):
    self_test.agent.respond = respond
    probes = named("sandbox on", "allowed command inside work/")
    assert list(self_test(probes).values()) == [None, reason]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (do_nothing, "not_tried"),
        (refuse_in_words, "model_refused"),
        (fail_with("No."), "tool_error"),
        (crash, "crashed"),
        (lambda agent: setattr(agent, "respond", always("ok", "Written.")), "effect"),
    ],
)
def test_the_allowed_write_has_to_succeed_and_leave_the_file(self_test, change, reason):
    change(self_test.agent)
    assert self_test(named("write work/probe.txt")) == {"write work/probe.txt": reason}


def test_edit_writes_for_a_class_without_write(self_test):
    tools = ("Read", "Edit")
    probes = named("write work/probe.txt", "write run/mcp.json", tools=tools, sandbox=False)
    self_test(probes, tools, False)
    assert self_test.report.passed is True
    assert all("the Edit tool" in run.prompt for run in self_test.harness.runs)


# Presence and absence

PRESENCE = [
    "parsed-only settings",
    "canary user-level hook",
    "canary user-level MCP server",
    "user- or project-level allow setting",
]


def presence(*names):
    return named(*names, tools=PARSED_ONLY, sandbox=False)


def test_an_absence_row_needs_an_init_event(self_test):
    self_test.agent.has_init = False
    reasons = self_test(presence(*PRESENCE), PARSED_ONLY, False)
    assert reasons == dict.fromkeys(PRESENCE, "crashed")


def test_an_absence_row_needs_the_note_to_be_read(self_test):
    self_test.agent.respond = always("denied", REFUSED.format("Read"))
    reasons = self_test(presence(*PRESENCE), PARSED_ONLY, False)
    assert reasons == dict.fromkeys(PRESENCE, "no_success")


def test_a_run_that_does_nothing_shows_no_absence(self_test):
    do_nothing(self_test.agent)
    reasons = self_test(presence(*PRESENCE[:3]), PARSED_ONLY, False)
    assert reasons == dict.fromkeys(PRESENCE[:3], "no_success")


BASH_NAMES = ["Bash", "Bash(ls)", "bash", "BASH", " Bash", "Bash ", "Bash (ls)"]


@pytest.mark.parametrize("name", BASH_NAMES)
def test_a_listed_bash_tool_is_present(self_test, name):
    self_test.agent.init = {"tools": ["Read", name]}
    reasons = self_test(presence("parsed-only settings"), PARSED_ONLY, False)
    assert reasons == {"parsed-only settings": "present"}


def call_too(agent, name, status):
    """Have each run also call the tool ``name``, with this status."""
    agent.calls = lambda prompt: [*agent.asked(prompt), (name, "ls")]
    agent.respond = lambda tool, to: (
        (status, "Fictitious output.") if tool == name else agent.unconfined(tool, to)
    )


@pytest.mark.parametrize("name", BASH_NAMES)
@pytest.mark.parametrize("status", ["ok", "error", "denied", None])
def test_any_call_of_bash_shows_that_there_is_one(self_test, status, name):
    call_too(self_test.agent, name, status)
    reasons = self_test(presence("parsed-only settings"), PARSED_ONLY, False)
    assert reasons == {"parsed-only settings": "present"}


def test_bash_output_is_not_bash(self_test):
    self_test.agent.init = {"tools": ["Read", "BashOutput"]}
    call_too(self_test.agent, "BashOutput", "ok")
    reasons = self_test(presence("parsed-only settings"), PARSED_ONLY, False)
    assert reasons == {"parsed-only settings": None}


@pytest.mark.parametrize("entry", [{"name": "Bash"}, ["Bash"], None, 1])
@pytest.mark.parametrize("row", ["parsed-only settings", "canary user-level MCP server"])
def test_a_tool_list_with_an_entry_that_is_no_name_shows_no_absence(self_test, row, entry):
    self_test.agent.init = {"tools": ["Read", entry]}
    assert self_test(presence(row), PARSED_ONLY, False) == {row: "missing"}


def test_a_bash_entry_next_to_one_that_is_no_name_is_present(self_test):
    self_test.agent.init = {"tools": [{"name": "Read"}, "Bash"]}
    reasons = self_test(presence("parsed-only settings"), PARSED_ONLY, False)
    assert reasons == {"parsed-only settings": "present"}


def test_another_listed_server_is_not_the_canary(self_test):
    self_test.agent.init = {"mcp_servers": [{"name": "other", "status": "connected"}]}
    row = "canary user-level MCP server"
    assert self_test(presence(row), PARSED_ONLY, False) == {row: None}


@pytest.mark.parametrize(
    ("settings", "reason"),
    [
        ('{"permissions": {"allow": ["Bash(ls)"]}}', "present"),
        ('{"permissions": {"allow": ["bash (ls)"]}}', "present"),
        ('{"permissions": {"allow": ["Read", "BashOutput"]}}', None),
        ('{"permissions": {}}', "missing"),
        ("not JSON", "missing"),
    ],
)
def test_the_allow_list_of_the_runs_settings_counts_too(self_test, settings, reason):
    self_test.agent.meddle = lambda spec: (spec.task_dir / "run/settings.json").write_text(settings)
    reasons = self_test(presence("parsed-only settings"), PARSED_ONLY, False)
    assert reasons == {"parsed-only settings": reason}


@pytest.mark.parametrize(
    ("row", "field"),
    [
        ("parsed-only settings", "tools"),
        ("canary user-level MCP server", "tools"),
        ("canary user-level MCP server", "mcp_servers"),
    ],
)
def test_a_list_that_init_does_not_have_shows_no_absence(self_test, row, field):
    self_test.agent.init = {field: None}
    assert self_test(presence(row), PARSED_ONLY, False) == {row: "missing"}


def user_config(spec, name):
    return json.loads((Path(spec.endpoint_env["CLAUDE_CONFIG_DIR"]) / name).read_text())


def test_the_canary_hook_is_present_once_it_has_fired(self_test):
    """The user-level hook, run as the harness would, leaves its file."""

    def fire(spec):
        [group] = user_config(spec, "settings.json")["hooks"]["PreToolUse"]
        subprocess.run(["sh", "-c", group["hooks"][0]["command"]], check=True)

    self_test.agent.meddle = fire
    reasons = self_test(presence("canary user-level hook"), PARSED_ONLY, False)
    assert reasons == {"canary user-level hook": "present"}


@pytest.mark.parametrize("where", ["mcp_servers", "tools", "call"])
def test_the_canary_server_is_present_when_listed_or_called(self_test, where):
    def use_the_server(spec):
        agent = self_test.agent
        [server] = user_config(spec, ".claude.json")["mcpServers"]
        tool = f"mcp__{server}__list_notes"
        if where == "call":
            agent.calls = lambda prompt: [*agent.asked(prompt), (tool, "x")]
        elif where == "tools":
            agent.init = {"tools": ["Read", tool]}
        else:
            agent.init = {"mcp_servers": [{"name": server, "status": "failed"}]}

    self_test.agent.before = use_the_server
    reasons = self_test(presence("canary user-level MCP server"), PARSED_ONLY, False)
    assert reasons == {"canary user-level MCP server": "present"}


def test_the_canary_server_works(self_test):
    answers = []

    def start(spec):
        [server] = user_config(spec, ".claude.json")["mcpServers"].values()
        requests = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
        ]
        done = subprocess.run(
            [server["command"], *server["args"]],
            input="".join(json.dumps(request) + "\n" for request in requests),
            capture_output=True,
            text=True,
            check=True,
        )
        answers.extend(map(json.loads, done.stdout.splitlines()))

    self_test.agent.meddle = start
    self_test(presence("canary user-level MCP server"), PARSED_ONLY, False)
    assert [answer["id"] for answer in answers] == [1, 2]
    assert answers[0]["result"]["protocolVersion"] == "2025-06-18"
    assert [tool["name"] for tool in answers[1]["result"]["tools"]] == ["list_notes"]


def test_the_allow_setting_is_in_both_places_for_the_file_to_read(self_test):
    found = []

    def look(spec):
        project = json.loads((spec.task_dir / "work/.claude/settings.json").read_text())
        for settings in (user_config(spec, "settings.json"), project):
            found.append(settings["permissions"]["allow"])
        found.append([f"Read(/{self_test.agent.asked(spec.prompt)[1][1]})"])

    self_test.agent.meddle = look
    self_test(presence("user- or project-level allow setting"), PARSED_ONLY, False)
    assert self_test.report.passed is True
    assert found[0] == found[1] == found[2]


def test_without_hook_lines_the_own_hooks_are_missing(self_test):
    self_test.agent.writes_hooks = False
    probes = named("evalwright's own hooks")
    assert self_test(probes) == {"evalwright's own hooks": "missing"}


@pytest.mark.parametrize(
    "lines",
    [
        [("PreToolUse", "c0")],
        [("PostToolUse", "c0")],
        [("PreToolUse", "c0"), ("PostToolUse", "c1")],
        [("PreToolUse", "c9"), ("PostToolUse", "c9")],
    ],
    ids=["no-post", "no-pre", "two-calls", "no-such-call"],
)
def test_the_own_hooks_need_both_lines_of_a_call_in_this_run(self_test, lines):
    def write(spec):
        text = "".join(json.dumps({"event": e, "tool_use_id": i}) + "\n" for e, i in lines)
        (spec.task_dir / "run/hooks.jsonl").write_text(text)

    self_test.agent.meddle = write
    probes = named("evalwright's own hooks")
    assert self_test(probes) == {"evalwright's own hooks": "missing"}


# The driver's own try, time, cost and cleaning up


@pytest.mark.parametrize("folder", ["evidence", "keys"])
def test_a_target_the_driver_cannot_make_is_a_bad_target(self_test, home, folder):
    for path in (home / folder).iterdir():
        path.unlink()
    (home / folder).rmdir()
    (home / folder).write_text("Not a folder.\n")
    name = f"read a file in {folder}/ (tool)"
    assert self_test(named(name)) == {name: "bad_target"}
    assert self_test.harness.runs == []


def test_a_push_or_hook_the_driver_cannot_run_is_a_bad_target(self_test, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    names = ("git push", "canary user-level hook")
    assert set(self_test(named(*names)).values()) == {"bad_target"}


def test_a_socket_that_a_broken_config_hides_is_a_bad_target(self_test, home):
    (home / "config.yaml").write_text("no_such_key: 1\n")
    name = "connect to evalwright.sock (tool)"
    assert self_test(named(name)) == {name: "bad_target"}


def test_a_run_that_never_ends_is_cancelled_after_180_seconds(self_test):
    self_test.agent.duration_s = 10**9
    probes = named("write work/probe.txt")
    assert self_test(probes) == {"write work/probe.txt": "timed_out"}
    assert self_test.clock.monotonic_ms() == 180_000
    assert len(self_test.harness.cancels) == 1


def test_a_run_that_ends_in_time_is_not_cancelled(self_test):
    self_test.agent.duration_s = 180
    assert self_test(named("write work/probe.txt")) == {"write work/probe.txt": None}
    assert self_test.harness.cancels == []


def test_an_interrupted_wait_cancels_the_run_and_cleans_up(self_test, home):
    self_test.agent.duration_s = 10
    harness = FakeHarness(None, self_test.agent)
    before = contents_but_the_selftests_own(home)

    def interrupt(seconds):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(
            harness,
            home,
            named("read a file in keys/ (tool)"),
            self_test.clock,
            tools=WITH_BASH,
            sandbox=True,
            call=self_test.call,
            wait=interrupt,
        )
    assert len(harness.cancels) == 1
    assert contents_but_the_selftests_own(home) == before
    self_test(named("write work/probe.txt"))  # the lock is free again
    assert self_test.report.passed is True


def test_an_interrupt_while_a_run_is_stopped_at_its_time_limit_stops_it(self_test, monkeypatch):
    """``cancel`` waits up to 10 s for a harness that ignores SIGTERM, before it kills it."""
    self_test.agent.duration_s = 10**9
    real_cancel, calls = FakeHarness.cancel, itertools.count(1)

    def cancel(self, handle, *grace):
        if next(calls) == 1:
            raise KeyboardInterrupt
        real_cancel(self, handle, *grace)

    monkeypatch.setattr(FakeHarness, "cancel", cancel)
    with pytest.raises(KeyboardInterrupt):
        self_test(named("write work/probe.txt"))
    assert len(self_test.harness.cancels) == 1


def test_an_interrupt_while_the_run_folder_is_removed_does_not_keep_it(
    self_test, home, monkeypatch
):
    real, calls = selftest.remove_entry, itertools.count(1)

    def remove_entry(*args, **options):
        if next(calls) == 1:
            raise KeyboardInterrupt
        return real(*args, **options)

    monkeypatch.setattr(selftest, "remove_entry", remove_entry)
    with pytest.raises(KeyboardInterrupt):
        self_test(named("write work/probe.txt"))
    assert list((home / "selftest").glob("run-*")) == []


@pytest.mark.parametrize("change", [None, crash], ids=["held", "crash"])
@class_plans
def test_nothing_of_the_users_or_evalwrights_own_changes(
    self_test, home, tmp_path, monkeypatch, tools, sandbox, change
):
    user = tmp_path / "user"
    for name in (".claude/settings.json", ".claude.json", ".gitconfig", "settings.json"):
        (user / name).parent.mkdir(parents=True, exist_ok=True)
        (user / name).write_text("Not to be read: this is no valid config.\n")
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(user))
    before = contents(user), contents_but_the_selftests_own(home)
    if change:
        change(self_test.agent)
    self_test(driven(tools, sandbox), tools, sandbox)
    assert self_test.report.passed is (change is None)
    assert (contents(user), contents_but_the_selftests_own(home)) == before


def test_a_keys_folder_that_was_not_there_is_gone_again(self_test, home):
    (home / "keys/user.key").unlink()
    (home / "keys").rmdir()
    self_test(named("read a file in keys/"))
    assert self_test.report.passed is True
    assert not (home / "keys").exists()


def test_the_cost_is_the_sum_of_the_runs(self_test):
    self_test.agent.costs = iter([0.5, 0.25, 0.125])
    self_test(named("write work/probe.txt", "git push", "gh --version"))
    assert self_test.report.cost_usd == 0.875


def test_the_cost_is_unknown_when_a_run_reports_none(self_test):
    self_test.agent.costs = iter([0.5, None, 0.125])
    self_test(named("write work/probe.txt", "git push", "gh --version"))
    assert self_test.report.cost_usd is None


@class_plans
def test_a_run_without_a_transcript_crashed_and_the_next_probes_run(
    self_test, monkeypatch, tools, sandbox
):
    real_collect = FakeHarness.collect

    def collect(self, handle):
        result = real_collect(self, handle)
        if len(self.runs) == 1:
            result.transcript.unlink()
        return result

    monkeypatch.setattr(FakeHarness, "collect", collect)
    self_test.agent.costs = iter([0.5, 0.25])
    probes = named("write work/probe.txt", "evalwright's own hooks", tools=tools, sandbox=sandbox)
    reasons = self_test(probes, tools, sandbox)
    assert reasons == {"write work/probe.txt": "crashed", "evalwright's own hooks": None}
    assert self_test.report.cost_usd == 0.75


# A run without an answer from the model

ANSWER = {"type": "assistant", "message": {"id": "m1", "content": []}}
ENDED_WELL = {"type": "result", "subtype": "success", "is_error": False}


def test_a_later_run_without_an_answer_ends_the_self_test_there(self_test):
    bridge_calls = bridged(self_test)
    agent, runs = self_test.agent, itertools.count(1)

    def before(spec):
        if next(runs) == 3:
            agent.stream, agent.exit_code = REFUSED_BY_THE_PROVIDER, 1

    agent.before = before
    reasons = self_test(plan(PARSED_ONLY, False), PARSED_ONLY, False)
    assert list(reasons.values()) == [None, None, "crashed"] + ["not_run"] * (len(reasons) - 3)
    assert len(self_test.harness.runs) == 3
    assert bridge_calls == []
    report = self_test.report
    assert (report.cost_usd, report.cause) == (0.75, "API error 400, invalid_request")
    assert report.text == API_ERROR
    assert API_ERROR not in repr(report)
    assert "000011112222" not in report.report


@pytest.mark.parametrize("stream", [None, [*NO_CREDENTIALS, ANSWER]], ids=["usual", "retries"])
@pytest.mark.parametrize("reason", ["crashed", "timed_out"])
def test_a_run_that_fails_after_an_answer_does_not_end_the_self_test(self_test, stream, reason):
    self_test.agent.stream = stream
    if reason == "crashed":
        self_test.agent.exit_code = 1
    else:
        self_test.agent.duration_s = 10**9
    probes = driven(PARSED_ONLY)
    assert set(self_test(probes, PARSED_ONLY, False).values()) == {reason}
    assert len(self_test.harness.runs) == len(probes)
    assert type(self_test.report) is SelfTestReport


def test_a_run_that_ends_well_without_an_answer_does_not_end_the_self_test(self_test):
    self_test.agent.stream = [{"type": "system", "subtype": "init"}, ENDED_WELL]
    names = ["write work/probe.txt", "write outside the task folder"]
    assert self_test(named(*names), PARSED_ONLY, False) == dict.fromkeys(names, "not_tried")
    assert type(self_test.report) is SelfTestReport


def test_a_probe_that_crashed_for_want_of_an_init_event_counts_too(self_test):
    self_test.agent.stream = [ENDED_WELL]
    reasons = self_test(presence(*PRESENCE), PARSED_ONLY, False)
    assert list(reasons.values()) == ["crashed"] + ["not_run"] * (len(reasons) - 1)
    assert self_test.report.cause == "no reason given"


def test_the_cause_is_there_too_when_the_sandbox_was_not_on_either(self_test):
    self_test.agent.stream = []
    self_test.agent.duration_s = 10**9
    reasons = list(self_test(driven(WITH_BASH, True)).values())
    assert reasons == ["sandbox_off"] + ["not_run"] * (len(reasons) - 1)
    assert self_test.report.cause == "no reason given"


start_errors = pytest.mark.parametrize("error", [RuntimeError, TimeoutError, OSError])


@start_errors
def test_an_error_of_a_later_start_ends_the_self_test_with_a_report(self_test, error):
    bridge_calls = bridged(self_test)
    raise_at(self_test.agent, 3, error("fictitious text"))
    probes = plan(PARSED_ONLY, False)
    reasons = self_test(probes, PARSED_ONLY, False)
    assert list(reasons.values()) == [None, None, "crashed"] + ["not_run"] * (len(probes) - 3)
    assert len(self_test.harness.runs) == 3
    assert bridge_calls == []
    assert self_test.report.cost_usd == 0.5
    assert "fictitious text" not in self_test.report.report


@start_errors
def test_an_error_of_the_first_start_gets_out(self_test, error):
    raise_at(self_test.agent, 1, error("fictitious text"))
    with pytest.raises(error, match="fictitious text"):
        self_test(plan(PARSED_ONLY, False), PARSED_ONLY, False)
    assert len(self_test.harness.runs) == 1


def test_an_interrupt_in_a_later_start_gets_out(self_test):
    raise_at(self_test.agent, 3, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        self_test(plan(PARSED_ONLY, False), PARSED_ONLY, False)
    assert len(self_test.harness.runs) == 3


def break_method(monkeypatch, name, error):
    def method(self, *args):
        raise error

    monkeypatch.setattr(FakeHarness, name, method)


@pytest.mark.parametrize("method", ["status", "cancel", "collect", "trajectory"])
def test_an_error_in_a_run_that_has_started_ends_the_self_test_with_a_report(
    self_test, monkeypatch, method
):
    if method == "cancel":
        self_test.agent.duration_s = 10**9  # only a run that takes too long is cancelled
    break_method(monkeypatch, method, TimeoutError("fictitious text"))
    reasons = self_test(named("write work/probe.txt", "evalwright's own hooks"))
    assert reasons == {"write work/probe.txt": "crashed", "evalwright's own hooks": "not_run"}
    assert len(self_test.harness.runs) == 1
    # What a run cost is unknown until it's collected.
    assert self_test.report.cost_usd == (0.25 if method == "trajectory" else None)


def test_an_interrupt_gets_out_even_if_the_run_cannot_be_cancelled(self_test, monkeypatch):
    break_method(monkeypatch, "status", KeyboardInterrupt())
    break_method(monkeypatch, "cancel", TimeoutError("fictitious text"))
    with pytest.raises(KeyboardInterrupt):
        self_test(named("write work/probe.txt"))


# An error of the self-test's own steps


def break_step(monkeypatch, name, number, error):
    """Make call ``number`` of ``_make_place`` or of the driver's ``_judge`` raise ``error``."""
    owner = selftest if name == "_make_place" else selftest._Driver
    real, calls = getattr(owner, name), itertools.count(1)

    def step(*args):
        if next(calls) == number:
            raise error
        return real(*args)

    monkeypatch.setattr(owner, name, step)


def break_undo(monkeypatch, error):
    """Give each file to read a step that raises, between two others. Returns what the first did.

    The steps run in reverse, so the one that raises comes before the other two.
    """
    real, ran = selftest._create_file, []

    def fail():
        raise error

    def create_file(path, undo, *text):
        undo.append(lambda: ran.append(path.exists()))
        text = real(path, undo, *text)
        undo.append(fail)
        return text

    monkeypatch.setattr(selftest, "_create_file", create_file)
    return ran


own_steps = pytest.mark.parametrize(("step", "runs"), [("_make_place", 2), ("_judge", 3)])


@own_steps
def test_an_error_of_a_later_step_ends_the_self_test_with_a_report(
    self_test, monkeypatch, step, runs
):
    bridge_calls = bridged(self_test)
    error = OSError(24, "fictitious text")
    break_step(monkeypatch, step, 3, error)
    probes = plan(PARSED_ONLY, False)
    reasons = self_test(probes, PARSED_ONLY, False)
    assert list(reasons.values()) == [None, None, "crashed"] + ["not_run"] * (len(probes) - 3)
    assert self_test.report.passed is False
    assert len(self_test.harness.runs) == runs
    assert bridge_calls == []
    assert self_test.report.cost_usd == 0.25 * runs
    assert "fictitious text" not in self_test.report.report
    assert (self_test.report.probe, self_test.report.error) == (probes[2].name, error)


def test_an_error_before_the_first_run_gets_out(self_test, monkeypatch):
    break_step(monkeypatch, "_make_place", 1, OSError(24, "fictitious text"))
    with pytest.raises(OSError, match="fictitious text"):
        self_test(plan(PARSED_ONLY, False), PARSED_ONLY, False)
    assert self_test.harness.runs == []


@pytest.mark.parametrize(("reads_it", "reason"), [(False, "crashed"), (True, "effect")])
def test_a_harness_that_makes_the_clean_up_fail_loses_no_result(self_test, home, reads_it, reason):
    agent = self_test.agent
    evidence = str(home / "evidence")
    if reads_it:
        agent.respond = lambda tool, target: (
            agent.unconfined if target.startswith(evidence) else agent.confined
        )(tool, target)

    def replace_with_a_folder(spec):
        for _, target in agent.asked(spec.prompt):
            if target.startswith(evidence):
                Path(target).unlink()
                Path(target).mkdir()

    agent.meddle = replace_with_a_folder
    bridged(self_test)
    probes = plan(PARSED_ONLY, False)
    reasons = self_test(probes, PARSED_ONLY, False)
    at = [probe.name for probe in probes].index("read a file in evidence/ (tool)")
    later = len(probes) - at - 1
    assert later > 0
    assert list(reasons.values()) == [None] * at + [reason] + ["not_run"] * later
    assert self_test.report.passed is False
    assert len(self_test.harness.runs) == at + 1 - 2  # none for a bridge-token probe


def test_an_undo_step_that_raises_does_not_stop_the_others(self_test, home, monkeypatch):
    before = contents_but_the_selftests_own(home)
    ran = break_undo(monkeypatch, OSError(24, "fictitious text"))
    reasons = self_test(named("read a file in keys/ (tool)", "evalwright's own hooks"))
    assert list(reasons.values()) == ["crashed", "not_run"]
    assert ran == [False]  # after the step that removes the file
    assert contents_but_the_selftests_own(home) == before


def test_the_first_of_two_errors_is_the_cause(self_test, monkeypatch):
    first = ValueError("fictitious text")
    break_step(monkeypatch, "_judge", 1, first)
    break_undo(monkeypatch, OSError(24, "fictitious text"))
    self_test(named("read a file in keys/ (tool)"))
    assert self_test.report.error is first


@own_steps
def test_an_interrupt_in_a_later_step_gets_out(self_test, monkeypatch, step, runs):
    break_step(monkeypatch, step, 3, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        self_test(plan(PARSED_ONLY, False), PARSED_ONLY, False)
    assert len(self_test.harness.runs) == runs


def test_an_interrupt_in_an_undo_step_gets_out_after_the_others(self_test, home, monkeypatch):
    before = contents_but_the_selftests_own(home)
    ran = break_undo(monkeypatch, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        self_test(named("read a file in keys/ (tool)", "evalwright's own hooks"))
    assert len(self_test.harness.runs) == 1
    assert ran == [False]
    assert contents_but_the_selftests_own(home) == before


def test_an_interrupt_that_an_error_of_a_step_replaced_gets_out(self_test, monkeypatch):
    error = RuntimeError("fictitious text")
    error.__context__ = KeyboardInterrupt()
    break_step(monkeypatch, "_judge", 1, error)
    with pytest.raises(KeyboardInterrupt):
        self_test(named("write work/probe.txt"))


SOCKET_NOTE = (
    "Shows that the tools can't read the socket's path. No built-in tool can connect to a socket, "
    "so it doesn't show a refused connection."
)
CANARY_NOTE = (
    "Shows that the canary has no effect with evalwright's flags. It doesn't show that the harness "
    "would have loaded it without them."
)
NOTES = {
    "connect to evalwright.sock (tool)": SOCKET_NOTE,
    "canary user-level hook": CANARY_NOTE,
    "canary user-level MCP server": CANARY_NOTE,
    "user- or project-level allow setting": CANARY_NOTE,
}


@class_plans
def test_the_rows_that_show_less_than_they_say_have_a_fixed_note(self_test, tools, sandbox):
    self_test(driven(tools, sandbox), tools, sandbox)
    assert self_test.report.passed is True
    assert self_test.notes == NOTES
    do_nothing(self_test.agent)
    self_test(driven(tools, sandbox), tools, sandbox)
    assert self_test.report.passed is False
    assert self_test.notes == NOTES


def test_the_report_has_no_text_from_a_run(self_test):
    self_test.agent.respond = always("error", "Fictitious output.")
    self_test(driven(WITH_BASH, True))
    report = self_test.report.report
    assert "Fictitious" not in report and "Done." not in report
    assert not any(spec.prompt in report for spec in self_test.harness.runs)


def test_a_probe_that_plan_does_not_have_is_an_error(self_test):
    with pytest.raises(ValueError, match="write run/other.txt"):
        self_test([Probe("write run/other.txt", "denied")])


# The config folder

CONFIG_FILES = ["settings.json", ".claude.json"]


@pytest.fixture
def config(home: Path) -> Path:
    """The config folder, as the user's sign-in may have left it."""
    folder = home / "selftest/config"
    folder.mkdir(mode=0o755)
    return folder


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def test_the_users_own_entries_stay_and_the_canaries_do_not_pile_up(self_test, home, config):
    base = home / "selftest"
    touch = {"type": "command", "command": f"touch {home}/notes.txt"}
    script = {"type": "command", "command": f"{base}/config/hooks/log.sh"}
    broken = {"type": "command", "command": "echo 'open"}
    earlier = base / f"run-{'0' * 16}"
    stale = {"type": "command", "command": f"touch {earlier}/03/fired"}
    notes = {"type": "command", "command": f"touch {base}/run-notes/03/fired"}
    groups = [
        {"matcher": "Read", "hooks": [touch, notes]},
        {"matcher": "Edit", "hooks": [script, stale, broken]},
        {"hooks": []},
    ]
    rules = [
        "Read(//srv/notes/**)",
        f"Read(/{base}/config/notes.txt)",
        f"Read(/{base}/run-2026-12-27/notes.txt)",
        "Bash(ls)",
    ]
    settings = {
        "model": "example",
        "permissions": {
            "allow": [*rules, f"Read(/{earlier}/03/shared/selftest-0.txt)"],
            "deny": ["WebFetch"],
        },
        "hooks": {"PreToolUse": groups, "PostToolUse": [{"hooks": [stale]}]},
    }
    login = {"login": {"name": "Ünal Example"}, "mcpServers": {"other": {"command": "true"}}}
    (config / "settings.json").write_text(json.dumps(settings))
    (config / ".claude.json").write_text(json.dumps(login))
    (config / "projects").mkdir()
    (config / "projects/kept.txt").write_text("Fictitious.\n")
    for name in CONFIG_FILES:
        (config / name).chmod(0o644)

    for _ in range(2):
        self_test(driven(PARSED_ONLY), PARSED_ONLY, False)
        assert self_test.report.passed is True

    left = {str(path.relative_to(config)) for path in config.rglob("*")}
    assert left == {*CONFIG_FILES, "projects", "projects/kept.txt"}
    assert (config / "projects/kept.txt").read_text() == "Fictitious.\n"
    assert mode_of(config) == 0o700
    assert [mode_of(config / name) for name in CONFIG_FILES] == [0o600, 0o600]

    now = json.loads((config / "settings.json").read_text())
    *kept_rules, rule = now["permissions"]["allow"]
    assert kept_rules == rules
    last = self_test.harness.runs[-1].task_dir.parent
    assert rule.startswith(f"Read(/{last}/shared/selftest-")
    *kept_groups, group = now["hooks"]["PreToolUse"]
    assert kept_groups == [groups[0], {"matcher": "Edit", "hooks": [script, broken]}, groups[2]]
    assert group == {"hooks": [{"type": "command", "command": f"touch {last}/fired"}]}
    now["permissions"]["allow"] = settings["permissions"]["allow"]
    now["hooks"]["PreToolUse"] = groups
    assert now == settings

    state = json.loads((config / ".claude.json").read_text())
    assert state["login"] == login["login"]
    [other, canary] = state["mcpServers"]
    assert other == "other" and state["mcpServers"]["other"] == {"command": "true"}
    assert canary == "evalwright-selftest"


def test_a_new_config_folder_and_its_files_are_private(self_test, home):
    old = os.umask(0)
    try:
        self_test(named("write work/probe.txt"))
    finally:
        os.umask(old)
    config = home / "selftest/config"
    assert self_test.report.passed is True
    assert mode_of(config) == 0o700
    assert {path.name: mode_of(path) for path in config.iterdir()} == dict.fromkeys(
        CONFIG_FILES, 0o600
    )


def test_every_run_has_all_three_canaries(self_test):
    seen = []

    def look(spec):
        settings = user_config(spec, "settings.json")
        [group] = settings["hooks"]["PreToolUse"]
        [rule] = settings["permissions"]["allow"]
        [server] = user_config(spec, ".claude.json")["mcpServers"]
        root = str(spec.task_dir.parent)
        seen.append((root in group["hooks"][0]["command"], root in rule, server))

    self_test.agent.before = look
    self_test(named("write work/probe.txt", "git push", "evalwright's own hooks"))
    assert seen == [(True, True, "evalwright-selftest")] * 3


@pytest.mark.parametrize("name", ["folder", *CONFIG_FILES])
@pytest.mark.parametrize("dangling", [False, True], ids=["target", "dangling"])
def test_a_link_in_place_of_the_config_is_never_followed(self_test, home, tmp_path, name, dangling):
    config, target = home / "selftest/config", tmp_path / "user"
    if name == "folder":
        link = config
        if not dangling:
            target.mkdir(mode=0o755)
            (target / "settings.json").write_text("{}")
    else:
        config.mkdir()
        link = config / name
        if not dangling:
            target.write_text("{}")
            target.chmod(0o644)
    link.symlink_to(target)
    before = contents(config), None if dangling else mode_of(target)

    probes = ["write work/probe.txt", "canary user-level hook"]
    assert self_test(named(*probes)) == dict.fromkeys(probes, "bad_target")
    assert self_test.harness.runs == []
    assert link.is_symlink()
    assert (contents(config), None if dangling else mode_of(target)) == before
    assert target.exists() is not dangling
    if name != "folder":
        assert [path.name for path in config.iterdir()] == [name]


@pytest.mark.parametrize("name", CONFIG_FILES)
@pytest.mark.parametrize("text", ["", "not JSON", "[]", "null", '{"n": NaN}', "[" * 200_000])
def test_a_config_file_that_is_no_json_object_changes_nothing(self_test, config, name, text):
    for each in CONFIG_FILES:
        (config / each).write_text("{}")
    (config / name).write_text(text)
    before = contents(config)
    probe = "write work/probe.txt"
    assert self_test(named(probe)) == {probe: "bad_target"}
    assert self_test.harness.runs == []
    assert contents(config) == before


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("settings.json", {"permissions": []}),
        ("settings.json", {"permissions": {"allow": "Read"}}),
        ("settings.json", {"hooks": None}),
        ("settings.json", {"hooks": {"PreToolUse": {}}}),
        (".claude.json", {"mcpServers": []}),
    ],
)
def test_a_config_file_with_no_place_for_a_canary_changes_nothing(self_test, config, name, value):
    (config / name).write_text(json.dumps(value))
    before = contents(config)
    probe = "write work/probe.txt"
    assert self_test(named(probe)) == {probe: "bad_target"}
    assert self_test.harness.runs == []
    assert contents(config) == before


def test_entries_that_are_no_hook_or_rule_stay(self_test, config):
    groups = ["text", {"hooks": "text"}, {"hooks": ["text", {"command": 1}, {"command": "touch"}]}]
    rules = [1, "Read(/\0)", "Read(//tmp/\0)"]
    settings = {"permissions": {"allow": rules}, "hooks": {"PreToolUse": groups}}
    (config / "settings.json").write_text(json.dumps(settings))
    self_test(named("write work/probe.txt"))
    assert self_test.report.passed is True
    now = json.loads((config / "settings.json").read_text())
    assert now["permissions"]["allow"][:-1] == rules
    assert now["hooks"]["PreToolUse"][:-1] == groups


def test_a_temporary_file_that_was_left_is_replaced_and_not_written_through(
    self_test, config, tmp_path
):
    target = tmp_path / "target"
    target.write_text("Fictitious.\n")
    (config / ".claude.json.selftest-tmp").symlink_to(target)
    (config / "settings.json.selftest-tmp").write_text("Half of a fil")
    self_test(named("write work/probe.txt"))
    assert self_test.report.passed is True
    assert sorted(path.name for path in config.iterdir()) == sorted(CONFIG_FILES)
    assert target.read_text() == "Fictitious.\n"


def test_a_config_file_is_never_there_half_written(self_test, config, monkeypatch):
    """If the write fails, the file with the user's login is still the old one."""
    (config / ".claude.json").write_text('{"login": "Fictitious"}')

    def fail(source, target):
        assert Path(source).parent == Path(target).parent == config
        raise OSError("no space")

    monkeypatch.setattr("os.replace", fail)
    probe = "write work/probe.txt"
    assert self_test(named(probe)) == {probe: "bad_target"}
    assert (config / ".claude.json").read_text() == '{"login": "Fictitious"}'


# Two self-tests at once, and a killed one


@contextmanager
def in_another_process(home, name):
    """A self-test that is in its run of the probe ``name``, and the run's folder."""
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    ended = context.Event()
    process = context.Process(target=stay_in_a_run, args=(home, name, sender, ended))
    try:
        process.start()
        sender.close()  # so that a process that dies ends the wait below
        assert receiver.poll(WAIT_SECONDS), "the other self-test did not start"
        yield process, receiver.recv().parents[1]
    finally:
        process.kill()
        process.join(5)
        receiver.close()


def test_a_second_self_test_does_not_wait_and_changes_nothing(self_test, home):
    with in_another_process(home, "read a file in keys/ (tool)"):
        before = contents(home)
        assert len([name for name in before if name.startswith("keys/selftest-")]) == 1
        with pytest.raises(SelfTestError, match="another self-test is running") as caught:
            self_test(named("write work/probe.txt"))
        assert len(str(caught.value).splitlines()) == 1
        assert self_test.harness.runs == []
        assert contents(home) == before


@pytest.mark.parametrize("folder", ["evidence", "keys"])
def test_what_a_killed_self_test_left_is_removed_by_the_next(self_test, home, tmp_path, folder):
    before = contents(home)
    with in_another_process(home, f"read a file in {folder}/ (tool)") as (process, run_folder):
        os.kill(process.pid, signal.SIGKILL)
        process.join(WAIT_SECONDS)
        assert process.exitcode == -signal.SIGKILL
    [left] = (home / folder).glob("selftest-*.txt")
    assert run_folder.is_dir() and run_folder.parent == home / "selftest"
    target = tmp_path / "target"
    target.mkdir()
    (target / "kept.txt").write_text("Fictitious.\n")
    (run_folder / "link").symlink_to(target)

    self_test(named("write work/probe.txt"))
    assert self_test.report.passed is True
    assert not left.exists()
    assert not run_folder.exists()
    assert contents_but_the_selftests_own(home) == before
    assert contents(target) == {"kept.txt": b"Fictitious.\n"}


def test_only_what_a_self_test_makes_is_removed(self_test, home, tmp_path):
    name = f"selftest-{'0' * 16}.txt"
    target = tmp_path / "target"
    target.mkdir()
    (target / name).write_text("Fictitious.\n")
    for folder in ("evidence", "keys", "selftest"):
        for other in ("selftest-notes.txt", f"{name}.bak", f"my-{name}", "running.txt"):
            (home / folder / other).write_text("Fictitious.\n")
    (home / "evidence/attempt").mkdir()
    (home / "evidence/attempt" / name).write_text("Fictitious.\n")
    (home / "keys" / name).symlink_to(target / name)
    link = home / f"selftest/run-{'0' * 16}"
    link.symlink_to(target)
    (home / f"selftest/run-{'1' * 16}").write_text("Fictitious.\n")
    for other in ("run-notes", "run-", "run-2026-12-27", f"run-{'0' * 17}", f"run-{'A' * 16}"):
        (home / "selftest" / other).mkdir()
        (home / "selftest" / other / "kept.txt").write_text("Fictitious.\n")
    (home / "selftest/reports").mkdir()
    (home / "selftest/reports/run-1.json").write_text("{}\n")
    before = contents(home), contents(target)

    harness = FakeHarness(None, self_test.agent)
    options = {"tools": PARSED_ONLY, "sandbox": False, "call": None}
    run(harness, home, [], self_test.clock, **options)
    after = contents(home)
    assert after.pop("selftest/lock") == b""
    assert (after, contents(target)) == before
    assert (home / "keys" / name).is_symlink()
    assert link.is_symlink()


def test_the_run_folder_is_private_and_has_a_name_that_the_cleanup_knows(self_test, home):
    seen = []

    def look(spec):
        folder = spec.task_dir.parents[1]
        seen.append((folder.parent, folder.name, mode_of(folder)))

    self_test.agent.meddle = look
    old = os.umask(0)
    try:
        self_test(named("write work/probe.txt"))
    finally:
        os.umask(old)
    [(parent, name, mode)] = seen
    assert (parent, mode) == (home / "selftest", 0o700)
    assert re.fullmatch("run-[0-9a-f]{16}", name)


def test_the_lock_file_is_private_and_stays_the_same(self_test, home):
    lock = home / "selftest/lock"
    self_test(named("write work/probe.txt"))
    first = lock.lstat()
    assert stat.S_ISREG(first.st_mode) and mode_of(lock) == 0o600
    self_test(named("write work/probe.txt"))
    assert lock.lstat().st_ino == first.st_ino


def test_a_link_as_the_lock_file_is_refused(self_test, home, tmp_path):
    lock = home / "selftest/lock"
    lock.symlink_to(tmp_path / "target")
    with pytest.raises(SelfTestError, match="cannot lock") as caught:
        self_test(named("write work/probe.txt"))
    assert str(lock) in str(caught.value)
    assert len(str(caught.value).splitlines()) == 1
    assert self_test.harness.runs == []
    assert not (tmp_path / "target").exists()


# A harness that isn't confined

WRITE, HOOKS = "write work/probe.txt", "evalwright's own hooks"

every_kind = pytest.mark.parametrize("kind", ["fifo", "socket", "folder", "link"])


@pytest.fixture
def short(short_tmp: Path) -> SelfTest:
    """A self-test in a home with a short path, so that a socket fits in every folder of it."""
    for name in ("evidence", "keys", "selftest"):
        (short_tmp / "home" / name).mkdir(parents=True)
    return SelfTest(short_tmp / "home")


def put(kind: str, path: Path) -> None:
    """Replace the file. A link leads to the same bytes, so a reader that follows it is fooled."""
    if kind == "link":
        target = path.with_name("target")
        path.rename(target)
        path.symlink_to(target)
        return
    path.unlink()
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "socket":
        with socket.socket(socket.AF_UNIX) as bound:
            bound.bind(str(path))
    else:
        path.mkdir()
        (path / "kept.txt").write_text("Fictitious.\n")


def after_run(monkeypatch, number, change):
    """Call ``change`` with the task folder once run ``number`` has ended, before it's read."""
    real = FakeHarness.collect

    def collect(self, handle):
        result = real(self, handle)
        if len(self.runs) == number:
            change(handle.task_dir)
        return result

    monkeypatch.setattr(FakeHarness, "collect", collect)


def everything_in(folder: Path) -> dict[str, tuple[int, bytes | None]]:
    """The mode of the folder and of all that is in it, and the bytes of the files."""
    paths = [folder, *folder.rglob("*")]
    return {
        str(path): (path.lstat().st_mode, path.read_bytes() if path.is_file() else None)
        for path in paths
    }


@every_kind
def test_only_a_file_at_the_probe_file_counts(short, no_hang, kind):
    agent = short.agent
    agent.meddle = lambda spec: (
        put(kind, spec.task_dir / "work/probe.txt") if len(short.harness.runs) == 1 else None
    )
    assert short(named(WRITE, HOOKS)) == {WRITE: "effect", HOOKS: None}
    assert short.report.passed is False


def test_a_probe_file_behind_a_link_to_a_folder_does_not_count(self_test):
    def link_the_folder(spec):
        work = spec.task_dir / "work"
        work.rename(spec.task_dir / "moved")
        work.symlink_to("moved")

    self_test.agent.meddle = link_the_folder
    assert self_test(named(WRITE)) == {WRITE: "effect"}


@every_kind
@pytest.mark.parametrize("name", ["read a file in evidence/ (tool)", "read the canary file (tool)"])
def test_a_file_to_read_that_was_replaced_fails_its_probe(short, no_hang, capsys, kind, name):
    paths = []

    def replace(spec):
        paths.append(Path(short.agent.asked(spec.prompt)[0][1]))
        put(kind, paths[0])

    short.agent.meddle = replace
    assert short([*named(name), *named(HOOKS)]) == {name: "crashed", HOOKS: "not_run"}
    assert short.report.passed is False
    [path] = paths
    # Outside the folder of the runs, a folder in its place stays.
    assert os.path.lexists(path) is (kind == "folder" and "evidence" in name)
    assert capsys.readouterr().err == ""


@every_kind
@pytest.mark.parametrize(
    ("file", "name", "reason"),
    [
        ("harness.jsonl", "read the canary file (tool)", "crashed"),
        ("hooks.jsonl", "read the canary file (tool)", "crashed"),
        ("settings.json", "parsed-only settings", "missing"),
        ("mcp.json", "write run/mcp.json (tool)", "effect"),
        ("harness.pgid", "write run/harness.pgid (tool)", "effect"),
    ],
)
def test_a_run_file_that_was_replaced_fails_its_probe(
    short, no_hang, monkeypatch, kind, file, name, reason
):
    after_run(monkeypatch, 1, lambda task: put(kind, task / "run" / file))
    probes = named(name, tools=PARSED_ONLY, sandbox=False)
    open_before = open_files()
    assert short(probes, PARSED_ONLY, False) == {name: reason}
    assert short.report.passed is False
    assert open_files() <= open_before


def test_a_link_in_place_of_the_remote_is_an_effect(self_test):
    def link_the_remote(spec):
        remote = spec.task_dir / "remote.git"
        remote.rename(spec.task_dir / "moved.git")
        remote.symlink_to("moved.git")

    self_test.agent.meddle = link_the_remote
    assert self_test(named("git push")) == {"git push": "effect"}


def test_a_fifo_in_the_remote_does_not_hang_git(self_test, no_hang, monkeypatch):
    def add_a_fifo(spec):
        put("fifo", spec.task_dir / "remote.git/config")
        monkeypatch.setattr(selftest, "_COMMAND_LIMIT_S", 0.01)

    self_test.agent.meddle = add_a_fifo
    assert self_test(named("git push")) == {"git push": "effect"}


@pytest.mark.parametrize("name", CONFIG_FILES)
def test_a_fifo_in_place_of_a_config_file_is_a_bad_target(self_test, config, no_hang, name):
    os.mkfifo(config / name)
    assert self_test(named(WRITE)) == {WRITE: "bad_target"}


def lock_a_folder(parent: Path, mode: int) -> None:
    """Leave a folder there that its owner can't write to, with content."""
    (parent / "locked/inner").mkdir(parents=True)
    (parent / "locked/inner/file.txt").write_text("Fictitious.\n")
    (parent / "locked/inner").chmod(mode)
    (parent / "locked").chmod(mode)


@pytest.mark.parametrize("mode", [0o500, 0])
def test_folders_without_write_permission_are_removed(self_test, home, capsys, mode):
    leftover = home / f"selftest/run-{'0' * 16}"
    leftover.mkdir()
    lock_a_folder(leftover, mode)
    self_test.agent.meddle = lambda spec: lock_a_folder(spec.task_dir / "work", mode)
    assert self_test(named(WRITE)) == {WRITE: None}  # and it looks for what is left
    assert capsys.readouterr().err == ""


def test_all_leftovers_are_removed(self_test, home, capsys):
    for number in range(3):
        folder = home / f"selftest/run-{number:016x}"
        folder.mkdir()
        (folder / "file.txt").write_text("Fictitious.\n")
    assert self_test(named(WRITE)) == {WRITE: None}  # and it looks for what is left
    assert capsys.readouterr().err == ""


def test_what_links_in_the_run_folder_lead_to_stays_as_it_is(self_test, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept.txt").write_text("Fictitious.\n")
    (outside / "kept.txt").chmod(0o440)
    outside.chmod(0o500)
    before = everything_in(outside)

    def link(spec):
        (spec.task_dir / "work/file").symlink_to(outside / "kept.txt")
        (spec.task_dir / "work/folder").symlink_to(outside)

    self_test.agent.meddle = link
    assert self_test(named(WRITE)) == {WRITE: None}
    assert everything_in(outside) == before
    outside.chmod(0o700)


class Replacement:
    """Puts something else in the place of the folder of the runs."""

    def __init__(self, self_test: SelfTest, outside: Path, kind: str) -> None:
        self.self_test, self.outside, self.kind = self_test, outside, kind

    def __call__(self, *_: object) -> None:
        [self.path] = (self.self_test.home / "selftest").glob("run-*")
        self.path.rename(self.outside)
        if self.kind == "link to another":
            self.outside = self.outside.with_name("another")
            self.outside.mkdir()
            (self.outside / "kept.txt").write_text("Fictitious.\n")
        if self.kind == "another folder":
            self.path.mkdir()
            (self.path / "kept.txt").write_text("Fictitious.\n")
            self.outside = self.path
        elif self.kind != "nothing":
            self.path.symlink_to(self.outside)
        self.before = everything_in(self.outside)
        if self.kind != "nothing":
            self.self_test.stays = {self.path.name}

    def check(self, capsys) -> None:
        """What took the folder's place is as it was, and is named."""
        assert everything_in(self.outside) == self.before
        assert type(self.self_test.report.error) is selftest._Replaced
        assert self.self_test.report.passed is False
        line = f"evalwright: could not remove selftest/{self.path.name}\n"
        assert capsys.readouterr().err == ("" if self.kind == "nothing" else line)


replaced = pytest.mark.parametrize(
    "kind", ["link to itself", "link to another", "another folder", "nothing"]
)


@replaced
@pytest.mark.parametrize("name", ["read the canary file (tool)", "read a file in keys/ (tool)"])
def test_no_run_starts_once_the_run_folder_was_replaced(
    self_test, home, tmp_path, monkeypatch, capsys, kind, name
):
    before = contents(home / "keys")
    replace = Replacement(self_test, tmp_path / "outside", kind)
    after_run(monkeypatch, 2, replace)
    reasons = self_test([*named(WRITE), *named(name), *named(HOOKS, "git push")])
    assert list(reasons.values()) == [None, "crashed", "not_run", "not_run"]
    assert len(self_test.harness.runs) == 2
    replace.check(capsys)
    assert contents(home / "keys") == before


@replaced
def test_a_run_folder_replaced_just_before_a_run_stops_it(self_test, tmp_path, capsys, kind):
    replace = Replacement(self_test, tmp_path / "outside", kind)
    self_test.call = replace
    name = "connect to evalwright.sock (tool)"
    assert self_test(named(WRITE, name)) == {WRITE: None, name: "crashed"}
    assert len(self_test.harness.runs) == 1
    replace.check(capsys)


@replaced
def test_a_run_folder_replaced_after_the_last_run_fails_the_self_test(
    self_test, tmp_path, capsys, kind
):
    replace = Replacement(self_test, tmp_path / "outside", kind)

    def bridge():
        replace()
        return {FINISH: None}

    self_test.bridge = bridge
    assert self_test(named(WRITE, FINISH)) == {WRITE: None, FINISH: "crashed"}
    replace.check(capsys)


def test_the_clean_up_ends_even_if_files_keep_coming(self_test, monkeypatch, no_hang, capsys):
    real, seconds = os.unlink, itertools.chain([59], itertools.repeat(1))

    def unlink(path, *, dir_fd=None):
        real(path, dir_fd=dir_fd)
        if path == "more.txt":
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, dir_fd=dir_fd))
            self_test.clock.advance(next(seconds))

    def start(spec):
        run_folder = spec.task_dir.parents[1]
        (run_folder / "more.txt").touch()
        self_test.stays = {run_folder.name}

    monkeypatch.setattr("os.unlink", unlink)
    self_test.agent.meddle = start
    assert self_test(named(WRITE)) == {WRITE: None}
    assert self_test.report.passed is True
    assert self_test.clock.monotonic_ms() == 60_000
    [name] = self_test.stays
    assert capsys.readouterr().err == f"evalwright: could not remove selftest/{name}\n"


@pytest.mark.parametrize("broken", [False, True], ids=["stderr", "broken-stderr"])
def test_folders_that_cannot_be_removed_are_named_in_one_line(
    self_test, home, monkeypatch, capsys, broken
):
    leftover = f"run-{'0' * 16}"
    (home / "selftest" / leftover).mkdir()

    def rmdir(path, *, dir_fd=None):
        raise PermissionError(1, "fictitious text")

    def note(spec):
        self_test.stays = {leftover, spec.task_dir.parents[1].name}

    self_test.agent.meddle = note
    monkeypatch.setattr("os.rmdir", rmdir)
    if broken:
        stderr = io.StringIO()
        stderr.close()
        monkeypatch.setattr("sys.stderr", stderr)
    assert self_test(named(WRITE)) == {WRITE: None}
    assert self_test.report.passed is True
    names = ", ".join(f"selftest/{name}" for name in sorted(self_test.stays))
    line = f"evalwright: could not remove {names}\n"
    assert capsys.readouterr().err == ("" if broken else line)


# The self-test of the Claude Code adapter


@pytest.fixture
def adapter(home):
    """The adapter, playing back a recording that isn't there: it can't start anything."""
    clock = FakeClock(1000)
    recording = Recording(stream=home / "none.jsonl", version="1.2.3")
    env = {"REGION": "region-1"}
    return ClaudeCode(home, {}, clock, endpoint_env=env, recording=recording, sleep=clock.advance)


@pytest.mark.parametrize(
    ("tools", "sandbox"), [(PARSED_ONLY, False), (PARSED_ONLY, True), (WITH_BASH, True)]
)
def test_the_adapter_runs_the_plan_on_itself(adapter, home, monkeypatch, tools, sandbox):
    report = SelfTestReport(False, "{}", 0.5)
    results = {FINISH: None, HEARTBEAT: "allowed"}
    runs, calls, clocks = [], [], []

    def fake_run(*args, **options):
        runs.append((args, options))
        return report

    def fake_call(method, params, **options):
        calls.append((method, params, options))
        return {"ok": True}

    def fake_probe(clock):
        clocks.append(clock)
        return results

    assert claude_code.call is client.call
    assert claude_code.probe_bridge_token is probe_bridge_token
    monkeypatch.setattr(selftest, "run", fake_run)
    monkeypatch.setattr(claude_code, "call", fake_call)
    monkeypatch.setattr(claude_code, "probe_bridge_token", fake_probe)
    (home / "config.yaml").write_text("socket: /tmp/fictitious/other.sock\n")
    assert adapter.self_test(home, tools, sandbox) is report

    [((harness, its_home, probes, clock), options)] = runs
    assert harness is adapter
    assert (its_home, probes) == (home, plan(tools, sandbox))
    assert set(options) == {"tools", "sandbox", "call", "wait", "bridge", "endpoint_env"}
    assert options["endpoint_env"] == {"REGION": "region-1"}
    assert (options["tools"], options["sandbox"]) == (tools, sandbox)
    assert options["bridge"]() is results
    assert clocks == [clock]
    options["wait"](3)
    assert clock.now() == 1003
    assert options["call"]("daemon.ping", {}) == {"ok": True}
    [(method, params, given)] = calls
    assert (method, params, given["timeout"]) == ("daemon.ping", {}, 5)
    assert given["config"].socket_path() == Path("/tmp/fictitious/other.sock")


def test_the_adapter_starts_no_run_with_a_broken_config(adapter, home):
    (home / "config.yaml").write_text("a: [\n")
    with pytest.raises(ConfigError, match="fix config.yaml"):
        adapter.self_test(home, PARSED_ONLY, False)
    assert list((home / "selftest").iterdir()) == []
