"""The source driver for public GitHub pull requests of SPEC.md#github-driver, without any login.

git reads them over HTTPS. What follows once the URL is known is the same as for GitLab, so
``gitlab.py`` has that part.
"""

import re
from dataclasses import dataclass
from pathlib import Path

from evalwright.core.clock import Clock
from evalwright.core.types import Check, FetchResult
from evalwright.drivers.base import Visibility, refuse
from evalwright.drivers.commands import Budget, CommandError, Commands
from evalwright.drivers.gitlab import (
    BAD_BRANCH,
    MissingRef,
    UnusableBranch,
    fetch_change,
    fetch_failure,
    read_revisions,
)
from evalwright.drivers.gitlab_url import read_target

_HOST = "github.com"

_LOGIN = "source_login"
_PROBE = "source_probe"
_FETCH = "fetch_source"
# ``task.add`` needs both, and the CLI waits 30 s for it.
_PROBE_SECONDS = 20
_VISIBILITY_SECONDS = 5
_MAX_BRANCHES = 16 * 1024 * 1024  # bytes of the list of all branches

_URL = re.compile(
    r"https://(?i:github\.com)"
    r"/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]{0,38})"
    r"/(?P<repo>[A-Za-z0-9_.-]{1,100})"
    r"/pull/(?P<number>[1-9][0-9]{0,9})"
    r"(?P<rest>[/?#][!-~]*)?",  # printable ASCII: no space, control character or line break
    re.ASCII,  # or a dotless i would count as an "i" in the host
)

_NOT_HANDLED = "use the URL of a pull request on github.com"
_UNREADABLE = (
    "no public repository there: it may be private or misspelled, or github.com can't be reached"
)


@dataclass(frozen=True)
class PullRequestRef:
    """One pull request, and the branch to compare it with."""

    owner: str  # lower case, and so is the repository
    repo: str
    number: int
    target: str | None  # None for the repository's default branch

    @property
    def canonical(self) -> str:
        """The one spelling of this pull request's URL. ``parse`` gives an equal ref for it."""
        url = f"https://{_HOST}/{self.owner}/{self.repo}/pull/{self.number}"
        return url if self.target is None else f"{url}?target={self.target}"

    @property
    def remote(self) -> str:
        """The URL git reads the repository from."""
        return f"https://{_HOST}/{self.owner}/{self.repo}.git"

    @property
    def head_ref(self) -> str:
        """The full name of the ref that GitHub keeps for the head, for forks too."""
        return f"refs/pull/{self.number}/head"


def parse(url: str) -> PullRequestRef | None:
    """The pull request ``url`` names, or None if the grammar refuses it. Does no I/O."""
    match = _URL.fullmatch(url)
    if match is None:
        return None
    owner, repo = match["owner"].lower(), match["repo"].lower()
    if repo in (".", "..") or repo.endswith(".git"):
        return None
    try:
        target = read_target(match["rest"] or "")
    except ValueError:
        return None
    return PullRequestRef(owner, repo, int(match["number"]), target)


def _missing_hint(error: MissingRef) -> str:
    if error.what == "head":
        return "no such pull request"
    return "no such target branch: name it with ?target=<branch> in the URL"


class GitHubDriver:
    """Serves the pull requests of public repositories on github.com.

    ``commands`` must have the transport ``https``: that git can read a repository without a login
    is the proof that it's public.
    """

    def __init__(self, commands: Commands, clock: Clock) -> None:
        self._commands = commands
        self._clock = clock

    def handles(self, url: str) -> bool:
        return parse(url) is not None

    def canonical(self, url: str) -> str:
        ref = parse(url)
        if ref is None:
            raise ValueError("the URL isn't one of a pull request on github.com")
        return ref.canonical

    def check_login(self, host: str) -> Check:
        """Passes for github.com, without a call: there is no login."""
        if host.lower() != _HOST:
            return Check(False, _LOGIN, "only github.com is read without a login")
        return Check(True, _LOGIN, "")

    def probe(self, url: str) -> Check:
        """Whether the head and the target of the pull request exist and can be read."""
        ref = parse(url)
        if ref is None:
            return Check(False, _PROBE, _NOT_HANDLED)
        try:
            read_revisions(self._commands, ref, Budget(self._clock, _PROBE_SECONDS))
        except MissingRef as error:
            return Check(False, _PROBE, _missing_hint(error))
        except CommandError as error:
            if error.kind == "timeout":
                return Check(False, _PROBE, f"{_HOST} didn't answer in {_PROBE_SECONDS} s")
            return Check(False, _PROBE, _UNREADABLE)
        return Check(True, _PROBE, "")

    def visibility(self, url: str) -> Visibility:
        """``public`` if git can list the branches, else ``unknown``: a failure proves nothing."""
        ref = parse(url)
        if ref is None:
            return "unknown"
        budget = Budget(self._clock, _VISIBILITY_SECONDS)
        args = ["ls-remote", "--heads", ref.remote]
        try:
            self._commands.git(args, budget, max_output=_MAX_BRANCHES)
        except CommandError:
            return "unknown"
        return "public"

    def fetch(self, url: str, dest: Path) -> FetchResult:
        """Write the pull request into the folder ``dest``, as ``fetch_change`` says.

        Raises ``PREFLIGHT_FAILED``, or ``OSError`` if something can't be written or removed.
        """
        ref = parse(url)
        if ref is None:
            refuse(_FETCH, _NOT_HANDLED)
        try:
            return fetch_change(self._commands, self._clock, ref, dest)
        except UnusableBranch:
            refuse(_FETCH, BAD_BRANCH)
        except MissingRef as error:
            refuse(_FETCH, _missing_hint(error))
        except CommandError as error:
            refuse(*fetch_failure(error, _UNREADABLE))
