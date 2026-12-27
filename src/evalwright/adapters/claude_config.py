"""Prepares a Claude Code run: its files, command and environment (SPEC.md#claude-code-adapter).

It only combines ``render_settings``, ``command`` and ``build_env``, which hold the policy that
the policy hash and the self-test vouch for. A second copy here could differ from what was tested,
so no rule, flag or variable name belongs in this module.
"""

import contextlib
import os
from collections.abc import Mapping
from pathlib import Path

from evalwright.adapters.base import RunSpec
from evalwright.adapters.claude_code import command
from evalwright.adapters.claude_settings import render_settings
from evalwright.worker.env import build_env

# The prompt is one command-line argument, and Linux refuses a single one over 128 KiB.
MAX_PROMPT_BYTES = 100_000


def write_run_files(run: RunSpec, home: Path) -> None:
    """Write ``run/settings.json`` and ``run/prompt.md``. The caller creates ``run/``.

    ``run/mcp.json`` is the daemon's and isn't touched. Raises ``ValueError``, before writing
    anything, for a prompt that can't be passed as an argument. The message never has the prompt.
    """
    prompt = _checked_prompt(run.prompt)
    settings = render_settings(run.task_dir, home, run.allowed_tools, run.sandbox)
    _replace(run.task_dir / "run/settings.json", settings)
    _replace(_prompt_path(run), prompt)


def launch_command(run: RunSpec) -> list[str]:
    """The argument list that starts the run. ``write_run_files`` must have run first."""
    pgid_path = run.task_dir / "run/harness.pgid"
    return ["evalwright", "launch", str(pgid_path), "--", *command(run, _prompt_path(run))]


def launch_env(run: RunSpec, home: Path, parent_env: Mapping[str, str]) -> dict[str, str]:
    """The run's whole environment. ``home`` is the evalwright home, not the user's."""
    return build_env(parent_env, run.task_dir / "work", home / "cache", run.endpoint_env)


def _prompt_path(run: RunSpec) -> Path:
    return run.task_dir / "run/prompt.md"


def _checked_prompt(prompt: str) -> bytes:
    if not prompt:
        raise ValueError("the prompt is empty")
    if prompt.startswith("-"):
        raise ValueError("the prompt starts with '-', so it could be read as an option")
    data = prompt.encode("utf-8")
    if len(data) > MAX_PROMPT_BYTES:
        raise ValueError(f"the prompt is {len(data)} bytes, over the limit of {MAX_PROMPT_BYTES}")
    return data


def _replace(path: Path, data: bytes) -> None:
    """Unlink what is there first, so a planted link is removed and never written through."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with open(os.open(path, flags, 0o600), "wb") as file:
        file.write(data)
