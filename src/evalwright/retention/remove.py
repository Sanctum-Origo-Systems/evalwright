"""Delete or measure one entry of a folder, whatever is in it.

The harness can write to parts of the home, so an entry can hold anything: links that lead out of
the home, fifos, folders without permissions, and thousands of folders inside each other. So every
access goes through an open folder descriptor and never follows a symlink, and the number of open
folders doesn't depend on the depth.

This module knows nothing about tasks. Names are as ``os.listdir`` gives them, so one that isn't
UTF-8 works too.
"""

import errno
import os
import stat
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path


def remove_entry(
    parent: Path | int, name: str, *, give_up: Callable[[], bool] = lambda: False
) -> None:
    """Remove the entry ``name`` of the folder ``parent``, a symlink as itself.

    ``parent`` can be the descriptor of an open folder, which stays open. Of a path, only the last
    part is checked not to be a symlink.

    A missing entry is fine. A call that was killed halfway leaves a smaller entry with the same
    name, and the next call removes the rest.

    Something that keeps adding to the entry could keep the removal going for ever. ``give_up`` is
    asked again and again whether to stop. Then what is left stays, and that is an error as below.

    Raises ``ValueError``, before anything is opened, if the name isn't a plain file name, and
    ``OSError`` if ``parent`` is not a real folder. If something in the entry can't be removed, the
    rest still is, except what is in a folder that can't be moved. Then the first ``OSError`` is
    raised, without the file names: they may be somebody else's text.
    """
    _check_name(name)
    with _open_folder(parent) as folder:
        error = _Removal(give_up).run(folder, name)
    if error is not None:
        raise error


def size_of(parent: Path | int, name: str) -> int:
    """The bytes on disk of the entry ``name`` of the folder ``parent`` and of all that is in it.

    ``parent`` is as in ``remove_entry``.

    Follows no link. A missing entry is 0, and so is what vanishes or can't be read. If a folder is
    moved during the walk, what wasn't counted by then can be left out.

    Raises ``ValueError``, before anything is opened, if the name isn't a plain file name, and
    ``OSError`` if ``parent`` is not a real folder.
    """
    _check_name(name)
    current = _open(parent)
    try:
        total, folders = _measure(current, [name])
        # The way back up: each folder above the current one, and its subfolders still to do.
        above: list[tuple[tuple[int, int], list[str]]] = []
        while folders or above:
            if folders:
                try:
                    inner = _open(folders.pop(), current)
                except OSError:
                    continue
                size, inner_folders = 0, []
                with suppress(OSError):
                    size, inner_folders = _measure(inner, os.listdir(inner))
                total += size
                # Go down only if there is more to do there. Then its entries could be looked up,
                # and so can its "..".
                if inner_folders:
                    above.append((_identity(current), folders))
                    current, inner, folders = inner, current, inner_folders
                os.close(inner)
            else:
                identity, folders = above.pop()
                try:
                    upper = _open("..", current)
                except OSError:
                    return total
                os.close(current)
                current = upper
                if _identity(current) != identity:  # moved: this may be outside the entry
                    return total
        return total
    finally:
        os.close(current)


