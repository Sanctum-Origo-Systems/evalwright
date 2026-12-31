"""The source driver for GitLab merge requests of SPEC.md#gitlab-driver, with git over SSH."""

import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from evalwright.core.clock import Clock
from evalwright.core.types import Check, FetchResult
from evalwright.drivers.base import Visibility, refuse
from evalwright.drivers.commands import Budget, CommandError, Commands
from evalwright.drivers.gitlab_diff import read_diff
from evalwright.drivers.gitlab_repos import fetch_files, read_history, scratch
from evalwright.drivers.gitlab_url import parse
from evalwright.drivers.snapshot import write_snapshot
from evalwright.worker.folders import SOURCE_FOLDER

_LOGIN = "source_login"
_PROBE = "source_probe"
_FETCH = "fetch_source"
_SECONDS = 30  # for a login, and for a probe
_FETCH_SECONDS = 300
_MAX_LISTING = 1024 * 1024
_MAX_SCRATCH = 1 << 30  # bytes on disk for both repositories
_MAX_BRANCH = 255  # bytes

_HOST = re.compile(r"[A-Za-z0-9_.-]+")
_SHA = re.compile(rb"([0-9a-f]{40}|[0-9a-f]{64})")
_BRANCH = re.compile(rb"ref: refs/heads/(.+)", re.DOTALL)
_NOT_IN_A_REF = re.compile(rb"[\x00-\x20\x7f]")  # git allows none of these in a name
# C0, DEL and C1, and what changes the direction of the text around it.
_HIDDEN = re.compile("[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")

_NOT_HANDLED = "use the URL of a merge request on a host in drivers.gitlab.hosts"
BAD_BRANCH = "the name of the target branch can't be used here"


class ChangeRef(Protocol):
    """One merge or pull request, as ``MergeRequestRef`` describes it."""

    @property
    def canonical(self) -> str: ...

    @property
    def remote(self) -> str: ...

    @property
    def head_ref(self) -> str: ...

    @property
    def target(self) -> str | None: ...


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


class UnusableBranch(MissingRef):
    """The project has a target branch, but its name can't be used here."""

    def __init__(self) -> None:
        super().__init__("target")


def read_revisions(commands: Commands, ref: ChangeRef, budget: Budget) -> Revisions:
    """List the refs of the project once. Raises ``CommandError`` or ``MissingRef``.

    If both refs are missing, as in an empty repository, ``target`` is the one named. A default
    branch whose name isn't UTF-8, or isn't one that git allows, is an ``UnusableBranch``.
    """
    target_ref = "HEAD" if ref.target is None else f"refs/heads/{ref.target}"
    listing = commands.git(
        ["ls-remote", "--symref", ref.remote, ref.head_ref, target_ref],
        budget,
        max_output=_MAX_LISTING,
    )
    target = _find(listing, _SHA, target_ref)
    branch = _find(listing, _BRANCH, "HEAD") if ref.target is None else ref.target.encode()
    if target is None or branch is None:
        raise MissingRef("target")
    head = _find(listing, _SHA, ref.head_ref)
    if head is None:
        raise MissingRef("head")
    return Revisions(head.decode("ascii"), target.decode("ascii"), _branch_name(branch))


def _branch_name(name: bytes) -> str:
    if _NOT_IN_A_REF.search(name) is not None:
        raise UnusableBranch
    try:
        return name.decode("utf-8")
    except UnicodeDecodeError:
        raise UnusableBranch from None


def _find(listing: bytes, form: re.Pattern[bytes], name: str) -> bytes | None:
    """What ``form`` captures in the line of the ref ``name``, or None if there is no such line.

    git also lists refs that only end in ``name``, so the whole name is compared.
    """
    for line in listing.split(b"\n"):
        value, _, listed = line.rpartition(b"\t")
        match = form.fullmatch(value)
        if match is not None and listed == name.encode():
            return match[1]
    return None


def _missing_hint(error: MissingRef) -> str:
    if error.what == "head":
        return "no such merge request, or it was closed or merged over 14 days ago"
    return "no such target branch: name it with ?target=<branch> in the URL"


def fetch_failure(error: CommandError, unreadable: str) -> tuple[str, str]:
    """The check and the hint for a command that failed during a fetch.

    ``unreadable`` is the hint if no limit was passed: then git couldn't read the source.
    """
    match error.kind:
        case "timeout":
            return "fetch_timeout", f"the fetch took over {_FETCH_SECONDS} s: try again"
        case "folder":
            return "fetch_too_large", "the repository is over 1 GiB"
        case "memory":
            return "fetch_too_large", "git needs too much memory for this repository"
    return _FETCH, unreadable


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
            return Check(False, _PROBE, _NOT_HANDLED)
        try:
            read_revisions(self._commands, ref, Budget(self._clock, _SECONDS))
        except MissingRef as error:
            return Check(False, _PROBE, _missing_hint(error))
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
        """Write the merge request into the folder ``dest``, as ``fetch_change`` says.

        Raises ``PREFLIGHT_FAILED``, or ``OSError`` if something can't be written or removed.
        """
        ref = parse(url, self._hosts)
        if ref is None:
            refuse(_FETCH, _NOT_HANDLED)
        try:
            return fetch_change(self._commands, self._clock, ref, dest)
        except UnusableBranch:
            refuse(_FETCH, BAD_BRANCH)
        except MissingRef as error:
            refuse(_FETCH, _missing_hint(error))
        except CommandError as error:
            login = f"check your login with: ssh -T git@{ref.host}"
            name = "if git uses another host name there, set it in ~/.ssh/config"
            refuse(*fetch_failure(error, f"git couldn't read the merge request: {login}; {name}"))


def fetch_change(commands: Commands, clock: Clock, ref: ChangeRef, dest: Path) -> FetchResult:
    """Write a merge or pull request into the folder ``dest``, all of it from one head commit.

    The folder above ``dest`` is the task's. It holds the scratch repositories meanwhile.
    ``meta.json`` is written last: without it, what is there is incomplete.

    Raises ``MissingRef``, ``CommandError``, ``PREFLIGHT_FAILED`` for what was read but is refused,
    or ``OSError`` if something can't be written or removed.
    """
    task_dir = dest.parent
    result = FetchResult(dest / "meta.json", dest / "diff.patch", dest / "files")
    budget = Budget(clock, _FETCH_SECONDS, folder=task_dir / SOURCE_FOLDER, max_bytes=_MAX_SCRATCH)
    with scratch(task_dir, commands, budget) as repos:
        revisions = read_revisions(commands, ref, budget)
        head, branch = revisions.head, revisions.branch
        if len(branch.encode("utf-8")) > _MAX_BRANCH or _HIDDEN.search(branch):
            raise UnusableBranch
        history = read_history(commands, ref.remote, revisions, repos.commits, budget)
        fetch_files(commands, ref.remote, history.base, head, repos.files, budget)
        diff = read_diff(commands, repos.files, history.base, head, budget)
        write_snapshot(commands, repos.files, head, result.files, budget)
    meta = {
        "schema": "meta.v1",
        "source": ref.canonical,
        "title": "",  # git doesn't have it
        "body": history.messages,
        "base": branch,
        "head": head,
        "changed": list(diff.changed),
    }
    _write_new(result.diff, diff.patch)
    text = json.dumps(meta, ensure_ascii=False, indent=2) + "\n"
    _write_new(result.meta, text.encode("utf-8"))
    return result


def _write_new(path: Path, content: bytes) -> None:
    """Write a file that only the owner can read. Raises if anything has its name, even a link."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with open(os.open(path, flags, 0o600), "wb") as file:
        file.write(content)
