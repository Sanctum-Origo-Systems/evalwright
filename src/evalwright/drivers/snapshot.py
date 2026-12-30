"""Writes the tree of a commit as plain files and folders, as SPEC.md#source-drivers says.

Whoever wrote the repository chose its names, its links and what they lead to. So the whole
listing is checked before anything is written, and every file and folder is made relative to an
open folder, without following a link. Names stay the bytes that git stores.
"""

import contextlib
import errno
import os
import tempfile
import unicodedata
from collections.abc import Iterator, Set
from itertools import groupby
from pathlib import Path
from typing import BinaryIO, Literal, NamedTuple, NoReturn

from evalwright.drivers.base import refuse
from evalwright.drivers.commands import Budget, CommandError, Commands

_SUBMODULE = b"160000"
_FILES = (b"100644", b"100755", b"120000")  # a symlink is written as a file too

# Linux opens no longer path. Without a limit, a few packed bytes of names could fill the memory.
_MAX_PATH = 4096
# What is written must be removable, and `empty_work_folder` goes one call deeper for each folder.
_MAX_PARTS = 200
_CHUNK = 1 << 16
_FOLDER = os.O_RDONLY | os.O_DIRECTORY

GIT_FOLDER_HINT = "the change holds a git repository made of ordinary files"
_GIT_NAMES = frozenset({".git", "head", "commondir", "objects", "refs"})  # as fold_name has them
_IGNORED_BY_HFS = dict.fromkeys(
    [*range(0x200C, 0x2010), *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF]
)


def fold_name(name: str) -> str:
    """``name`` without letter case, Unicode form and the characters that an HFS+ disk ignores."""
    decomposed = unicodedata.normalize("NFD", name.translate(_IGNORED_BY_HFS))
    return unicodedata.normalize("NFD", decomposed.casefold())


def find_repository(names: Set[str]) -> Literal["entry", "folder"] | None:
    """What git could take for a repository in a folder that holds ``names``, all of them folded.

    It is an ``entry`` named ``.git``, or the ``folder`` itself. The kind of an entry doesn't
    matter. With a ``commondir``, git reads ``objects``, ``refs`` and ``config`` from elsewhere.
    """
    if ".git" in names:
        return "entry"
    if "head" in names and ("commondir" in names or {"objects", "refs"} <= names):
        return "folder"
    return None


class _Entry(NamedTuple):
    mode: bytes
    object_id: bytes
    size: int
    path: bytes

    @property
    def folder(self) -> bytes:
        return self.path.rpartition(b"/")[0]

    @property
    def name(self) -> bytes:
        return self.path.rpartition(b"/")[2]


def write_snapshot(
    commands: Commands,
    repo: Path,
    commit: str,
    dest: Path,
    budget: Budget,
    *,
    max_files: int = 250_000,
    max_bytes: int = 1 << 30,
) -> None:
    """Write the tree of ``commit``, from the bare repository ``repo``, under the new ``dest``.

    Raises ``PREFLIGHT_FAILED`` with the check ``snapshot_too_large`` or ``snapshot_unsafe``, a
    ``CommandError``, an ``OSError``, or a ``ValueError`` if git contradicts itself. None of them
    names a path. What is already written stays.
    """
    try:
        entries = _read_listing(commands, repo, commit, budget, max_files, max_bytes)
        _write_entries(commands, repo, entries, dest, budget)
    except OSError as error:
        del error.filename  # it may come from the repository, and would be in the text
        raise


# The listing


def _read_listing(
    commands: Commands, repo: Path, commit: str, budget: Budget, max_files: int, max_bytes: int
) -> list[_Entry]:
    """Every entry of the commit, all of them checked. Stops at the first that is refused.

    git lists no folders, and a few shared trees can ask for millions. So they are counted too,
    apart from the files: each entry adds the folders that it doesn't share with the one before.
    """
    entries: list[_Entry] = []
    total = folders = 0
    before: list[bytes] = []
    git_names: dict[str, set[str]] = {}
    with commands.git_stream(["ls-tree", "-r", "-z", "-l", commit], budget, repo=repo) as stream:
        for record in _records(stream):
            entry = _parse(record)
            entries.append(entry)
            total += entry.size
            parents = entry.path.split(b"/")[:-1]
            shared = len(os.path.commonprefix([before, parents]))
            folders += len(parents) - shared
            before = parents
            _refuse_repository(entry.path, shared, git_names)
            if len(entries) > max_files or folders > max_files or total > max_bytes:
                refuse("snapshot_too_large", "the repository has over 250,000 files or 1 GiB")
    return entries


def _refuse_repository(path: bytes, shared: int, git_names: dict[str, set[str]]) -> None:
    """Refuse ``path`` if a repository is complete with it.

    ``git_names`` holds the names seen so far that can make one, by folder. The first ``shared``
    parts of the path have been seen. Folders are folded too: two spellings may be one on a disk.
    """
    names = fold_name(path.decode("utf-8")).split("/")
    for depth in range(shared, len(names)):
        if names[depth] not in _GIT_NAMES:
            continue
        held = git_names.setdefault("".join(f"{name}/" for name in names[:depth]), set())
        held.add(names[depth])
        found = find_repository(held)
        if found == "entry":
            _refuse_unsafe()
        if found == "folder":
            refuse("snapshot_unsafe", GIT_FOLDER_HINT)


