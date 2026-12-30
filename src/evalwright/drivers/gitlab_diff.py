"""Reads the diff of two commits in a local bare repository, as SPEC.md#gitlab-driver says.

A diff is complete or refused, never cut. git lists the files apart from the patch, so that a
file that one of the two leaves out is found here.
"""

from dataclasses import dataclass
from pathlib import Path

from evalwright.core.patch import PatchError, parse_patch
from evalwright.drivers.base import refuse
from evalwright.drivers.commands import Budget, CommandError, Commands

_OPTIONS = ("--no-ext-diff", "--no-textconv", "--no-color", "--find-renames")
# git takes a file over this size for binary and leaves its text out. Its default is 512 MiB.
# No file reaches this one: a text that git can't compare must be an error, not a binary file.
_BIG_FILE = "1024g"
_MAX_FILES = 1000
_MAX_PATCH = 5 * 1024 * 1024
# Room for 1,000 renames between the longest paths that Linux opens, 4,096 bytes each.
_MAX_LISTING = 10 * 1024 * 1024

_EMPTY = (
    "nothing changes against the target branch: name another one with ?target=<branch> in the URL"
)
_TOO_MANY_FILES = "over 1,000 changed files: is the target branch right?"
_TOO_MANY_BYTES = "over 5 MiB of changes: is the target branch right?"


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

    The memory that git takes isn't limited here: the place for that is ``Budget``.
    """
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


def _git_diff(
    commands: Commands, repo: Path, args: list[str], budget: Budget, max_output: int, hint: str
) -> bytes:
    """The output of ``git diff``. More than ``max_output`` bytes are refused with ``hint``."""
    command = ["-c", f"core.bigFileThreshold={_BIG_FILE}", "diff", *args]
    try:
        return commands.git(command, budget, repo=repo, max_output=max_output)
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
            refuse("snapshot_unsafe", "a file name can't be used here")
        if status != b"D":
            changed.append(names[-1])
    return tuple(sorted(changed))
