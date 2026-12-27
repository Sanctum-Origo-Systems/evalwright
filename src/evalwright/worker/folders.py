"""The attempt's evidence folder: the runner's steps 1 and 3 of SPEC.md#finalize.

``stage_evidence`` and ``seal_evidence`` are separate calls, so the graders (step 2) can run
between them. The harness can write to ``artifacts/``, so nothing in there is trusted: every
access goes through an open folder descriptor and never follows a symlink.
"""

import errno
import hashlib
import os
import shutil
import stat
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

# What opening an entry that isn't a plain readable file fails with.
_UNSAFE_ERRNOS = frozenset(
    {
        errno.ELOOP,  # a symlink, refused by O_NOFOLLOW
        errno.ENXIO,  # a socket on Linux
        errno.EOPNOTSUPP,  # a socket on macOS
        errno.EACCES,  # any type, with its read permission taken away
    }
)


@dataclass(frozen=True)
class EvidenceEntry:
    """One file of the ``evidence`` list in SPEC.md#workerfinish."""

    path: str  # relative to the evidence folder
    sha256: str
    bytes: int


@dataclass(frozen=True)
class StagedEvidence:
    """What ``stage_evidence`` found.

    ``unsafe`` names the class outputs that exist but aren't safe regular files. They were not
    copied. If there are any, the caller must fail the output check ``artifact_unsafe``.
    """

    unsafe: tuple[str, ...]


def stage_evidence(
    task_dir: Path,
    evidence_dir: Path,
    runner_files: Mapping[str, bytes],
    class_outputs: Sequence[str],
) -> StagedEvidence:
    """Make ``evidence_dir`` with the runner's files and the class outputs in ``artifacts/``.

    The runner's files are then copied to ``artifacts/`` for reading, replacing what is there.
    A class output that doesn't exist is left out. Names are plain file names, each used once,
    or it's a ``ValueError`` and nothing is made.

    Raises ``FileExistsError`` when ``evidence_dir`` exists, and ``OSError`` when the task folder
    or ``artifacts/`` is not a real folder, or when something in ``artifacts/`` can't be replaced
    (a folder with a runner file's name). The runner's files stay in ``evidence_dir`` then.
    """
    _check_names([*runner_files, *class_outputs])
    evidence_dir.mkdir(mode=0o700)
    unsafe = []
    with _open_folder(evidence_dir) as evidence:
        for name, data in runner_files.items():
            _write_new(evidence, name, data)
        with _open_artifacts(task_dir) as artifacts:
            for name in class_outputs:
                if not _copy_if_safe(artifacts, evidence, name):
                    unsafe.append(name)
            for name, data in runner_files.items():
                _replace(artifacts, name, data)
    return StagedEvidence(unsafe=tuple(unsafe))


def add_runner_file(task_dir: Path, evidence_dir: Path, name: str, data: bytes) -> None:
    """Add a later runner file (``grades.json``) to the evidence, then copy it to ``artifacts/``.

    Raises as ``stage_evidence`` does, but ``FileExistsError`` when the evidence has the file.
    """
    _check_names([name])
    with _open_folder(evidence_dir) as evidence:
        _write_new(evidence, name, data)
    with _open_artifacts(task_dir) as artifacts:
        _replace(artifacts, name, data)


def seal_evidence(evidence_dir: Path) -> list[EvidenceEntry]:
    """Sync the evidence to disk, files before folders, and list every regular file by path."""
    entries = []
    folders = [evidence_dir]
    for path in sorted(evidence_dir.rglob("*")):
        if path.is_dir(follow_symlinks=False):
            folders.append(path)
        elif path.is_file(follow_symlinks=False):
            entries.append(_seal_file(path, path.relative_to(evidence_dir).as_posix()))
    for folder in reversed(folders):  # a subfolder before the folder that holds it
        with _open_folder(folder) as fd:
            os.fsync(fd)
    return entries


def _check_names(names: Iterable[str]) -> None:
    """Refuse a name that could reach outside its folder, or that would be written twice."""
    seen = set()
    for name in names:
        if name in ("", ".", "..") or "/" in name:
            raise ValueError(f"not a plain file name: {name!r}")
        if name in seen:
            raise ValueError(f"evidence file named twice: {name!r}")
        seen.add(name)


@contextmanager
def _open_folder(path: Path | str, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _open_artifacts(task_dir: Path) -> Iterator[int]:
    with _open_folder(task_dir) as task, _open_folder("artifacts", task) as artifacts:
        yield artifacts


def _copy_if_safe(source: int, target: int, name: str) -> bool:
    """Copy a regular file between two open folders. False if it's there but isn't safe."""
    try:
        # O_NONBLOCK: opening a fifo that has no writer would wait for one.
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source)
    except FileNotFoundError:
        return True
    except OSError as error:
        if error.errno in _UNSAFE_ERRNOS:
            return False
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        with open(fd, "rb", closefd=False) as reader, _create(target, name) as writer:
            shutil.copyfileobj(reader, writer)
    finally:
        os.close(fd)
    return True


def _replace(folder: int, name: str, data: bytes) -> None:
    """Unlink what is there first, so a planted link is removed and never written through."""
    with suppress(FileNotFoundError):
        os.unlink(name, dir_fd=folder)
    _write_new(folder, name, data)


def _write_new(folder: int, name: str, data: bytes) -> None:
    with _create(folder, name) as file:
        file.write(data)


def _create(folder: int, name: str) -> BinaryIO:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    return open(os.open(name, flags, 0o600, dir_fd=folder), "wb")


def _seal_file(path: Path, relative: str) -> EvidenceEntry:
    with open(path, "rb") as file:
        os.fsync(file.fileno())
        digest = hashlib.file_digest(file, "sha256").hexdigest()
        size = os.fstat(file.fileno()).st_size
    return EvidenceEntry(path=relative, sha256=digest, bytes=size)
