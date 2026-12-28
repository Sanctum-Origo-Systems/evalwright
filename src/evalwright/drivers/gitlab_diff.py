"""Reads the diff of two commits in a local bare repository, as SPEC.md#gitlab-driver says.

A diff is complete or refused, never cut. git lists the files apart from the patch, so that a
file that one of the two leaves out is found here.

``git diff`` holds every changed file in memory before it prints the first, and loads a changed
text as a whole. So the two trees are listed and measured before it starts.
"""

import hashlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from evalwright.core.patch import PatchError, parse_patch
from evalwright.drivers.base import refuse
from evalwright.drivers.commands import Budget, CommandError, Commands

_OPTIONS = ("--no-ext-diff", "--no-textconv", "--no-color", "--find-renames")
_MAX_FILES = 1000
_MAX_PATCH = 5 * 1024 * 1024
# Room for 1,000 renames between the longest paths that Linux opens, 4,096 bytes each.
_MAX_LISTING = 10 * 1024 * 1024

# Limits on what `git diff` is started with. A snapshot takes 50,000 files with paths of 4,096
# bytes, so a base with more entries, or a longer listing, has over 1,000 changed files.
_MAX_ENTRIES = 51_000
_MAX_TREE_LISTING = 256 * 1024 * 1024
_MAX_CHANGED = 64 * 1024 * 1024
_CHUNK = 1024 * 1024

_EMPTY = (
    "the merge request changes nothing against its target branch: name another one with --target"
)
_TOO_MANY_FILES = "over 1,000 changed files: is the target branch right?"
_TOO_MANY_BYTES = "over 5 MiB of changes: is the target branch right?"
_TOO_LARGE_FILES = "over 64 MiB of changed files: is the target branch right?"
_UNSAFE_NAME = "a file name can't be used here"


@dataclass(frozen=True)
class Diff:
    """Everything that changed between two commits."""

    patch: bytes  # what goes into diff.patch
    changed: tuple[str, ...]  # the sorted new path of every changed file that isn't deleted


def read_diff(commands: Commands, repo: Path, base: str, head: str, budget: Budget) -> Diff:
    """Compare the commits ``base`` and ``head`` of the bare repository ``repo``.

    Raises ``PREFLIGHT_FAILED`` with the check ``diff_empty``, ``diff_too_large`` or
    ``snapshot_unsafe``, a ``CommandError``, or a ``RuntimeError`` if the patch and the list of
    files don't agree. None of them names a path.
    """
    _check_size(commands, repo, base, head, budget)
    args = [*_OPTIONS, base, head]
    listing = _git_diff(
        commands, repo, ["--name-status", "-z", *args], budget, _MAX_LISTING, _TOO_MANY_FILES
    )
    changed = _changed(listing)
    patch = _git_diff(commands, repo, args, budget, _MAX_PATCH, _TOO_MANY_BYTES)
    try:
        shown = sorted(file.new_path for file in parse_patch(patch) if file.new_path is not None)
    except PatchError:
        raise RuntimeError("the patch of git can't be read") from None
    if tuple(shown) != changed:
        raise RuntimeError("the patch of git doesn't have the files that git lists")
    return Diff(patch, changed)


def _check_size(commands: Commands, repo: Path, base: str, head: str, budget: Budget) -> None:
    """Refuse two commits that ``git diff`` could need too much memory for."""
    old = _entries(commands, repo, base, budget)
    new = _entries(commands, repo, head, budget)
    changed = (old - new) + (new - old)
    if sum(size * count for (_, size), count in changed.items()) > _MAX_CHANGED:
        refuse("diff_too_large", _TOO_LARGE_FILES)


def _entries(
    commands: Commands, repo: Path, commit: str, budget: Budget
) -> Counter[tuple[bytes, int]]:
    """The digest and the size of every entry of the commit. Stops at the first limit.

    Only digests are kept, as the paths can be long. A path that is listed twice is refused: git
    compares entries of one name by their order, so it can load them even if both commits have the
    same ones. Nothing else checks that a tree has a name only once.
    """
    entries: Counter[tuple[bytes, int]] = Counter()
    paths: set[bytes] = set()
    count = length = 0
    rest = b""
    with commands.git_stream(["ls-tree", "-r", "-z", "-l", commit], budget, repo=repo) as stream:
        while chunk := stream.read(_CHUNK):
            length += len(chunk)
            *records, rest = (rest + chunk).split(b"\0")
            count += len(records)
            # The rest is the start of a single record.
            if count > _MAX_ENTRIES or length > _MAX_TREE_LISTING or len(rest) > _MAX_LISTING:
                refuse("diff_too_large", _TOO_MANY_FILES)
            for record in records:
                # <mode> <type> <ID> <size>\t<path>. The size of a submodule is "-". That of a
                # missing file is no number either: git fails on it, but only if it changed.
                size = record.split(maxsplit=4)[3]
                key = (hashlib.sha256(record).digest(), int(size) if size.isdigit() else 0)
                entries[key] += 1
                paths.add(hashlib.sha256(record.partition(b"\t")[2]).digest())
            if len(paths) != count:
                refuse("snapshot_unsafe", _UNSAFE_NAME)
    return entries


def _git_diff(
    commands: Commands, repo: Path, args: list[str], budget: Budget, max_output: int, hint: str
) -> bytes:
    """The output of ``git diff``. More than ``max_output`` bytes are refused with ``hint``."""
    try:
        return commands.git(["diff", *args], budget, repo=repo, max_output=max_output)
    except CommandError as error:
        if error.kind != "output":
            raise
    refuse("diff_too_large", hint)


def _changed(listing: bytes) -> tuple[str, ...]:
    """The sorted new paths in the output of ``git diff --name-status -z``, or a refusal.

    Each file is ``<status>\\0<path>\\0``, and a rename ``R<percent>\\0<old path>\\0<new path>\\0``.
    """
    files: list[tuple[bytes, list[bytes]]] = []
    fields = iter(listing.split(b"\0")[:-1])
    for status in fields:
        files.append((status, [next(fields) for _ in range(2 if status[:1] == b"R" else 1)]))
    if not files:
        refuse("diff_empty", _EMPTY)
    if len(files) > _MAX_FILES:
        refuse("diff_too_large", _TOO_MANY_FILES)
    changed: list[str] = []
    for status, paths in files:
        try:
            names = [path.decode("utf-8") for path in paths]
        except UnicodeDecodeError:
            refuse("snapshot_unsafe", _UNSAFE_NAME)
        if status != b"D":
            changed.append(names[-1])
    return tuple(sorted(changed))
