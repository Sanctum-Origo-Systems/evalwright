"""The folders of one attempt: the task folder it runs in, and its evidence folder.

Preflight calls ``empty_work_folder`` before it fetches the source. A driver that needs
repositories for that calls ``remove_source_folders`` before and after. Before the harness starts,
``remove_run_files``, ``prepare_harness_folders`` and ``write_run_file`` make the task folder
ready. ``read_work_file`` reads what preflight fetched, before the harness can change it, and
``list_snapshot`` names the files of the snapshot.
``snapshot_scope`` records what is in the task folder.

After it has exited come the runner's steps 1 and 3 of SPEC.md#finalize. ``stage_evidence`` and
``seal_evidence`` are separate calls, so the graders (step 2) can run between them.
``read_class_output`` is for a check of an output's content before it is staged.

``hash_artifacts`` is for the gate that follows: a signed decision covers the class outputs.

The harness can write to ``artifacts/`` and ``work/``, and a retry uses the same task folder. So
nothing in there is trusted: every access goes through an open folder descriptor and never
follows a symlink.
"""

import errno
import hashlib
import io
import itertools
import os
import shutil
import stat
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import BinaryIO

# What opening an entry that isn't a plain readable file fails with.
_UNSAFE_ERRNOS = frozenset(
    {
        errno.ELOOP,  # a symlink, refused by O_NOFOLLOW
        errno.ENXIO,  # a socket on Linux
        errno.EOPNOTSUPP,  # a socket on macOS
        errno.EACCES,  # any type, with its read permission taken away
        errno.ENOTDIR,  # anything but a real folder, where a folder is asked for
    }
)

# The limits on class outputs in SPEC.md#finalize.
MAX_OUTPUTS = 8
MAX_OUTPUT_BYTES = 1 << 20
MAX_OUTPUTS_BYTES = 4 << 20

RUNNER_FILES = frozenset(
    {"scores.json", "trajectory.jsonl", "run.json", "grades.json", "scope.json"}
)
"""The evidence files the runner makes itself. Every other one is a class output."""

SOURCE_FOLDER = "source.git"
"""The folder in the task folder where a source driver keeps its repositories during a fetch."""


@dataclass(frozen=True)
class EvidenceEntry:
    """One file of the ``evidence`` list in SPEC.md#workerfinish."""

    path: str  # relative to the evidence folder
    sha256: str
    bytes: int


@dataclass(frozen=True)
class StagedEvidence:
    """What ``stage_evidence`` found.

    ``unsafe`` names the class outputs that exist but aren't safe regular files within the size
    limits. No part of them is in the evidence. If there are any, the caller must fail the output
    check ``artifact_unsafe``.
    """

    unsafe: tuple[str, ...]


class UnsafeOutputError(Exception):
    """A class output isn't a safe regular file within the limits. The message is its name."""


def remove_run_files(task_dir: Path, names: Iterable[str]) -> None:
    """Delete the files in ``run/`` with these names, if they are there.

    Raises ``OSError`` if one can't be deleted, or if ``run/`` is not a real folder.
    """
    with _open_run(task_dir) as run:
        for name in names:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=run)


def write_run_file(task_dir: Path, name: str, data: bytes) -> None:
    """Write a file in ``run/`` that only the owner can read, replacing what is there."""
    with _open_run(task_dir) as run:
        _replace(run, name, data)


def empty_work_folder(task_dir: Path) -> None:
    """Remove everything in ``work/``, a symlink as itself, or make ``work/`` if it's missing.

    Raises ``OSError`` if that can't be done, or if the task folder or ``work/`` is not a real
    folder, and ``RecursionError`` if ``work/`` is nested too deeply.
    """
    with _open_folder(task_dir) as task:
        with suppress(FileExistsError):
            os.mkdir("work", 0o700, dir_fd=task)
        if not stat.S_ISDIR(_mode(task, "work")):
            raise NotADirectoryError(errno.ENOTDIR, "not a real folder", "work")
        _empty_folder(task, "work")


