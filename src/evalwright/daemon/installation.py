"""Whether evalwright's own files have changed since the daemon started.

A worker is a new process, so it has the code that is installed when it starts. After an update that
is no longer the daemon's code, and the two may not understand each other.
"""

import hashlib
import os
from pathlib import Path

import evalwright
from evalwright.daemon.log import log

PACKAGE = Path(evalwright.__file__).parent


def fingerprint(folder: Path) -> str | None:
    """The sha256 over the relative path and the bytes of each file in ``folder``, in sorted order.

    ``__pycache__`` folders are left out: Python writes to them while the daemon runs. None if the
    folder or a file in it can't be read, as in the middle of an installation.
    """
    digest = hashlib.sha256()
    try:
        for name in sorted(_files(folder)):
            data = (folder / name).read_bytes()
            # With the size, no two folders give the same bytes: a path has no NUL in it.
            digest.update(b"%b\0%d\0" % (os.fsencode(name), len(data)))
            digest.update(data)
    except OSError:
        return None
    return digest.hexdigest()


def _files(folder: Path) -> list[str]:
    """The relative path of each file. Raises ``OSError`` if a folder can't be read."""

    def fail(error: OSError) -> None:
        raise error  # os.walk would leave the folder out

    found = []
    for parent, folders, names in os.walk(folder, onerror=fail):
        folders[:] = [name for name in folders if name != "__pycache__"]
        found += [os.path.relpath(os.path.join(parent, name), folder) for name in names]
    return found


class InstallationWatch:
    """Compares the package in ``folder`` with what it was when this object was made."""

    def __init__(self, folder: Path = PACKAGE) -> None:
        self._folder = folder
        self._at_start = fingerprint(folder)
        self._reported = False

    def changed(self) -> bool:
        """Whether the files are others than at the start, or can't be read now or couldn't then.

        The first yes, and each first one after a no, writes a line to the daemon's log.
        """
        now = fingerprint(self._folder)
        changed = now is None or now != self._at_start
        if changed and not self._reported:
            log("evalwright was updated: restart the daemon to run more tasks")
        self._reported = changed
        return changed
