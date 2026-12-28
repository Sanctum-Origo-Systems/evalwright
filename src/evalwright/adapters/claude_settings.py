"""The settings file a Claude Code run gets (SPEC.md#claude-code-adapter).

The template ``claude_settings.json.tmpl`` is itself valid JSON. It's parsed before the paths are
filled in, so nothing in a path can break the JSON or change its structure.
"""

import json
from functools import cache
from importlib import resources
from pathlib import Path
from string import Template

_TEMPLATE = "claude_settings.json.tmpl"

# Claude Code matches path rules only for Read and Edit. A Read rule also covers Glob and Grep,
# and an Edit rule also covers Write; a path rule naming any of those three never matches.
_COVERED_TOOLS = {"Read": ("Read", "Glob", "Grep"), "Edit": ("Write", "Edit")}


@cache
def _template(name: str) -> str:
    """The template's text, read once: an update must not change the policy of a running process."""
    return resources.files("evalwright.adapters").joinpath(name).read_text(encoding="utf-8")


def is_parsed_only(tools: tuple[str, ...]) -> bool:
    """Whether a class with these tools runs no command: it has no ``Bash`` entry at all."""
    return not any(tool == "Bash" or tool.startswith("Bash(") for tool in tools)


def needs_sandbox(tools: tuple[str, ...]) -> bool:
    """``RunSpec.sandbox`` for a class with these tools: whether it lists any ``Bash`` entry."""
    # Only commands that run no code may do without it, and no class has such a list yet.
    return not is_parsed_only(tools)


def render_settings(task_dir: Path, home: Path, tools: tuple[str, ...], sandbox: bool) -> bytes:
    """The settings file as JSON, the same bytes for the same arguments.

    ``home`` is the evalwright home, not the user's. A bare ``Bash`` in ``tools`` gets no allow
    rule, since it would allow every command: only ``Bash(...)`` entries are allowed.
    """
    for path in (task_dir, home):
        if not path.is_absolute():
            raise ValueError(f"not an absolute path: {path}")

    settings = json.loads(_template(_TEMPLATE))
    permissions = settings["permissions"]
    allow = [rule for rule in permissions["allow"] if _applies(rule, tools)]
    paths = {"task_dir": str(task_dir), "home": str(home)}
    permissions["allow"] = [Template(rule).substitute(paths) for rule in allow]
    permissions["allow"] += [tool for tool in tools if tool.startswith("Bash(")]
    permissions["deny"] = [Template(rule).substitute(paths) for rule in permissions["deny"]]
    if not sandbox or is_parsed_only(tools):
        del settings["sandbox"]
    return (json.dumps(settings, indent=2) + "\n").encode()


def _applies(rule: str, tools: tuple[str, ...]) -> bool:
    """Whether a template allow rule covers a tool the class names, or is for evalwright's MCP."""
    if rule.startswith("mcp__"):
        return True
    return any(tool in tools for tool in _COVERED_TOOLS[rule.partition("(")[0]])