def remove_source_folders(task_dir: Path) -> None:
    """Remove every ``source*.git`` of the task folder, a symlink as itself.

    A ``git`` that outlived the daemon may still write in ``source.git``. It works in its own
    folder, so ``source.git`` is renamed first: the writer never reaches a new one of that name.
    What it writes meanwhile can make a removal fail, so that is tried twice.

    Raises ``OSError`` if that can't be done, or if the task folder is not a real folder.
    """
    with _open_folder(task_dir) as task:
        _move_source_folder(task)
        try:
            _remove_source_entries(task)
        except OSError:
            _remove_source_entries(task)


def prepare_harness_folders(task_dir: Path) -> None:
    """Make ``artifacts/`` a real and empty folder, and ``work/tmp`` a real one.

    An earlier attempt may have left anything in ``artifacts/``. All of it is removed, a symlink
    as itself. Nothing else in ``work/`` changes, nor does what a real ``work/tmp`` holds.

    Raises ``OSError`` if that can't be done, or if the task folder or ``work/`` is not a real
    folder, and ``RecursionError`` if ``artifacts/`` is nested too deeply.
    """
    with _open_folder(task_dir) as task:
        _make_folder(task, "artifacts")
        _empty_folder(task, "artifacts")
        with _open_folder("work", task) as work:
            _make_folder(work, "tmp")


def read_work_file(task_dir: Path, name: str) -> bytes:
    """Read one file directly in ``work/``. It has no size limit: a driver wrote it.

    Raises ``ValueError`` if the name isn't a plain file name. Raises ``OSError`` if the file is
    missing or isn't a regular file that can be read, or if the task folder or ``work/`` is not a
    real folder.
    """
    _check_names([name])
    with (
        _open_folder(task_dir) as task,
        _open_folder("work", task) as work,
        _open_regular_file(work, name) as file,
    ):
        return file.read()


def list_snapshot(task_dir: Path) -> frozenset[str]:
    """The path of every ordinary file in ``work/files/``, relative to that folder.

    A link isn't one and is never followed. What is in a folder that can't be read is left out.
    Raises ``OSError`` if the task folder or ``work/`` is not a real folder.
    """
    paths: list[str] = []
    with _open_folder(task_dir) as task, _open_folder("work", task) as work:
        _add_files("files", work, "", paths)
    return frozenset(paths)


def snapshot_scope(task_dir: Path) -> dict[str, str]:
    """Every entry of the task folder except ``run/``, by path, as ``scope.v1`` writes them.

    See SPEC.md#graders. A file that can't be read is ``other``, and a folder that can't be read
    is listed without what is in it.
    """
    entries: dict[str, str] = {}
    with _open_folder(task_dir) as task:
        _add_entries(task, "", entries)
    return entries


def stage_evidence(
    task_dir: Path | None,
    evidence_dir: Path,
    runner_files: Mapping[str, bytes],
    class_outputs: Sequence[str],
) -> StagedEvidence:
    """Make ``evidence_dir`` with the runner's files and the class outputs in ``artifacts/``.

    The runner's files are then copied to ``artifacts/`` for reading, replacing what is there.
    A class output that doesn't exist is left out. One over ``MAX_OUTPUT_BYTES`` is unsafe, and so
    is one that would bring those staged before it over ``MAX_OUTPUTS_BYTES``. The runner's files
    have no limit.

    Names are plain file names, each used once, and at most ``MAX_OUTPUTS`` are class outputs, or
    it's a ``ValueError`` and nothing is made.

    With ``task_dir`` None, for a harness that was never started, the evidence is only the
    runner's files, and no task folder is read or written.

    Raises ``FileExistsError`` when ``evidence_dir`` exists, and ``OSError`` when the task folder
    or ``artifacts/`` is not a real folder, or when something in ``artifacts/`` can't be replaced
    (a folder with a runner file's name). The runner's files stay in ``evidence_dir`` then.
    """
    _check_names([*runner_files, *class_outputs])
    if len(class_outputs) > MAX_OUTPUTS:
        raise ValueError(f"more than {MAX_OUTPUTS} class outputs: {len(class_outputs)}")
    evidence_dir.mkdir(mode=0o700)
    unsafe = []
    left = MAX_OUTPUTS_BYTES
    with _open_folder(evidence_dir) as evidence:
        for name, data in runner_files.items():
            _write_new(evidence, name, data)
        if task_dir is None:
            return StagedEvidence(unsafe=())
        with _open_artifacts(task_dir) as artifacts:
            for name in class_outputs:
                try:
                    left -= _copy_output(artifacts, evidence, name, min(left, MAX_OUTPUT_BYTES))
                except UnsafeOutputError:
                    unsafe.append(name)
            for name, data in runner_files.items():
                _replace(artifacts, name, data)
    return StagedEvidence(unsafe=tuple(unsafe))


