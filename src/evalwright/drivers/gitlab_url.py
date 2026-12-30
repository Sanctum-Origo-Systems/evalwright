"""The URL grammar of SPEC.md#gitlab-driver: parse and normalize a merge request URL. No I/O."""

import re
from collections.abc import Iterable
from dataclasses import dataclass

# A path part doesn't start with "-", so the first "/-/" always ends the project.
_PART = r"(?!\.{1,2}/)[A-Za-z0-9_.][A-Za-z0-9_.-]*"
_URL = re.compile(
    r"https://(?P<host>[A-Za-z0-9_.-]+)"
    rf"/(?P<project>{_PART}(?:/{_PART})+)"
    r"/-/merge_requests/(?P<number>[1-9][0-9]{0,9})"
    r"(?P<rest>[/?#][!-~]*)?"  # printable ASCII: no space, control character or line break
)
_BRANCH = re.compile(r"[A-Za-z0-9_./-]{1,200}")


@dataclass(frozen=True)
class MergeRequestRef:
    """One merge request, and the branch to compare it with."""

    host: str  # lower case
    project: str  # with its groups, letter case kept
    number: int
    target: str | None  # None for the project's default branch

    @property
    def canonical(self) -> str:
        """The one spelling of this merge request's URL. ``parse`` gives an equal ref for it."""
        url = f"https://{self.host}/{self.project}/-/merge_requests/{self.number}"
        return url if self.target is None else f"{url}?target={self.target}"

    @property
    def remote(self) -> str:
        """The URL git reads the project from."""
        return f"ssh://git@{self.host}/{self.project}.git"

    @property
    def head_ref(self) -> str:
        """The full name of the ref that GitLab keeps for the head, for forks too."""
        return f"refs/merge-requests/{self.number}/head"


def parse(url: str, hosts: Iterable[str]) -> MergeRequestRef | None:
    """The merge request ``url`` names on one of ``hosts``, or None if the grammar refuses it."""
    match = _URL.fullmatch(url)
    if match is None:
        return None
    host = match["host"].lower()
    # Some non-ASCII letters have an ASCII lower case, such as the Kelvin sign.
    if not any(entry.isascii() and entry.lower() == host for entry in hosts):
        return None
    try:
        target = read_target(match["rest"] or "")
    except ValueError:
        return None
    return MergeRequestRef(host, match["project"], int(match["number"]), target)


def read_target(rest: str) -> str | None:
    """The branch that ``?target=`` names in ``rest``, which is what follows the number in a URL.

    Raises ``ValueError``, whose message holds nothing of ``rest``, for a name that isn't allowed
    and for more than one.
    """
    query = rest.partition("#")[0].partition("?")[2]
    fields = [field.partition("=") for field in query.split("&")]
    targets = [value for key, _, value in fields if key == "target"]
    if len(targets) > 1:
        raise ValueError("the URL has more than one target")
    if targets and _BRANCH.fullmatch(targets[0]) is None:
        raise ValueError("the target isn't a branch name that is allowed")
    return targets[0] if targets else None
