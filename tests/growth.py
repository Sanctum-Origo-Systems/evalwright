"""How the time that some work takes grows with its size, measured on a machine that is busy."""

import time
from collections.abc import Callable

TIMES = 16
"""How many times larger the large work has to be."""

LINEAR = 40
"""Below this, the time grew in proportion: linear is about 16, quadratic about 256."""


def growth(small: Callable[[], object], large: Callable[[], object]) -> float:
    """How many times longer ``large`` takes than ``small``, which is ``TIMES`` smaller.

    It is the least of a few pairs of runs, each of which follow each other closely: a pair in
    which only the large run was slowed down doesn't count. The clock is the processor time of
    this thread, so neither other processes nor other threads of the tests are in it.
    """
    pairs = [(_seconds(small), _seconds(large)) for _ in range(5)]
    return min(long / short for short, long in pairs)


def _seconds(work: Callable[[], object]) -> float:
    start = time.thread_time()
    work()
    return time.thread_time() - start
