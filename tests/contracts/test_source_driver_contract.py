"""The contract every ``SourceDriver`` keeps. A new driver joins by adding a line to FACTORIES."""

import json
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from evalwright.core.types import Check, FetchResult
from evalwright.drivers.base import SourceDriver
from evalwright.drivers.fake import FakeDriver, FakeSource
from evalwright.drivers.fixture import FixtureDriver

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"


@dataclass(frozen=True)
class Case:
    """A driver, a URL it serves and a URL it doesn't."""

    driver: SourceDriver
    served: str
    unserved: str


def _fake() -> Case:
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


def _fixture() -> Case:
    unserved = "https://git.example.test/demo/greeter/pull/1"
    return Case(FixtureDriver(FIXTURES), "fixture://mr-none-check", unserved)


FACTORIES = [
    pytest.param(_fake, id="FakeDriver"),
    pytest.param(_fixture, id="FixtureDriver"),
]


@pytest.fixture(params=FACTORIES)
def case(request: pytest.FixtureRequest) -> Case:
    return request.param()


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


def test_fetch_writes_exactly_the_three_entries(case, tmp_path):
    case.driver.fetch(case.served, tmp_path)
    assert {entry.name for entry in tmp_path.iterdir()} == {"meta.json", "diff.patch", "files"}
    assert (tmp_path / "files").is_dir()


def test_fetch_returns_the_three_paths(case, tmp_path):
    result = case.driver.fetch(case.served, tmp_path)
    assert isinstance(result, FetchResult)
    assert result.meta == tmp_path / "meta.json"
    assert result.diff == tmp_path / "diff.patch"
    assert result.files == tmp_path / "files"


def test_fetched_meta_is_meta_v1(case, tmp_path):
    result = case.driver.fetch(case.served, tmp_path)
    meta = json.loads(result.meta.read_text(encoding="utf-8"))
    assert set(meta) == {"schema", "source", "title", "body", "base", "head", "changed"}
    assert meta["schema"] == "meta.v1"
    assert meta["source"] == case.served


def test_fetch_of_the_canonical_url_writes_it_as_the_source(case, tmp_path):
    canonical = case.driver.canonical(case.served)
    result = case.driver.fetch(canonical, tmp_path)
    assert json.loads(result.meta.read_text(encoding="utf-8"))["source"] == canonical


def test_fetch_of_an_unserved_url_raises_and_writes_nothing(case, tmp_path):
    with pytest.raises(Exception):  # noqa: B017 - the contract doesn't fix the type
        case.driver.fetch(case.unserved, tmp_path)
    assert list(tmp_path.iterdir()) == []
