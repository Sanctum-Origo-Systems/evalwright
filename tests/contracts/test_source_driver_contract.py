"""The contract every ``SourceDriver`` keeps. A new driver joins by adding a line to FACTORIES."""

import json
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from drivers.git_host import HOST, GitHost, HttpsHost

from evalwright.core.clock import FakeClock
from evalwright.core.types import Check, FetchResult
from evalwright.drivers.base import SourceDriver
from evalwright.drivers.commands import Commands
from evalwright.drivers.fake import FakeDriver, FakeSource
from evalwright.drivers.fixture import FixtureDriver
from evalwright.drivers.github import GitHubDriver
from evalwright.drivers.gitlab import GitLabDriver

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"


@dataclass(frozen=True)
class Case:
    """A driver, a URL it serves and a URL it doesn't."""

    driver: SourceDriver
    served: str
    unserved: str


def _fake(folder: Path) -> Case:
    served = "https://git.example.test/demo/greeter/pull/1"
    source = FakeSource(
        title="Add a greeting",
        body="Says hello.",
        base="main",
        head="add-greeting",
        changed=("src/greet.py",),
        diff="--- a/src/greet.py\n+++ b/src/greet.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n",
        files={"src/greet.py": "x = 2\n"},
        visibility="public",
    )
    return Case(FakeDriver({served: source}), served, "https://other.example.test/demo/pull/2")


def _fixture(folder: Path) -> Case:
    unserved = "https://git.example.test/demo/greeter/pull/1"
    return Case(FixtureDriver(FIXTURES), "fixture://mr-none-check", unserved)


def _gitlab(folder: Path) -> Case:
    project = "demo/greeter"
    host = GitHost(folder / "host")
    with open(host.repository(project) / "config", "a", encoding="ascii") as config:
        config.write("[uploadpack]\n\tallowFilter = true\n\tallowAnySHA1InWant = true\n")
    base = host.commit(project, {"greet.py": b"x = 1\n"})
    host.commit(
        project, {"greet.py": b"x = 2\n"}, parents=(base,), ref="refs/merge-requests/1/head"
    )
    driver = GitLabDriver([HOST], Commands(host.environ, poll_s=0.01), FakeClock(1000))
    path = f"{project}/-/merge_requests/1"
    return Case(driver, f"https://{HOST}/{path}", f"https://other.example.test/{path}")


def _github(folder: Path) -> Case:
    host = HttpsHost(folder / "host")
    host.pull_request("demo/greeter")
    commands = Commands(host.environ, poll_s=0.01, transport="https")
    driver = GitHubDriver(commands, FakeClock(1000))
    path = "demo/greeter/pull/7"
    return Case(driver, f"https://github.com/{path}", f"https://git.example.test/{path}")


FACTORIES = [
    pytest.param(_fake, id="FakeDriver"),
    pytest.param(_fixture, id="FixtureDriver"),
    pytest.param(_github, id="GitHubDriver"),
    pytest.param(_gitlab, id="GitLabDriver"),
]


@pytest.fixture(params=FACTORIES)
def case(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Case:
    """Each factory gets a folder of its own, for what its driver reads from."""
    return request.param(tmp_path_factory.mktemp("source"))


@pytest.fixture
def work(tmp_path: Path) -> Path:
    """An empty ``work/``, in a task folder that a driver may use during a fetch."""
    path = tmp_path / "work"
    path.mkdir()
    return path


def test_handles_only_a_served_url(case):
    assert case.driver.handles(case.served) is True
    assert case.driver.handles(case.unserved) is False


def test_the_canonical_url_of_a_served_url_is_handled(case):
    assert case.driver.handles(case.driver.canonical(case.served)) is True


def test_a_canonical_url_is_its_own_canonical_url(case):
    canonical = case.driver.canonical(case.served)
    assert case.driver.canonical(canonical) == canonical


def test_canonical_of_an_unserved_url_raises_without_the_url(case):
    with pytest.raises(ValueError) as caught:
        case.driver.canonical(case.unserved)
    assert str(caught.value)
    assert case.unserved not in str(caught.value)


def test_check_login_is_ok_for_the_host_of_a_served_url(case):
    check = case.driver.check_login(urlsplit(case.served).hostname)
    assert isinstance(check, Check)
    assert check.ok is True


def test_probe_is_ok_for_a_served_url(case):
    check = case.driver.probe(case.served)
    assert isinstance(check, Check)
    assert check.ok is True


def test_probe_of_an_unserved_url_fails_with_a_hint(case):
    check = case.driver.probe(case.unserved)
    assert isinstance(check, Check)
    assert check.ok is False
    assert check.hint


def test_visibility_is_one_of_the_three_values(case):
    assert case.driver.visibility(case.served) in {"public", "private", "unknown"}


def test_fetch_writes_exactly_the_three_entries(case, work):
    case.driver.fetch(case.served, work)
    assert {entry.name for entry in work.iterdir()} == {"meta.json", "diff.patch", "files"}
    assert (work / "files").is_dir()


def test_fetch_returns_the_three_paths(case, work):
    result = case.driver.fetch(case.served, work)
    assert isinstance(result, FetchResult)
    assert result.meta == work / "meta.json"
    assert result.diff == work / "diff.patch"
    assert result.files == work / "files"


def test_fetched_meta_is_meta_v1(case, work):
    result = case.driver.fetch(case.served, work)
    meta = json.loads(result.meta.read_text(encoding="utf-8"))
    assert set(meta) == {"schema", "source", "title", "body", "base", "head", "changed"}
    assert meta["schema"] == "meta.v1"
    assert meta["source"] == case.served


def test_fetch_of_the_canonical_url_writes_it_as_the_source(case, work):
    canonical = case.driver.canonical(case.served)
    result = case.driver.fetch(canonical, work)
    assert json.loads(result.meta.read_text(encoding="utf-8"))["source"] == canonical


def test_fetch_of_an_unserved_url_raises_and_writes_nothing(case, work):
    with pytest.raises(Exception):  # noqa: B017 - the contract doesn't fix the type
        case.driver.fetch(case.unserved, work)
    assert list(work.iterdir()) == []
