"""The registry of source drivers, and what the ``drivers`` package may import."""

import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

from evalwright.config.load import load
from evalwright.drivers import registry
from evalwright.drivers.fake import FakeDriver, FakeSource
from evalwright.drivers.fixture import FixtureDriver
from evalwright.drivers.registry import DRIVERS, drivers, find

URL = "https://git.example.test/demo/greeter/pull/1"
OTHER_URL = "https://git.example.test/demo/greeter/pull/2"
PACKAGE = "evalwright.drivers"
DAEMON = "evalwright.daemon"
MODULES = sorted(Path(registry.__file__).parent.glob("*.py"))


def _driver() -> FakeDriver:
    return FakeDriver({URL: FakeSource("t", "b", "main", "topic", (), "", {}, "public")})


def test_find_returns_the_first_driver_that_handles_the_url():
    first, second = _driver(), _driver()
    assert find([FakeDriver({}), first, second], URL) is first


def test_find_returns_none_when_no_driver_handles_the_url():
    assert find([_driver(), _driver()], OTHER_URL) is None


def test_the_only_registered_driver_serves_the_committed_fixtures():
    [driver] = DRIVERS
    assert isinstance(driver, FixtureDriver)
    assert driver.probe("fixture://mr-none-check").ok is True


def test_the_default_config_has_the_registered_drivers(tmp_path):
    assert drivers(load(tmp_path)) is DRIVERS


def _daemon_imports(source: str) -> list[str]:
    """What ``source``, a module in ``drivers``, imports from ``evalwright.daemon``."""
    names = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), PACKAGE)
            names += [f"{module}.{alias.name}" for alias in node.names]
    return [name for name in names if f"{name}.".startswith(f"{DAEMON}.")]


@pytest.mark.parametrize("path", MODULES, ids=lambda path: path.name)
def test_no_driver_module_imports_from_the_daemon(path):
    assert _daemon_imports(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "source",
    [
        "import evalwright.daemon.log",
        "from evalwright import daemon",
        "from evalwright.daemon.log import log",
        "from ..daemon import log",
        "def late():\n    from .. import daemon",
    ],
)
def test_the_import_check_sees_every_form(source):
    assert _daemon_imports(source)
