"""The settings a Claude Code run gets (SPEC.md#claude-code-adapter)."""

import json
from pathlib import Path

import pytest

from evalwright.adapters.claude_settings import is_parsed_only, render_settings

GOLDEN = Path(__file__).parent / "golden/settings-parsed-only.json"
TASK = Path("/srv/evalwright/tasks/t-0001")
HOME = Path("/srv/evalwright")
PARSED_ONLY = ("Read", "Glob", "Grep", "Write", "Edit")
WITH_BASH = (*PARSED_ONLY, "Bash(ls)", "Bash(cat:*)")

MCP_RULE = "mcp__evalwright__*"
PATH_RULES = {
    "Read": ["Read(//srv/evalwright/tasks/t-0001/**)"],
    "Glob": ["Glob(//srv/evalwright/tasks/t-0001/**)"],
    "Grep": ["Grep(//srv/evalwright/tasks/t-0001/**)"],
    "Write": [
        "Write(//srv/evalwright/tasks/t-0001/artifacts/**)",
        "Write(//srv/evalwright/tasks/t-0001/work/**)",
    ],
    "Edit": [
        "Edit(//srv/evalwright/tasks/t-0001/artifacts/**)",
        "Edit(//srv/evalwright/tasks/t-0001/work/**)",
    ],
}

both_tool_lists = pytest.mark.parametrize(
    "tools", [PARSED_ONLY, WITH_BASH], ids=["parsed-only", "with-bash"]
)


def _settings(
    tools: tuple[str, ...], *, task: Path = TASK, home: Path = HOME, sandbox: bool = False
) -> dict:
    return json.loads(render_settings(task, home, tools, sandbox))


def _allow(tools: tuple[str, ...]) -> list[str]:
    return _settings(tools)["permissions"]["allow"]


def test_a_parsed_only_render_matches_the_golden_file():
    assert render_settings(TASK, HOME, PARSED_ONLY, False) == GOLDEN.read_bytes()


@both_tool_lists
def test_the_same_arguments_give_the_same_bytes(tools):
    assert render_settings(TASK, HOME, tools, True) == render_settings(TASK, HOME, tools, True)


def test_the_file_tools_are_scoped_and_nothing_else_is_allowed():
    expected = [rule for rules in PATH_RULES.values() for rule in rules]
    assert sorted(_allow(PARSED_ONLY)) == sorted([*expected, MCP_RULE])


@pytest.mark.parametrize("omitted", PARSED_ONLY)
def test_an_omitted_tool_gets_no_allow_rule(omitted):
    tools = tuple(tool for tool in PARSED_ONLY if tool != omitted)
    expected = [rule for tool in tools for rule in PATH_RULES[tool]]
    assert sorted(_allow(tools)) == sorted([*expected, MCP_RULE])


def test_the_mcp_tools_are_allowed_even_with_no_other_tool():
    assert _allow(()) == [MCP_RULE]


@both_tool_lists
@pytest.mark.parametrize(
    "rule",
    [
        "Bash(gh:*)",
        "Bash(glab:*)",
        "Bash(git push:*)",
        "Bash(curl:*)",
        "Bash(wget:*)",
        "Bash(ssh:*)",
        "Bash(scp:*)",
        "Bash(nc:*)",
        "Bash(security:*)",
        "Bash(secret-tool:*)",
        "WebFetch",
        "WebSearch",
        "Read(~/.ssh/**)",
        "Read(~/.aws/**)",
        "Read(~/.gnupg/**)",
        "Read(~/.config/gh/**)",
        "Read(~/.config/glab-cli/**)",
        "Read(~/.config/gcloud/**)",
        "Read(~/.azure/**)",
        "Read(~/.kube/**)",
        "Read(~/.docker/**)",
        "Read(~/.claude/**)",
    ],
)
def test_every_render_denies(tools, rule):
    assert rule in _settings(tools)["permissions"]["deny"]


@both_tool_lists
@pytest.mark.parametrize("home", ["/srv/evalwright", "/opt/other"])
def test_reads_of_the_keys_folder_are_denied_under_the_given_home(tools, home):
    deny = _settings(tools, home=Path(home))["permissions"]["deny"]
    assert [rule for rule in deny if "keys" in rule] == [f"Read(/{home}/keys/**)"]


def test_the_sandbox_argument_changes_nothing_for_a_parsed_only_list():
    rendered = render_settings(TASK, HOME, PARSED_ONLY, True)
    assert rendered == render_settings(TASK, HOME, PARSED_ONLY, False)
    assert "sandbox" not in json.loads(rendered)
    assert not any(rule.startswith("Bash") for rule in _allow(PARSED_ONLY))


def test_bash_rules_are_allowed_as_written():
    bash = [rule for rule in _allow(WITH_BASH) if rule.startswith("Bash")]
    assert bash == ["Bash(ls)", "Bash(cat:*)"]


def test_a_bare_bash_entry_does_not_allow_every_command():
    assert _allow(("Bash", "Bash(ls)")) == [MCP_RULE, "Bash(ls)"]


def test_the_sandbox_is_on_only_when_asked_for_with_bash():
    on = _settings(WITH_BASH, sandbox=True)
    assert on["sandbox"] == {"enabled": True, "allowUnsandboxedCommands": False}
    assert "sandbox" not in _settings(WITH_BASH, sandbox=False)


@both_tool_lists
def test_each_hook_runs_evalwright_hook_with_its_event(tools):
    assert _settings(tools)["hooks"] == {
        event: [{"hooks": [{"type": "command", "command": f"evalwright hook {event}"}]}]
        for event in ("PreToolUse", "PostToolUse", "SubagentStop")
    }


def test_special_characters_in_paths_survive():
    # `${home}` in the task path must stay as it is, not become the evalwright home.
    task = '/srv/my "own" ${home}/tasks/t-0001'
    home = '/srv/my "own" $files'
    permissions = _settings(PARSED_ONLY, task=Path(task), home=Path(home))["permissions"]
    assert f"Read(/{task}/**)" in permissions["allow"]
    assert f"Edit(/{task}/work/**)" in permissions["allow"]
    assert f"Read(/{home}/keys/**)" in permissions["deny"]


@pytest.mark.parametrize(
    ("task", "home"), [(Path("tasks/t-0001"), HOME), (TASK, Path("evalwright"))]
)
def test_a_relative_path_is_refused(task, home):
    # With one slash too few, the rule would silently match a different folder.
    with pytest.raises(ValueError, match="not an absolute path"):
        render_settings(task, home, PARSED_ONLY, False)


@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        (("Read", "Write"), True),
        ((), True),
        (("BashOutput",), True),
        (("Read", "Bash(ls)"), False),
        (("Bash",), False),
    ],
)
def test_parsed_only_means_no_bash_entry(tools, expected):
    assert is_parsed_only(tools) is expected
