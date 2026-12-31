"""The harness's environment: the allowlist of SPEC.md#claude-code-adapter."""

from collections.abc import Mapping
from pathlib import Path

_FROM_PARENT = ("PATH", "HOME", "LANG")
_ALWAYS_SET = {
    # A CLAUDE.md in the task's files is someone else's text, never instructions.
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    # Its notes about a diff would be out of reach of retention.
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
}
# What an endpoint's config may not name, compared in upper case.
_REFUSED_PREFIXES = (
    # Source host tokens and login folders.
    "GH_",
    "GITHUB_",
    "GITLAB_",
    "GLAB_",
    # The dynamic loader's: they load code into every process.
    "LD_",
    "DYLD_",
    # Git's own controls.
    "GIT_",
    # evalwright's own: they could hand another home to the hooks.
    "EVALWRIGHT_",
)
_REFUSED_NAMES = frozenset(
    {
        # Agents.
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "GPG_AGENT_INFO",
        # Interpreters and shells load code from these.
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PYTHONHOME",
        "NODE_OPTIONS",
        "BASH_ENV",
        "ENV",
        "PERL5OPT",
        "RUBYOPT",
        # Set by build_env() itself.
        *_FROM_PARENT,
        *_ALWAYS_SET,
        "TMPDIR",
        "CLAUDE_CODE_TMPDIR",
        "XDG_CACHE_HOME",
    }
)


def build_env(
    parent_env: Mapping[str, str],
    work_dir: Path,
    cache_dir: Path,
    endpoint_env: Mapping[str, str],
) -> dict[str, str]:
    """The harness's whole environment. Nothing else in ``parent_env`` is passed through.

    Raises ``ValueError`` when ``endpoint_env`` names a source host token, an agent, a variable
    that loads code, one of git's controls, one of evalwright's own or a variable set here. The
    message has the name and never the value. The caller creates ``<work_dir>/tmp``.
    """
    for name in endpoint_env:
        if _is_refused(name):
            raise ValueError(f"the endpoint's environment may not set {name}")
    env = {name: parent_env[name] for name in _FROM_PARENT if name in parent_env}
    env.update(endpoint_env)
    env.update(_ALWAYS_SET)
    env["TMPDIR"] = str(work_dir / "tmp")
    env["CLAUDE_CODE_TMPDIR"] = env["TMPDIR"]  # on macOS Claude Code uses /tmp, not TMPDIR
    env["XDG_CACHE_HOME"] = str(cache_dir)
    return env


def _is_refused(name: str) -> bool:
    upper = name.upper()
    return upper in _REFUSED_NAMES or upper.startswith(_REFUSED_PREFIXES)
