"""The source driver for GitLab merge requests of SPEC.md#gitlab-driver, with git over SSH."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from evalwright.core.clock import Clock
from evalwright.core.types import Check, FetchResult
from evalwright.drivers.base import Visibility
from evalwright.drivers.commands import Budget, CommandError, Commands
from evalwright.drivers.gitlab_url import MergeRequestRef, parse

_LOGIN = "source_login"
_PROBE = "source_probe"
_SECONDS = 30  # for a login, and for a probe
_MAX_LISTING = 1024 * 1024

_HOST = re.compile(r"[A-Za-z0-9_.-]+")
_SHA = re.compile(rb"([0-9a-f]{40}|[0-9a-f]{64})")
# git allows no space or control character in a ref name.
_BRANCH = re.compile(rb"ref: refs/heads/([^\x00-\x20\x7f]+)")

_MISSING = {
    "head": "no such merge request, or it was closed or merged over 14 days ago",
    "target": "no such target branch: name it with --target",
}


@dataclass(frozen=True)
class Revisions:
    """The two commits to compare. A later push changes neither."""

    head: str  # the head commit's SHA
    target: str  # the target branch's SHA
    branch: str  # the target branch's name, without refs/heads/


class MissingRef(Exception):
    """The project has no such ``head`` or ``target``."""

    def __init__(self, what: Literal["head", "target"]) -> None:
        super().__init__(what)
        self.what = what


def read_revisions(commands: Commands, ref: MergeRequestRef, budget: Budget) -> Revisions:
    """List the refs of the project once. Raises ``CommandError`` or ``MissingRef``.

    If both refs are missing, as in an empty repository, ``target`` is the one named.
    """
    target_ref = "HEAD" if ref.target is None else f"refs/heads/{ref.target}"
    listing = commands.git(
        ["ls-remote", "--symref", ref.remote, ref.head_ref, target_ref],
        budget,
        max_output=_MAX_LISTING,
    )
    target = _find(listing, _SHA, target_ref)
    branch = _find(listing, _BRANCH, "HEAD") if ref.target is None else ref.target
    if target is None or branch is None:
        raise MissingRef("target")
    head = _find(listing, _SHA, ref.head_ref)
    if head is None:
        raise MissingRef("head")
    return Revisions(head, target, branch)


def _find(listing: bytes, form: re.Pattern[bytes], name: str) -> str | None:
    """What ``form`` captures in the line of the ref ``name``, or None if there is no such line.

    git also lists refs that only end in ``name``, so the whole name is compared.
    """
    for line in listing.split(b"\n"):
        value, _, listed = line.partition(b"\t")
        match = form.fullmatch(value)
        if match is not None and listed == name.encode():
            try:
                return match[1].decode("utf-8")
            except UnicodeDecodeError:
                return None
    return None


class GitLabDriver:
    """Serves the merge requests on ``hosts``, which are compared whole, ignoring case."""

    def __init__(self, hosts: Sequence[str], commands: Commands, clock: Clock) -> None:
        # An entry of any other form can't be in a URL that ``parse`` accepts.
        self._hosts = frozenset(host.lower() for host in hosts if _HOST.fullmatch(host))
        self._commands = commands
        self._clock = clock

    def handles(self, url: str) -> bool:
        return parse(url, self._hosts) is not None

    def canonical(self, url: str) -> str:
        ref = parse(url, self._hosts)
        if ref is None:
            raise ValueError("the URL isn't one of a merge request on a host that is listed")
        return ref.canonical

    def check_login(self, host: str) -> Check:
        """Whether ``ssh`` can log in to ``host``. Starts nothing for a host that isn't listed."""
        name = host.lower()
        # Some non-ASCII letters have an ASCII lower case, such as the Kelvin sign.
        if not host.isascii() or name not in self._hosts:
            return Check(False, _LOGIN, "add the host to drivers.gitlab.hosts")
        try:
            self._commands.ssh_login(name, Budget(self._clock, _SECONDS))
        except CommandError:  # a timeout too: SPEC.md has one hint for every failed login
            hint = f"sign in to {name} again, then check with: ssh -T git@{name}"
            return Check(False, _LOGIN, hint)
        return Check(True, _LOGIN, "")

    def probe(self, url: str) -> Check:
        """Whether the head and the target of the merge request exist and can be read."""
        ref = parse(url, self._hosts)
        if ref is None:
            hint = "use the URL of a merge request on a host in drivers.gitlab.hosts"
            return Check(False, _PROBE, hint)
        try:
            read_revisions(self._commands, ref, Budget(self._clock, _SECONDS))
        except MissingRef as error:
            return Check(False, _PROBE, _MISSING[error.what])
        except CommandError as error:
            if error.kind == "timeout":
                return Check(False, _PROBE, f"the host didn't answer in {_SECONDS} s")
            hint = "the project can't be read: check the URL, and your access with git"
            return Check(False, _PROBE, hint)
        return Check(True, _PROBE, "")

    def visibility(self, url: str) -> Visibility:
        """Always ``unknown``: git can't tell."""
        return "unknown"

    def fetch(self, url: str, dest: Path) -> FetchResult:
        raise NotImplementedError("the GitLab driver can't fetch yet")
