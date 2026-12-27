"""The other process of the two self-test process tests in ``adapters/test_selftest.py``.

A module of its own, so that a spawned process can import it, like ``bind_race.py``.
"""

from multiprocessing.connection import Connection
from multiprocessing.synchronize import Event
from pathlib import Path

from evalwright.adapters.base import RunSpec
from evalwright.adapters.selftest import plan, run
from evalwright.core.clock import FakeClock

WAIT_SECONDS = 30
TOOLS = ("Read", "Write")


class _StuckHarness:
    """Its first run says that it has started and then goes on until the test ends it."""

    def __init__(self, started: Connection, ended: Event) -> None:
        self._started = started
        self._ended = ended

    def start(self, spec: RunSpec) -> None:
        self._started.send(spec.task_dir)
        self._ended.wait(WAIT_SECONDS)
        raise RuntimeError("the test is over")


def stay_in_a_run(home: Path, name: str, started: Connection, ended: Event) -> None:
    """Run a self-test of the probe ``name``, which stays in its run."""
    probes = [probe for probe in plan(TOOLS, False) if probe.name == name]
    harness = _StuckHarness(started, ended)
    run(harness, home, probes, FakeClock(1000), tools=TOOLS, sandbox=False, call=None)