class _Removal:
    """One call of ``remove_entry``: its first error, and how many folders it has moved."""

    _progress: bool  # whether this pass over the top level has removed anything

    def __init__(self, give_up: Callable[[], bool]) -> None:
        self._give_up = give_up
        self._error: OSError | None = None
        self._moved = 0

    def run(self, parent: int, name: str) -> OSError | None:
        """Remove the entry. Gives the first error if the entry is still there."""
        while True:
            self._progress = False
            try:
                if not _is_folder(parent, name):
                    os.unlink(name, dir_fd=parent)
                    return None
                with self._noting_errors(), self._open_own(parent, name) as entry:
                    self._empty(entry)
                os.rmdir(name, dir_fd=parent)
                return None
            except FileNotFoundError:
                return None
            except OSError as error:
                self._note(error)
            if not self._progress or self._give_up():
                return self._error

    def _empty(self, entry: int) -> None:
        """One pass over the top level of the entry, with the folders that are moved there."""
        names = os.listdir(entry)
        while names and not self._give_up():
            name = names.pop()
            with self._noting_errors():
                if not _is_folder(entry, name):
                    self._unlink(entry, name)
                    continue
                with self._noting_errors(), self._open_own(entry, name) as folder:
                    names += self._empty_into(entry, folder)
                self._rmdir(entry, name)

    def _empty_into(self, entry: int, folder: int) -> list[str]:
        """Empty a folder. Its subfolders move to the top level: gives their names there."""
        moved = []
        for name in os.listdir(folder):
            if self._give_up():
                break
            with self._noting_errors():
                if not _is_folder(folder, name):
                    self._unlink(folder, name)
                    continue
                self._own(folder, name)  # moving a folder needs write permission on it
                with self._noting_errors():
                    moved.append(self._move(folder, name, entry))
                    continue
                self._rmdir(folder, name)  # one that can't be moved can still go if it's empty
        return moved

    def _move(self, folder: int, name: str, entry: int) -> str:
        while True:
            self._moved += 1
            free = f".moved-{self._moved}"
            try:
                _lstat(entry, free)
            except FileNotFoundError:
                os.rename(name, free, src_dir_fd=folder, dst_dir_fd=entry)
                return free

    def _unlink(self, folder: int, name: str) -> None:
        os.unlink(name, dir_fd=folder)
        self._progress = True

    def _rmdir(self, folder: int, name: str) -> None:
        os.rmdir(name, dir_fd=folder)
        self._progress = True

    def _own(self, parent: int, name: str) -> None:
        """Give a folder mode 0700 if its owner lacks a right. If that fails, its own may do."""
        with self._noting_errors():
            mode = _lstat(parent, name).st_mode
            if not stat.S_ISDIR(mode) or mode & 0o700 == 0o700:
                return  # by its name, chmod could hit what has just taken the folder's place
            try:
                os.chmod(name, 0o700, dir_fd=parent, follow_symlinks=False)
            except ValueError:  # how Python on Linux says that it's a symlink by now
                raise OSError(errno.ELOOP, os.strerror(errno.ELOOP)) from None

    @contextmanager
    def _open_own(self, parent: int, name: str) -> Iterator[int]:
        self._own(parent, name)
        with _open_folder(name, parent) as folder:
            yield folder

    @contextmanager
    def _noting_errors(self) -> Iterator[None]:
        """Go on after an ``OSError``, and keep the first. What has vanished is no error."""
        try:
            yield
        except FileNotFoundError:
            pass
        except OSError as error:
            self._note(error)

    def _note(self, error: OSError) -> None:
        if self._error is None:
            self._error = OSError(error.errno, error.strerror)  # without the file names


def _check_name(name: str) -> None:
    if name in ("", ".", "..") or "/" in name:
        raise ValueError(f"not a plain file name: {name!r}")


def _open(path: Path | str | int, parent: int | None = None) -> int:
    if isinstance(path, int):  # a folder that is open already: open it once more
        path, parent = ".", path
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


@contextmanager
def _open_folder(path: Path | str | int, parent: int | None = None) -> Iterator[int]:
    fd = _open(path, parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _lstat(folder: int, name: str) -> os.stat_result:
    return os.stat(name, dir_fd=folder, follow_symlinks=False)


def _is_folder(folder: int, name: str) -> bool:
    return stat.S_ISDIR(_lstat(folder, name).st_mode)


def _identity(folder: int) -> tuple[int, int]:
    status = os.fstat(folder)
    return status.st_dev, status.st_ino


def _measure(folder: int, names: Iterable[str]) -> tuple[int, list[str]]:
    """The bytes of these entries, without what is in them, and which of them are folders."""
    total = 0
    folders = []
    for name in names:
        with suppress(OSError):
            status = _lstat(folder, name)
            # A file system may count the blocks late, so the length counts too.
            total += max(status.st_size, status.st_blocks * 512)
            if stat.S_ISDIR(status.st_mode):
                folders.append(name)
    return total, folders