def read_class_output(task_dir: Path, name: str) -> bytes | None:
    """Read one class output from ``artifacts/``, or None if there is no such file.

    Raises ``UnsafeOutputError`` if it isn't a safe regular file of at most ``MAX_OUTPUT_BYTES``,
    or if ``artifacts/`` is not a real folder. Raises ``ValueError`` if the name isn't a plain file
    name, and ``OSError`` if the task folder is not a real folder.
    """
    _check_names([name])
    with _open_folder(task_dir) as task:
        try:
            with (
                _open_folder("artifacts", task) as artifacts,
                _open_output(artifacts, name, MAX_OUTPUT_BYTES) as reader,
            ):
                if reader is None:
                    return None
                data = io.BytesIO()
                shutil.copyfileobj(reader, data)
                return data.getvalue()
        except FileNotFoundError:  # there is no artifacts/
            return None
        except OSError as error:
            if error.errno in _UNSAFE_ERRNOS:
                raise UnsafeOutputError(name) from None
            raise


def add_runner_file(task_dir: Path | None, evidence_dir: Path, name: str, data: bytes) -> None:
    """Add a later runner file, like ``run.json``, to the evidence, then copy it to ``artifacts/``.

    ``task_dir`` is the one ``stage_evidence`` got. Raises as ``stage_evidence`` does, but
    ``FileExistsError`` when the evidence has the file.
    """
    _check_names([name])
    with _open_folder(evidence_dir) as evidence:
        _write_new(evidence, name, data)
    if task_dir is None:
        return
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


def hash_artifacts(task_dir: Path, names: Iterable[str]) -> dict[str, str]:
    """The sha256, in lower-case hex, of each named file in ``artifacts/``.

    A file that doesn't exist is left out, so without ``artifacts/`` or the task folder the result
    is empty. Other files in ``artifacts/`` are ignored.

    Raises ``ValueError``, before anything is opened, if a name isn't a plain file name. Raises
    ``OSError`` if one is there but isn't a regular file that can be read, or if the task folder
    or ``artifacts/`` is not a real folder.
    """
    names = list(dict.fromkeys(names))  # asking for a file twice is harmless here
    _check_names(names)
    hashes = {}
    with suppress(FileNotFoundError), _open_artifacts(task_dir) as artifacts:
        for name in names:
            with suppress(FileNotFoundError):
                hashes[name] = _hash_regular_file(artifacts, name)
    return hashes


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


@contextmanager
def _open_run(task_dir: Path) -> Iterator[int]:
    """Open ``run/``, which is made first if it doesn't exist."""
    with _open_folder(task_dir) as task:
        with suppress(FileExistsError):
            os.mkdir("run", 0o700, dir_fd=task)
        with _open_folder("run", task) as run:
            yield run


def _mode(folder: int, name: str) -> int:
    return os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode


def _make_folder(parent: int, name: str) -> None:
    """Make a folder, unless there is a real one. Anything else with its name is removed."""
    with suppress(FileNotFoundError):
        if stat.S_ISDIR(_mode(parent, name)):
            return
        os.unlink(name, dir_fd=parent)
    os.mkdir(name, 0o700, dir_fd=parent)


def _empty_folder(parent: int, name: str) -> None:
    """Give a folder mode 0700, which removing what is in it may need, and then remove that."""
    os.chmod(name, 0o700, dir_fd=parent, follow_symlinks=False)
    with _open_folder(name, parent) as folder:
        for entry in os.listdir(folder):
            _remove(folder, entry)


def _remove(parent: int, name: str) -> None:
    """Remove a folder with all that is in it, or anything else as itself."""
    if stat.S_ISDIR(_mode(parent, name)):
        _empty_folder(parent, name)
        os.rmdir(name, dir_fd=parent)
    else:
        os.unlink(name, dir_fd=parent)


