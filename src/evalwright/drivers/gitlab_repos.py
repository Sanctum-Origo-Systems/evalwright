"""The two scratch repositories of one fetch, as SPEC.md#gitlab-driver describes them.

``commits`` gets the history without files, for the merge base and the messages. ``files`` gets
only the two commits that are compared: in ``commits``, git would take the files for present and
bring none.
"""

import codecs
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from evalwright.drivers.base import refuse
from evalwright.drivers.commands import Budget, CommandError, Commands
from evalwright.worker.folders import SOURCE_FOLDER, remove_source_folders

if TYPE_CHECKING:  # the driver itself is to import this module
    from evalwright.drivers.gitlab import Revisions

_MAX_MESSAGES = 20_000  # characters
_MAX_SHA_LINE = 100
_CHUNK = 1 << 16

_NO_MERGE_BASE = (
    "no shared commit with the target branch: name the right one with ?target=<branch> in the URL"
)


@dataclass(frozen=True)
class Scratch:
    """Two bare repositories."""

    commits: Path
    files: Path


@dataclass(frozen=True)
class History:
    """What the commits tell without their files."""

    base: str  # the merge base's SHA
    messages: str  # of the commits that only the head has, oldest first


@contextmanager
def scratch(task_dir: Path, commands: Commands, budget: Budget) -> Iterator[Scratch]:
    """Make both repositories, new and empty, and remove them when the block ends.

    What an earlier fetch left is removed first. Raises ``CommandError``, or ``OSError`` if
    something can't be made or removed. A removal that fails after another error is left to the
    next fetch.
    """
    remove_source_folders(task_dir)
    folder = task_dir / SOURCE_FOLDER
    folder.mkdir(mode=0o700)
    try:
        repos = Scratch(folder / "commits", folder / "files")
        for repo in (repos.commits, repos.files):
            repo.mkdir(mode=0o700)
            # Run inside it, without its path: a git that outlives the daemon can't write to a
            # later folder of the same name.
            args = ["init", "--quiet", "--bare", "--template="]
            commands.git(args, budget, repo=repo, max_output=0)
        yield repos
    except BaseException:
        with suppress(OSError):
            remove_source_folders(task_dir)
        raise
    remove_source_folders(task_dir)


def read_history(
    commands: Commands, remote: str, revisions: "Revisions", repo: Path, budget: Budget
) -> History:
    """Fetch the commits of both revisions into ``repo``, without files, and read them.

    Raises ``CommandError``, or ``PREFLIGHT_FAILED`` with the check ``no_merge_base``.
    """
    target, head = revisions.target, revisions.head
    _fetch(commands, "--filter=tree:0", remote, (target, head), repo, budget)
    return History(
        _merge_base(commands, target, head, repo, budget),
        _messages(commands, target, head, repo, budget),
    )


def fetch_files(
    commands: Commands, remote: str, base: str, head: str, repo: Path, budget: Budget
) -> None:
    """Fetch the commits ``base`` and ``head`` with all their files, and no other commit."""
    _fetch(commands, "--depth=1", remote, (base, head), repo, budget)


def _fetch(
    commands: Commands, what: str, remote: str, shas: tuple[str, str], repo: Path, budget: Budget
) -> None:
    """Fetch by SHA, never by ref: a push since the refs were listed changes nothing."""
    options = ["--quiet", "--no-write-fetch-head", "--no-tags", what]
    commands.git(["fetch", *options, remote, *shas], budget, repo=repo, max_output=0)


def _merge_base(commands: Commands, target: str, head: str, repo: Path, budget: Budget) -> str:
    # The order counts: after merges both ways, the other one can give another commit.
    args = ["merge-base", target, head]
    try:
        output = commands.git(args, budget, repo=repo, max_output=_MAX_SHA_LINE)
    except CommandError as error:
        if error.exit_code != 1:  # git exits with 1 only if there is none
            raise
    else:
        return output.decode("ascii").splitlines()[0]
    refuse("no_merge_base", _NO_MERGE_BASE)


def _messages(commands: Commands, target: str, head: str, repo: Path, budget: Budget) -> str:
    """The messages of the commits that the head has and the target hasn't, oldest first."""
    args = ["log", "-z", "--reverse", "--topo-order", "--format=%B", f"{target}..{head}"]
    with commands.git_stream(args, budget, repo=repo) as stream:
        return _join(stream)


def _join(stream: BinaryIO) -> str:
    """Join messages that each end with a NUL, with one blank line between two of them.

    The line breaks at the end of a message are dropped, and a message without any text too.
    Reads no more than it needs for ``_MAX_MESSAGES`` characters, and never keeps much more: one
    message alone can be larger than the memory.
    """
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    text = ""
    breaks = ""  # what comes before the next text, if there is any
    while len(text) < _MAX_MESSAGES and (chunk := stream.read1(_CHUNK)):
        for n, part in enumerate(decoder.decode(chunk).split("\0")):
            if n > 0:  # a message has ended
                breaks = "\n\n" if text else ""
            body = part.rstrip("\r\n")
            if body:
                text += breaks + body
                breaks = part[len(body) :]
            else:
                breaks = (breaks + part)[:_MAX_MESSAGES]
    return text[:_MAX_MESSAGES]
