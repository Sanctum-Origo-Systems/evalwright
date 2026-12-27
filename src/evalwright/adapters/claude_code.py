"""The command a Claude Code run gets, and the hash of its policy (SPEC.md#claude-code-adapter)."""

import hashlib
import json
from pathlib import Path

from evalwright.adapters.base import RunSpec
from evalwright.adapters.claude_settings import is_parsed_only, render_settings

# Stand-ins for what differs from run to run, so the policy hash doesn't depend on it.
_ANY_TASK = Path("/TASK_DIR")
_ANY_HOME = Path("/EVALWRIGHT_HOME")
_ANY_TURN_CAP = "TURN_CAP"


def command(run: RunSpec, prompt_path: Path) -> list[str]:
    """The argument list for one run. The prompt is the text of ``prompt_path``, unchanged."""
    # Decoded from bytes: text mode would turn "\r\n" into "\n".
    prompt = prompt_path.read_bytes().decode("utf-8")
    flags = _flags(run.allowed_tools, str(run.turn_cap), run.mcp_config, run.task_dir)
    return ["claude", "-p", prompt, *flags]


def policy_hash(tools: tuple[str, ...], sandbox: bool) -> str:
    """The sha256 of the settings and flags that runs with these tools get.

    ``sandbox`` changes nothing for a parsed-only list: ``render_settings`` ignores it there.
    """
    settings = render_settings(_ANY_TASK, _ANY_HOME, tools, sandbox).decode()
    flags = _flags(tools, _ANY_TURN_CAP, _ANY_TASK / "run/mcp.json", _ANY_TASK)
    return hashlib.sha256(json.dumps([settings, flags]).encode()).hexdigest()


def _flags(tools: tuple[str, ...], turn_cap: str, mcp_config: Path, task_dir: Path) -> list[str]:
    """Every argument after the prompt. Never ``--bare``: it skips the hooks in the settings."""
    return [
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
        turn_cap,
        "--tools",
        _tools_value(tools),
        "--permission-mode",
        "dontAsk",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        str(mcp_config),
        "--settings",
        str(task_dir / "run/settings.json"),
    ]


def _tools_value(tools: tuple[str, ...]) -> str:
    """The tool names, comma-joined. All Bash entries become one ``Bash``, where the first was."""
    names: list[str] = []
    for tool in tools:
        if is_parsed_only((tool,)):
            names.append(tool)
        elif "Bash" not in names:
            names.append("Bash")
    return ",".join(names)