def _records(stream: BinaryIO) -> Iterator[bytes]:
    """The parts of the stream that end with a NUL. Never waits for more than the next one."""
    rest = b""
    while chunk := stream.read1(_CHUNK):
        *records, rest = (rest + chunk).split(b"\0")
        yield from records
        if len(rest) > _CHUNK:
            raise _too_long()
    if rest:
        raise ValueError("the listing of git was cut short")


def _parse(record: bytes) -> _Entry:
    """Read ``<mode> <type> <ID> <size>\\t<path>``, or refuse the entry."""
    fields, _, path = record.partition(b"\t")
    mode, _, object_id, size = fields.split()
    if mode != _SUBMODULE and mode not in _FILES:
        _refuse_unsafe()
    if len(path) > _MAX_PATH or path.count(b"/") >= _MAX_PARTS:
        raise _too_long()
    try:
        path.decode("utf-8")
    except UnicodeDecodeError:
        _refuse_unsafe()
    # An absolute path has an empty part too.
    if any(part in (b"", b".", b"..") for part in path.split(b"/")):
        _refuse_unsafe()
    # A submodule has no size. The size of a file that is missing isn't a number: a ValueError.
    return _Entry(mode, object_id, 0 if mode == _SUBMODULE else int(size), path)


def _too_long() -> OSError:
    return OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG))


def _refuse_unsafe() -> NoReturn:
    refuse("snapshot_unsafe", "a file name in the repository can't be used here")


# The files


def _write_entries(
    commands: Commands, repo: Path, entries: list[_Entry], dest: Path, budget: Budget
) -> None:
    with tempfile.TemporaryFile(dir=repo) as ids:
        ids.writelines(entry.object_id + b"\n" for entry in entries if entry.mode != _SUBMODULE)
        ids.seek(0)  # git reads on from where this file stands
        with (
            _new_folder(dest) as root,
            commands.git_stream(["cat-file", "--batch"], budget, repo=repo, stdin=ids) as stream,
        ):
            for path, group in groupby(entries, key=lambda entry: entry.folder):
                # Folders alone can take long, and git may have ended by now.
                if (exceeded := budget.exceeded()) is not None:
                    raise CommandError(exceeded)
                with _folder_under(root, path) as folder:
                    for entry in group:
                        if entry.mode == _SUBMODULE:
                            os.close(_make_folder(folder, entry.name))
                        else:
                            _write_file(folder, entry, stream)
            # Reading up to the end also tells whether git failed.
            _expect(stream, b"")


def _write_file(folder: int, entry: _Entry, stream: BinaryIO) -> None:
    """Write the next answer of ``git cat-file``, which must be the one for ``entry``."""
    _expect(stream, b"%s blob %d\n" % (entry.object_id, entry.size))
    try:
        file = _create(folder, entry.name)
    except FileExistsError:  # another path that is the same one on this disk
        _refuse_unsafe()
    with file:
        left = entry.size
        while left:
            chunk = stream.read(min(left, _CHUNK))
            if not chunk:
                raise ValueError("an answer of git was cut short")
            file.write(chunk)
            left -= len(chunk)
    _expect(stream, b"\n")


def _expect(stream: BinaryIO, expected: bytes) -> None:
    """Read ``expected``, or the end of the stream if it's empty."""
    if stream.read(len(expected) or 1) != expected:
        raise ValueError("an answer of git doesn't match its listing")


@contextlib.contextmanager
def _new_folder(path: Path) -> Iterator[int]:
    """Make the folder ``path`` and open it. Raises if anything has that name, a link included."""
    parent = os.open(path.parent, _FOLDER)
    try:
        os.mkdir(path.name, 0o700, dir_fd=parent)
        folder = os.open(path.name, _FOLDER | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        yield folder
    finally:
        os.close(folder)


@contextlib.contextmanager
def _folder_under(root: int, path: bytes) -> Iterator[int]:
    """Open the folder ``path`` under ``root``, one part at a time. Makes what is missing."""
    folder = os.dup(root)
    try:
        for name in path.split(b"/") if path else ():
            inner = _make_folder(folder, name)
            os.close(folder)
            folder = inner
        yield folder
    finally:
        os.close(folder)


def _make_folder(parent: int, name: bytes) -> int:
    """Open the folder ``name``, which is made first if it doesn't exist."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(name, 0o700, dir_fd=parent)
    try:
        return os.open(name, _FOLDER | os.O_NOFOLLOW, dir_fd=parent)
    except NotADirectoryError:  # a file has this name
        _refuse_unsafe()


def _create(folder: int, name: bytes) -> BinaryIO:
    """Create a file that nothing has the name of yet."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    return open(os.open(name, flags, 0o600, dir_fd=folder), "wb")
