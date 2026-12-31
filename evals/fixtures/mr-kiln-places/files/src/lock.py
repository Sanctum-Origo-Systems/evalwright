"""Lets one program at a time change a file."""

import fcntl
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from src.firings import Refused

WAIT = 5.0
PAUSE = 0.05


class Busy(Refused):
    """Another program held the lock for too long."""


@contextmanager
def locked(
    path: Path,
    wait: float = WAIT,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[None]:
    """Hold the lock for ``path``. Raises ``Busy`` if it isn't free within ``wait`` seconds.

    The system lets go of it when the file is closed, so also when a program dies.
    """
    give_up = clock() + wait
    # The lock file is never deleted: a program that waits for the old one and a program that makes
    # a new one would both get their lock.
    with path.with_suffix(".lock").open("a") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if clock() >= give_up:
                    raise Busy("somebody else is booking right now, please try again") from None
                sleep(PAUSE)
        yield
