"""The registry of source drivers, and what the ``drivers`` package may import."""

import ast
import compileall
import json
import shutil
import sys
from importlib.resources import files
from importlib.util import module_from_spec, resolve_name, spec_from_file_location
from pathlib import Path
from types import ModuleType

import pytest

from evalwright.config.load import Config, load
from evalwright.drivers import registry
from evalwright.drivers.commands import Commands
from evalwright.drivers.fake import FakeDriver, FakeSource
from evalwright.drivers.fixture import FixtureDriver
from evalwright.drivers.github import GitHubDriver
from evalwright.drivers.gitlab import GitLabDriver
from evalwright.drivers.registry import DRIVERS, drivers, find

URL = "https://git.example.test/demo/greeter/pull/1"
OTHER_URL = "https://git.example.test/demo/greeter/pull/2"
PACKAGE = "evalwright.drivers"
DAEMON = "evalwright.daemon"
MODULES = sorted(Path(registry.__file__).parent.glob("*.py"))
SUITE = Path(__file__).resolve().parents[2] / "evals" / "fixtures"
NAME = "mr-none-check"
FIXTURE_URL = f"fixture://{NAME}"
ANSWER_KEY = "expected.json"


def _driver() -> FakeDriver:
    return FakeDriver({URL: FakeSource("t", "b", "main", "topic", (), "", {}, "public")})


def _contents(folder: Path) -> dict[str, bytes]:
    """Every file under ``folder``, by relative path."""
    paths = [path for path in folder.rglob("*") if not path.is_dir()]
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in paths}


def _copy_package(parent: Path) -> Path:
    """Copy the ``drivers`` package to ``parent/evalwright/drivers``, and return that folder."""
    return shutil.copytree(
        Path(registry.__file__).parent,
        parent / "evalwright" / "drivers",
        ignore=shutil.ignore_patterns("__pycache__"),
    )


