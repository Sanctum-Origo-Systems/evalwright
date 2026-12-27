"""Checking an attempt's evidence folder in place: step 3 of ``finalize()`` in SPEC.md#finalize.

It only reads. Every access goes through an open folder descriptor and follows no symlink, so
nothing outside the folder is opened, even if an entry is swapped during the check.
"""

import hashlib
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from evalwright.worker.folders import EvidenceEntry


@dataclass(frozen=True)
class EvidenceCheck:
    """What ``verify_evidence`` found.

    ``observed`` has every regular file that could be read, sorted by path, whether or not it
    was listed. Its hashes and sizes come from disk.
    """

    passed: bool
    observed: tuple[EvidenceEntry, ...]


def verify_evidence(folder: Path, listed: Sequence[EvidenceEntry]) -> EvidenceCheck:
    """Check that ``listed`` names exactly the regular files under ``folder``, as they are now.

    It also fails if the list is empty, if something can't be read, or if the folder holds
    anything but regular files and folders, listed or not. A path listed twice fails too. What
    is wrong with the folder never raises.
    """
    observed: list[EvidenceEntry] = []
    try:
        clean = _observe_folder(folder, None, "", observed)
    except OSError:
        clean = False
    observed.sort(key=_by_path)
    # An observed path is built from the names found on disk. So a listed path that is absolute,
    # has a "..", goes through a symlink or isn't a regular file equals none of them.
    passed = clean and len(listed) > 0 and sorted(listed, key=_by_path) == observed
    return EvidenceCheck(passed=passed, observed=tuple(observed))


def _by_path(entry: EvidenceEntry) -> str:
    return entry.path


def _observe_folder(
    name: Path | str, parent: int | None, prefix: str, observed: list[EvidenceEntry]
) -> bool:
    """Add the regular files under a folder. False if it holds anything unsafe or unreadable."""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        with os.scandir(fd) as found:
            entries = list(found)
        # A list, not a generator: a bad entry must not stop the others from being observed.
        return all([_observe_entry(entry, fd, prefix, observed) for entry in entries])
    finally:
        os.close(fd)


def _observe_entry(
    entry: os.DirEntry[str], parent: int, prefix: str, observed: list[EvidenceEntry]
) -> bool:
    path = prefix + entry.name
    try:
        if entry.is_dir(follow_symlinks=False):
            return _observe_folder(entry.name, parent, f"{path}/", observed)
        if not entry.is_file(follow_symlinks=False):
            return False
        return _observe_file(entry.name, parent, path, observed)
    except (OSError, RecursionError):  # RecursionError: nested too deeply
        return False


def _observe_file(name: str, parent: int, path: str, observed: list[EvidenceEntry]) -> bool:
    def opener(file: str, flags: int) -> int:
        # O_NONBLOCK: if a fifo has replaced the file, opening it would wait for a writer.
        return os.open(file, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)

    with open(name, "rb", opener=opener) as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            return False
        digest = hashlib.file_digest(file, "sha256").hexdigest()
        size = file.tell()  # the bytes that were hashed, even if the file is still growing
    observed.append(EvidenceEntry(path=path, sha256=digest, bytes=size))
    return True
