"""The source drivers the daemon uses, and the search for the one that serves a URL."""

from collections.abc import Sequence
from pathlib import Path

from evalwright.config.load import Config
from evalwright.drivers.base import SourceDriver
from evalwright.drivers.fixture import FixtureDriver

# The fixtures aren't part of the package, so they are only found in a source checkout.
DRIVERS: tuple[SourceDriver, ...] = (
    FixtureDriver(Path(__file__).resolve().parents[3] / "evals" / "fixtures"),
)
"""The source drivers. The first one that handles a task's source fetches it."""


def drivers(config: Config) -> tuple[SourceDriver, ...]:
    """The source drivers for ``config``. So far that is ``DRIVERS`` for every config."""
    return DRIVERS


def find(drivers: Sequence[SourceDriver], url: str) -> SourceDriver | None:
    """The first of ``drivers`` that handles ``url``, or None."""
    return next((driver for driver in drivers if driver.handles(url)), None)
