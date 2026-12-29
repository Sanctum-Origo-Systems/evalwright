"""The files that this process has open, for the tests that look for one that stays open."""

import contextlib
import os


def open_files() -> set[tuple[int, int, int]]:
    """The number, device and inode of each open file, folder and socket.

    Afterwards, look for new ones (``open_files() <= before``) and don't compare how many there
    are: a thread that an earlier test has left may close its own meanwhile.
    """
    found = set()
    for name in os.listdir("/dev/fd"):
        with contextlib.suppress(OSError):  # the one of listdir() is closed by now
            status = os.fstat(int(name))
            found.add((int(name), status.st_dev, status.st_ino))
    return found
