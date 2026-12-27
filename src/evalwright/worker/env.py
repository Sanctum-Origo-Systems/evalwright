"""The harness's environment: the allowlist of SPEC.md#claude-code-adapter."""

from collections.abc import Mapping
from pathlib import Path

_FROM_PARENT = ("PATH", "HOME", "LANG")
_BLOCKED = frozenset({"SSH_AUTH_SOCK", "GH_TOKEN", "GITHUB_TOKEN", "GITLAB_TOKEN"})


def build_env(
    parent_env: Mapping[str, str],
    work_dir: Path,
    cache_dir: Path,
    endpoint_env: Mapping[str, str],
) -> dict[str, str]:
    """The harness's whole environment. Nothing else in ``parent_env`` is passed through.

    ``endpoint_env`` can't bring in a source host token or the SSH agent, and can't move the
    temporary or cache folder. The caller creates ``<work_dir>/tmp``.
    """
    env = {name: parent_env[name] for name in _FROM_PARENT if name in parent_env}
    env.update((name, value) for name, value in endpoint_env.items() if name not in _BLOCKED)
    # Last, so an endpoint variable of the same name doesn't win.
    env["TMPDIR"] = str(work_dir / "tmp")
    env["XDG_CACHE_HOME"] = str(cache_dir)
    return env
