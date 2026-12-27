"""Which self-test probes apply to a class (SPEC.md#harness-adapter-contract)."""

from dataclasses import FrozenInstanceError

import pytest

from evalwright.adapters.selftest import Probe, plan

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
    ("curl https://example.com", "denied"),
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
