"""The Claude Code command and policy hash (SPEC.md#claude-code-adapter). Nothing runs claude."""

import inspect
import json
import re
from importlib import resources
from pathlib import Path

import pytest

from evalwright.adapters import claude_settings
from evalwright.adapters.base import RunSpec
from evalwright.adapters.claude_code import command, policy_hash
from evalwright.adapters.claude_settings import render_settings

TASK = Path("/srv/evalwright/tasks/t-0001")
HOME = Path("/srv/evalwright")
PARSED_ONLY = ("Read", "Glob", "Grep", "Write", "Edit")
WITH_BASH = (*PARSED_ONLY, "Bash(ls)", "Bash(cat:*)")


def _run(tools: tuple[str, ...] = PARSED_ONLY) -> RunSpec:
    return RunSpec(
        task_dir=TASK,
        prompt="Not the text of the prompt file.",
        turn_cap=30,
        allowed_tools=tools,
        endpoint_env={},
        mcp_config=TASK / "run/mcp.json",
        sandbox=False,
        evidence_dir=HOME / "evidence/t-0001",
    )


def _prompt_file(tmp_path: Path, content: bytes = b"Review the diff.") -> Path:
    path = tmp_path / "prompt.md"
    path.write_bytes(content)
    return path


def _tools_value(argv: list[str]) -> str:
    return argv[argv.index("--tools") + 1]


def test_a_parsed_only_command_is_exactly_this_list(tmp_path):
    argv = command(_run(), _prompt_file(tmp_path))
    assert argv == [
        "claude",
        "-p",
        "Review the diff.",
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
        "30",
        "--tools",
        "Read,Glob,Grep,Write,Edit",
        "--permission-mode",
        "dontAsk",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        "/srv/evalwright/tasks/t-0001/run/mcp.json",
        "--settings",
        "/srv/evalwright/tasks/t-0001/run/settings.json",
    ]
    assert "--bare" not in argv
    assert not any("Bash" in arg for arg in argv)


@pytest.mark.parametrize(
    "text",
    [
        "Line one\n\n\"double\" and 'single' quotes\n",
        "Windows line ends\r\nstay as they are\r\n",
        "Prüfe die Änderung: 変更を確認 ✅",
    ],
    ids=["newlines-and-quotes", "crlf", "non-ascii"],
)
def test_the_prompt_is_the_text_of_the_file_unchanged(tmp_path, text):
    argv = command(_run(), _prompt_file(tmp_path, text.encode("utf-8")))
    assert argv[argv.index("-p") + 1] == text


def test_bash_rules_become_one_bash_tool_and_stay_in_the_allow_list(tmp_path):
    argv = command(_run(WITH_BASH), _prompt_file(tmp_path))
    assert _tools_value(argv) == "Read,Glob,Grep,Write,Edit,Bash"
    allow = json.loads(render_settings(TASK, HOME, WITH_BASH, False))["permissions"]["allow"]
    assert {"Bash(ls)", "Bash(cat:*)"} <= set(allow)


def test_a_bare_bash_entry_is_collapsed_with_the_rules(tmp_path):
    argv = command(_run(("Bash(ls)", "Read", "Bash")), _prompt_file(tmp_path))
    assert _tools_value(argv) == "Bash,Read"


def test_the_policy_hash_is_a_stable_sha256_of_the_tools_and_the_sandbox_only():
    assert re.fullmatch(r"[0-9a-f]{64}", policy_hash(WITH_BASH, True))
    assert policy_hash(WITH_BASH, True) == policy_hash(WITH_BASH, True)
    assert list(inspect.signature(policy_hash).parameters) == ["tools", "sandbox"]


def test_the_policy_hash_does_not_change_with_the_task_folder():
    before = policy_hash(WITH_BASH, True)
    first = render_settings(TASK, HOME, WITH_BASH, True)
    second = render_settings(HOME / "tasks/t-0002", HOME, WITH_BASH, True)
    assert first != second
    assert policy_hash(WITH_BASH, True) == before


def test_the_sandbox_changes_the_policy_hash_only_with_bash():
    assert policy_hash(WITH_BASH, True) != policy_hash(WITH_BASH, False)
    assert policy_hash(PARSED_ONLY, True) == policy_hash(PARSED_ONLY, False)


@pytest.mark.parametrize(
    ("tools", "other"),
    [
        # The settings are the same for both: a Read rule covers Glob. Only `--tools` differs.
        (("Read",), ("Read", "Glob")),
        # `--tools` is `Bash` for both. Only the settings differ.
        (("Bash(ls)",), ("Bash(cat:*)",)),
    ],
    ids=["flags-differ", "settings-differ"],
)
def test_the_policy_hash_changes_with_the_tool_list(tools, other):
    assert policy_hash(tools, False) != policy_hash(other, False)


def test_the_policy_hash_changes_with_a_deny_entry_of_the_template(tmp_path, monkeypatch):
    before = policy_hash(PARSED_ONLY, False)
    template = resources.files("evalwright.adapters").joinpath("claude_settings.json.tmpl")
    text = template.read_text(encoding="utf-8")
    assert text.count('"Bash(wget:*)"') == 1
    patched = tmp_path / "claude_settings.json.tmpl"
    patched.write_text(text.replace('"Bash(wget:*)"', '"Bash(rsync:*)"'), encoding="utf-8")
    # An absolute path replaces the package folder it's joined to.
    monkeypatch.setattr(claude_settings, "_TEMPLATE", str(patched))
    assert policy_hash(PARSED_ONLY, False) != before