def _load_registry(package: Path) -> ModuleType:
    """The ``registry.py`` in ``package``, as a module of its own."""
    spec = spec_from_file_location("copied_registry", package / "registry.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _registered_driver(package: Path) -> FixtureDriver:
    """The one driver in ``DRIVERS`` of the ``registry.py`` in ``package``."""
    [driver] = _load_registry(package).DRIVERS
    return driver


def _assert_fetches_the_fixture(driver: FixtureDriver, work: Path) -> None:
    driver.fetch(FIXTURE_URL, work)
    expected = _contents(SUITE / NAME)
    del expected[ANSWER_KEY]
    expected["meta.json"] = expected.pop("pr.json")
    assert _contents(work) == expected


def test_find_returns_the_first_driver_that_handles_the_url():
    first, second = _driver(), _driver()
    assert find([FakeDriver({}), first, second], URL) is first


def test_find_returns_none_when_no_driver_handles_the_url():
    assert find([_driver(), _driver()], OTHER_URL) is None


def test_the_only_registered_driver_serves_the_committed_fixtures():
    [driver] = DRIVERS
    assert isinstance(driver, FixtureDriver)
    assert driver.probe("fixture://mr-none-check").ok is True


GITHUB_URL = "https://github.com/fox-team/brown-fox/pull/7"


def _https() -> Commands:
    return Commands({}, transport="https")


def test_a_config_without_hosts_has_the_registered_drivers(tmp_path):
    (tmp_path / "config.yaml").write_text("drivers: { github: { hosts: [] } }")
    assert drivers(load(tmp_path)) is DRIVERS
    assert drivers(load(tmp_path), Commands({}), _https()) is DRIVERS


def test_the_default_config_has_a_driver_for_github_after_the_registered_ones(tmp_path):
    *others, github = drivers(load(tmp_path), https=_https())
    assert tuple(others) == DRIVERS
    assert isinstance(github, GitHubDriver)
    assert find([*others, github], GITHUB_URL) is github


def test_github_hosts_without_https_are_an_error(tmp_path):
    with pytest.raises(ValueError, match="needs https"):
        drivers(load(tmp_path), Commands({}))


def _gitlab_config(home: Path, gitlab: str) -> Config:
    (home / "config.yaml").write_text(f"drivers: {{ gitlab: {gitlab} }}")
    return load(home)


# The program that ``cli`` names isn't there, and nothing asks for it.
@pytest.mark.parametrize("cli", ["", "cli: /nonexistent/glab, "], ids=["default", "other"])
def test_the_gitlab_hosts_of_the_config_get_a_driver_after_the_others(tmp_path, cli):
    config = _gitlab_config(tmp_path, f"{{ {cli}hosts: [gitlab.example.test, code.example.test] }}")
    *others, github, gitlab = drivers(config, Commands({}), _https())
    assert tuple(others) == DRIVERS
    assert isinstance(github, GitHubDriver)
    assert isinstance(gitlab, GitLabDriver)
    path = "fox-team/brown-fox/-/merge_requests/7"
    for host, handled in [("gitlab", True), ("code", True), ("other", False)]:
        assert gitlab.handles(f"https://{host}.example.test/{path}") is handled


def test_gitlab_hosts_without_commands_are_an_error(tmp_path):
    config = _gitlab_config(tmp_path, "{ hosts: [gitlab.example.test] }")
    with pytest.raises(ValueError, match="needs commands"):
        drivers(config, https=_https())


# The fixture in the package


def test_the_packaged_fixture_is_the_suites_without_the_answer_key(tmp_path):
    expected = _contents(SUITE / NAME)
    del expected[ANSWER_KEY]
    # Like the build, the copy leaves out any __pycache__ in the source tree.
    assert _contents(_copy_package(tmp_path) / "fixtures" / NAME) == expected


def test_the_packaged_manifest_is_the_suites_entries_without_the_answer_key():
    manifest = json.loads((SUITE / "manifest.json").read_bytes())
    listed = {
        path: sha256
        for path, sha256 in manifest["files"].items()
        if path.startswith(f"{NAME}/") and path != f"{NAME}/{ANSWER_KEY}"
    }
    packaged = json.loads((files(PACKAGE) / "fixtures" / "manifest.json").read_bytes())
    assert packaged == {"schema": "manifest.v1", "files": listed}


def test_the_fixture_is_among_the_packages_resources():
    root = files(PACKAGE) / "fixtures"
    assert {entry.name for entry in root.iterdir()} == {"manifest.json", NAME}
    assert {entry.name for entry in (root / NAME).iterdir()} == {"pr.json", "diff.patch", "files"}


def test_an_installed_package_fetches_its_own_fixture(tmp_path):
    driver = _registered_driver(_copy_package(tmp_path / "lib" / "site-packages"))
    _assert_fetches_the_fixture(driver, tmp_path / "work")


def test_bytecode_from_the_installer_is_ignored_and_not_fetched(tmp_path, monkeypatch):
    # PYTHONPYCACHEPREFIX, which the mutation check sets, would put it elsewhere.
    monkeypatch.setattr(sys, "pycache_prefix", None)
    package = _copy_package(tmp_path / "lib" / "site-packages")
    assert compileall.compile_dir(package / "fixtures", quiet=1)
    assert list((package / "fixtures").rglob("*.pyc"))
    _assert_fetches_the_fixture(_registered_driver(package), tmp_path / "work")


@pytest.mark.parametrize("name", ["files/extra.pyc", "files/__pycache__/extra.txt"])
def test_an_installed_fixture_with_any_other_extra_file_is_refused(tmp_path, name):
    package = _copy_package(tmp_path / "lib" / "site-packages")
    extra = package / "fixtures" / NAME / name
    extra.parent.mkdir(exist_ok=True)
    extra.write_bytes(b"x")
    check = _registered_driver(package).probe(FIXTURE_URL)
    assert (check.ok, check.hint) == (False, f"{NAME}/{name} isn't listed in manifest.json")


def test_a_checkout_serves_its_suite_and_not_the_packaged_fixture(tmp_path):
    shutil.copytree(SUITE, tmp_path / "evals" / "fixtures")
    package = _copy_package(tmp_path / "src")
    shutil.rmtree(package / "fixtures")
    _assert_fetches_the_fixture(_registered_driver(package), tmp_path / "work")


def test_the_fixtures_of_a_project_that_holds_the_package_are_not_served(tmp_path):
    foreign = shutil.copytree(SUITE, tmp_path / "evals" / "fixtures")
    (foreign / "manifest.json").write_text("{}")
    driver = _registered_driver(_copy_package(tmp_path / "vendor"))
    _assert_fetches_the_fixture(driver, tmp_path / "work")


def test_only_a_checkout_has_an_evals_folder(tmp_path):
    """The graders in it are code that the worker runs, so it must never be another project's."""
    evals = tmp_path / "evals"
    evals.mkdir()
    assert _load_registry(_copy_package(tmp_path / "src")).EVALS_DIR == evals
    foreign = _load_registry(_copy_package(tmp_path / "vendor")).EVALS_DIR
    assert foreign != evals
    assert not foreign.exists()


def test_bytecode_in_the_suite_of_a_checkout_is_refused(tmp_path, monkeypatch):
    # PYTHONPYCACHEPREFIX, which the mutation check sets, would put it elsewhere.
    monkeypatch.setattr(sys, "pycache_prefix", None)
    suite = shutil.copytree(SUITE, tmp_path / "evals" / "fixtures")
    assert compileall.compile_dir(suite, quiet=1)
    check = _registered_driver(_copy_package(tmp_path / "src")).probe(FIXTURE_URL)
    assert check.ok is False
    assert "isn't listed in manifest.json" in check.hint


# What the package may import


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
