"""Reads the diff of two commits in a local bare repository, as SPEC.md#gitlab-driver says.

A diff is complete or refused, never cut. git lists the files apart from the patch, so that a
file that one of the two leaves out is found here.

``git diff`` holds every changed file in memory before it prints the first, and loads a changed
text as a whole. So the two trees are listed and measured before it starts, and git says which
files it would compare.
"""

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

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
# In odd trees git loads a file that it takes for a folder, changed or not, even to list what
# changed. A snapshot doesn't take a file of this size either.
_MAX_FILE = 1024 * 1024 * 1024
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
    """Refuse two commits that ``git diff`` could need too much memory for.

    git lists what it would compare, as the two trees alone don't tell: if they aren't sorted, it
    takes files that both commits have for deleted and added. Without renames it loads no file for
    this list.
    """
    sizes = _entries(commands, repo, base, budget) | _entries(commands, repo, head, budget)
    # Of the options on renames, the last one counts.
    args = ["diff", "--raw", "--no-abbrev", "-z", *_OPTIONS, "--no-renames", base, head]
    total = 0
    with commands.git_stream(args, budget, repo=repo) as stream:
        fields = _fields(stream)
        # :<old mode> <new mode> <old ID> <new ID> <status>\0<path>\0. They are told apart by
        # position, as a path can start with a colon too.
        for record, _path in zip(fields, fields, strict=False):
            old, new = record.split()[2:4]
            # An ID that isn't listed with a size is all zeros, a submodule or a folder.
            total += sizes.get(old, 0) + sizes.get(new, 0)
            if total > _MAX_CHANGED:
                refuse("diff_too_large", _TOO_LARGE_FILES)


def _fields(stream: BinaryIO) -> Iterator[bytes]:
    """The fields of ``stream``. Each ends with a NUL."""
    rest = b""
    while chunk := stream.read(_CHUNK):
        *fields, rest = (rest + chunk).split(b"\0")
        yield from fields


def _entries(commands: Commands, repo: Path, commit: str, budget: Budget) -> dict[bytes, int]:
    """The size of every file of the commit, by its ID. Stops at the first limit.

    Only digests of the paths are kept, as they can be long. A path that is listed twice is
    refused: nothing else checks that a tree has a name only once.
    """
    sizes: dict[bytes, int] = {}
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
                # <mode> <type> <ID> <size>\t<path>. A submodule stores nothing, as its ID can be
                # that of a file, whose size must stay. The size of a missing file is no number:
                # git fails on it, but only if it changed.
                _, kind, file_id, size = record.split(maxsplit=4)[:4]
                if kind != b"commit" and size.isdigit():
                    sizes[file_id] = int(size)
                    if sizes[file_id] > _MAX_FILE:
                        refuse("diff_too_large", _TOO_LARGE_FILES)
                paths.add(hashlib.sha256(record.partition(b"\t")[2]).digest())
            if len(paths) != count:
                refuse("snapshot_unsafe", _UNSAFE_NAME)
    return sizes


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