def _move_source_folder(task: int) -> None:
    """Rename ``source.git``, if there is one, to the first free ``source-<n>.git``."""
    names = set(os.listdir(task))
    if SOURCE_FOLDER in names:
        free = next(name for n in itertools.count(1) if (name := f"source-{n}.git") not in names)
        os.rename(SOURCE_FOLDER, free, src_dir_fd=task, dst_dir_fd=task)


def _remove_source_entries(task: int) -> None:
    for name in os.listdir(task):
        if fnmatchcase(name, "source*.git"):
            _remove(task, name)


def _add_files(name: str, parent: int, prefix: str, paths: list[str]) -> None:
    """Add the files in the folder ``name``, each with ``prefix`` before its path in there."""
    # Only names and types: a snapshot may have 250,000 files.
    with suppress(OSError), _open_folder(name, parent) as folder, os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                _add_files(entry.name, folder, f"{prefix}{entry.name}/", paths)
            elif entry.is_file(follow_symlinks=False):
                paths.append(prefix + entry.name)


def _add_entries(folder: int, prefix: str, entries: dict[str, str]) -> None:
    for name in sorted(os.listdir(folder)):
        path = prefix + name
        mode = _mode(folder, name)
        if stat.S_ISDIR(mode):
            if path == "run":
                continue
            entries[path] = "dir"
            with suppress(PermissionError), _open_folder(name, folder) as inner:
                _add_entries(inner, f"{path}/", entries)
        elif stat.S_ISLNK(mode):
            entries[path] = f"symlink:{os.readlink(name, dir_fd=folder)}"
        elif stat.S_ISREG(mode):
            entries[path] = _file_entry(folder, name)
        else:
            entries[path] = "other"


def _file_entry(folder: int, name: str) -> str:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except PermissionError:
        return "other"
    with open(fd, "rb") as file:
        return f"file:{hashlib.file_digest(file, 'sha256').hexdigest()}"


def _hash_regular_file(folder: int, name: str) -> str:
    with _open_regular_file(folder, name) as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


@contextmanager
def _open_regular_file(folder: int, name: str) -> Iterator[BinaryIO]:
    """Open a file for reading. Raises ``OSError`` if it isn't a regular file."""
    # O_NONBLOCK: opening a fifo that has no writer would wait for one.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", name)
        with open(fd, "rb", closefd=False) as file:
            yield file
    finally:
        os.close(fd)


class _OutputReader:
    """Reads an open class output for ``shutil.copyfileobj``, and counts the bytes.

    Raises ``UnsafeOutputError`` once there are more than the limit: the file can grow after its
    size was checked.
    """

    def __init__(self, fd: int, name: str, limit: int) -> None:
        self._fd = fd
        self._name = name
        self._limit = limit
        self.count = 0

    def read(self, size: int) -> bytes:
        data = os.read(self._fd, size)
        self.count += len(data)
        if self.count > self._limit:
            raise UnsafeOutputError(self._name)
        return data


@contextmanager
def _open_output(artifacts: int, name: str, limit: int) -> Iterator[_OutputReader | None]:
    """Open a class output for reading. Gives None if there is no such file.

    Raises ``UnsafeOutputError`` if it isn't a regular file that can be read, or is over the limit.
    """
    try:
        # O_NONBLOCK: opening a fifo that has no writer would wait for one.
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=artifacts)
    except FileNotFoundError:
        fd = None
    except OSError as error:
        if error.errno in _UNSAFE_ERRNOS:
            raise UnsafeOutputError(name) from None
        raise
    if fd is None:
        yield None
        return
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise UnsafeOutputError(name)
        yield _OutputReader(fd, name, limit)
    finally:
        os.close(fd)


def _copy_output(artifacts: int, evidence: int, name: str, limit: int) -> int:
    """Copy a class output, if it exists, and return its size. No part of an unsafe one is kept."""
    with _open_output(artifacts, name, limit) as reader:
        if reader is None:
            return 0
        with _create(evidence, name) as writer:
            try:
                shutil.copyfileobj(reader, writer)
            except UnsafeOutputError:
                os.unlink(name, dir_fd=evidence)
                raise
        return reader.count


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
