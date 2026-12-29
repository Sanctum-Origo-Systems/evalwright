"""The source drivers the daemon uses, and the search for the one that serves a URL."""

from collections.abc import Sequence
from pathlib import Path

from evalwright.config.load import Config
from evalwright.core.clock import SystemClock
from evalwright.drivers.base import SourceDriver
from evalwright.drivers.commands import Commands
from evalwright.drivers.fixture import FixtureDriver
from evalwright.drivers.gitlab import GitLabDriver


def _evals_dir() -> Path:
    package = Path(__file__).resolve().parents[1]
    # Only a checkout has the package in src/. Elsewhere, an evals/ above it is another project's.
    return (package.parents[1] if package.parent.name == "src" else package) / "evals"


EVALS_DIR = _evals_dir()
"""``evals/`` of the source checkout that the package runs from. An installed package has none: then
this is a path inside the package, where nothing is."""


def _fixture_driver() -> FixtureDriver:
    """Serves the whole suite in a source checkout, and else the package's one demo fixture."""
    suite = EVALS_DIR / "fixtures"
    if suite.is_dir():
        return FixtureDriver(suite)
    return FixtureDriver(Path(__file__).resolve().parent / "fixtures", installed=True)


DRIVERS: tuple[SourceDriver, ...] = (_fixture_driver(),)
"""The drivers that every config has. The first one that handles a task's source fetches it."""


def drivers(config: Config, commands: Commands | None = None) -> tuple[SourceDriver, ...]:
    """The source drivers for ``config``: ``DRIVERS``, then one for its GitLab hosts, if any.

    That one runs git and ssh through ``commands``, which the caller closes. Raises ``ValueError``
    if there are GitLab hosts but no ``commands``.
    """
    hosts = config.data["drivers"]["gitlab"]["hosts"]
    if not hosts:
        return DRIVERS
    if commands is None:
        raise ValueError("a config with drivers.gitlab.hosts needs commands")
    return (*DRIVERS, GitLabDriver(hosts, commands, SystemClock()))


def find(drivers: Sequence[SourceDriver], url: str) -> SourceDriver | None:
    """The first of ``drivers`` that handles ``url``, or None."""
    return next((driver for driver in drivers if driver.handles(url)), None)
