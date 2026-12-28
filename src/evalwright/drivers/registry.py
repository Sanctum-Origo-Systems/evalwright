"""The source drivers the daemon uses, and the search for the one that serves a URL."""

from collections.abc import Sequence
from pathlib import Path

from evalwright.config.load import Config
from evalwright.drivers.base import SourceDriver
from evalwright.drivers.fixture import FixtureDriver


def _fixture_driver() -> FixtureDriver:
    """Serves the whole suite in a source checkout, and else the package's one demo fixture."""
    here = Path(__file__).resolve()
    suite = here.parents[3] / "evals" / "fixtures"
    # Only a checkout has the package in src/. Elsewhere, evals/fixtures/ is another project's.
    if here.parents[2].name == "src" and suite.is_dir():
        return FixtureDriver(suite)
    return FixtureDriver(here.parent / "fixtures", installed=True)


DRIVERS: tuple[SourceDriver, ...] = (_fixture_driver(),)
"""The source drivers. The first one that handles a task's source fetches it."""


def drivers(config: Config) -> tuple[SourceDriver, ...]:
    """The source drivers for ``config``. So far that is ``DRIVERS`` for every config."""
    return DRIVERS


def find(drivers: Sequence[SourceDriver], url: str) -> SourceDriver | None:
    """The first of ``drivers`` that handles ``url``, or None."""
    return next((driver for driver in drivers if driver.handles(url)), None)
