"""What ``FixtureDriver`` adds to the contract: it serves only what the manifest vouches for."""

import ast
import hashlib
import json
import os
import shutil
import signal
from pathlib import Path

import pytest

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.drivers import fixture
from evalwright.drivers.fixture import FixtureDriver

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"
NAME = "mr-none-check"
URL = f"fixture://{NAME}"
NETWORK_MODULES = {
    "asyncio",
    "ftplib",
    "http",
    "imaplib",
    "poplib",
    "smtplib",
    "socket",
    "socketserver",
    "ssl",
    "urllib",
    "webbrowser",
    "xmlrpc",
}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A copy of the fixtures folder that a test may change."""
    return shutil.copytree(FIXTURES, tmp_path / "fixtures")


@pytest.fixture
def work(tmp_path: Path) -> Path:
    return tmp_path / "work"


@pytest.fixture
def time_limit():
    """Fail the test, instead of hanging the run, when a read blocks."""

    def expire(signum, frame):
        pytest.fail("the driver blocked")  # not an OSError, which the driver may catch

    before = signal.signal(signal.SIGALRM, expire)
    signal.alarm(20)  # far longer than anything here takes, also on a busy machine
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _files(folder: Path) -> set[str]:
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*") if not p.is_dir()}


def _edit_manifest(root: Path, change) -> None:
    path = root / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    change(manifest)
    path.write_text(json.dumps(manifest), encoding="utf-8")


def _add_listed(root: Path, name: str) -> None:
    """Add a file to the fixture and to the manifest."""
    path = root / NAME / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n", encoding="utf-8")
    _edit_manifest(root, lambda m: m["files"].update({f"{NAME}/{name}": _sha256(path)}))


def _assert_refused(root: Path, work: Path, named: str, url: str = URL) -> None:
    """``probe`` fails with ``named`` in its hint, and ``fetch`` fails without writing."""
    driver = FixtureDriver(root)
    check = driver.probe(url)
    assert check.ok is False
    assert check.name == "fixture_manifest"
    assert named in check.hint
    assert len(check.hint.splitlines()) == 1
    assert str(root) not in check.hint
    with pytest.raises(EvalwrightError) as caught:
        driver.fetch(url, work)
    assert caught.value.code is ErrorCode.PREFLIGHT_FAILED
    assert caught.value.data == {"check": "fixture_manifest", "hint": check.hint}
    assert not work.exists()


def test_handles_a_fixture_url():
    assert FixtureDriver(FIXTURES).handles(URL) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/o/r/pull/1",
        "fixture://",
        "fixture://a/b",
        "fixture://..",
        "fixture://A",
        "fixture://a\n",
        "xfixture://a",
    ],
)
def test_other_urls_are_not_handled_or_served(url, work):
    driver = FixtureDriver(FIXTURES)
    assert driver.handles(url) is False
    assert driver.visibility(url) == "unknown"
    _assert_refused(FIXTURES, work, "fixture://<name>", url)


@pytest.mark.parametrize("host", [NAME, "git.example.test", ""])
def test_check_login_is_ok_for_any_host(host):
    assert FixtureDriver(FIXTURES).check_login(host).ok is True


def test_a_fixture_is_public():
    assert FixtureDriver(FIXTURES).visibility(URL) == "public"


def test_probe_is_ok_for_the_committed_fixture():
    check = FixtureDriver(FIXTURES).probe(URL)
    assert check.ok is True
    assert check.name == "fixture_manifest"


def test_a_missing_fixture_is_refused(work):
    _assert_refused(FIXTURES, work, "no-such-fixture", "fixture://no-such-fixture")


def test_a_name_too_long_for_a_folder_is_refused(work):
    url = "fixture://" + "a" * 256
    assert FixtureDriver(FIXTURES).handles(url) is True
    _assert_refused(FIXTURES, work, "there is no fixture folder", url)


@pytest.mark.parametrize(
    ("name", "hint"),
    [
        (".", f"the fixture folder {NAME} can't be read"),
        (NAME, "the fixture folder can't be read"),
        (f"{NAME}/files/src", "files/src can't be read"),
        (f"{NAME}/files/README.md", f"{NAME}/files/README.md can't be read"),
        ("manifest.json", "manifest.json can't be read"),
    ],
)
def test_an_entry_without_read_permission_is_refused(root, work, name, hint):
    if os.geteuid() == 0:
        return  # root can read it anyway
    path = root / name
    mode = path.stat().st_mode
    path.chmod(0)
    try:
        _assert_refused(root, work, hint)
    finally:
        path.chmod(mode)


def test_the_hint_is_one_line_for_a_file_name_with_a_newline(root, work):
    if os.geteuid() == 0:
        return  # root can read it anyway
    _add_listed(root, "files/a\nb")
    (root / NAME / "files/a\nb").chmod(0)
    _assert_refused(root, work, "files/a b can't be read")


def test_a_file_that_disappears_before_it_is_read_is_refused(root, work, monkeypatch):
    name = "files/README.md"
    path = root / NAME / name
    walk = fixture._walk

    def vanishing(folder: Path, parent: str = "") -> dict[str, Path]:
        files = walk(folder, parent)
        if not parent:
            path.unlink(missing_ok=True)
            files[name] = path  # so that fetch meets the same race as probe
        return files

    monkeypatch.setattr(fixture, "_walk", vanishing)
    _assert_refused(root, work, f"{NAME}/{name} is missing")


@pytest.mark.parametrize(
    ("name", "hint"),
    [(NAME, "the fixture folder can't be read"), (f"{NAME}/files/src", "files/src can't be read")],
)
def test_a_folder_that_disappears_before_it_is_read_is_refused(root, work, monkeypatch, name, hint):
    folder = root / name
    scandir = os.scandir

    def vanishing(path):
        if Path(path) != folder:
            return scandir(path)
        folder.rename(root / "moved")
        try:
            return scandir(path)
        finally:
            (root / "moved").rename(folder)  # so that fetch meets the same race as probe

    monkeypatch.setattr(os, "scandir", vanishing)
    _assert_refused(root, work, hint)


def test_a_changed_byte_is_refused_without_showing_content(root, work):
    path = root / NAME / "files/src/greet.py"
    content = bytearray(path.read_bytes())
    content[0] ^= 1
    path.write_bytes(content)
    _assert_refused(root, work, f"{NAME}/files/src/greet.py")
    hint = FixtureDriver(root).probe(URL).hint
    lines = [line.strip() for line in content.decode("utf-8").splitlines() if line.strip()]
    assert lines
    assert not [line for line in lines if line in hint]


def test_a_changed_answer_key_is_refused(root, work):
    with (root / NAME / "expected.json").open("a", encoding="utf-8") as file:
        file.write("\n")
    _assert_refused(root, work, f"{NAME}/expected.json")


@pytest.mark.parametrize("target", ["README.md", "src", "no-such-file"])
def test_a_symlink_inside_the_fixture_is_refused(root, work, target):
    (root / NAME / "files/link").symlink_to(target)
    _assert_refused(root, work, "files/link isn't a regular file")


def test_a_listed_file_swapped_for_a_symlink_to_the_same_content_is_refused(root, work):
    path = root / NAME / "files/README.md"
    path.rename(root / "moved.md")
    path.symlink_to(root / "moved.md")
    _assert_refused(root, work, "files/README.md isn't a regular file")


def test_a_symlinked_fixture_folder_is_refused(root, work):
    (root / NAME).rename(root / "moved")
    (root / NAME).symlink_to(root / "moved")
    _assert_refused(root, work, NAME)


def test_a_special_file_is_refused(root, work):
    os.mkfifo(root / NAME / "files/pipe")
    _assert_refused(root, work, "files/pipe isn't a regular file")


def test_a_file_the_manifest_does_not_list_is_refused(root, work):
    (root / NAME / "files/extra.txt").write_text("x\n", encoding="utf-8")
    _assert_refused(root, work, f"{NAME}/files/extra.txt isn't listed")


def test_a_listed_file_that_is_missing_is_refused(root, work):
    (root / NAME / "files/README.md").unlink()
    _assert_refused(root, work, f"{NAME}/files/README.md is missing")


@pytest.mark.parametrize("name", ["pr.json", "diff.patch"])
def test_a_fixture_without_a_required_file_is_refused(root, work, name):
    (root / NAME / name).unlink()
    _edit_manifest(root, lambda m: m["files"].pop(f"{NAME}/{name}"))
    _assert_refused(root, work, f"{NAME}/{name} is missing")


def test_only_the_fixtures_own_entries_are_checked(root):
    other = root / f"{NAME}-2"
    other.mkdir()
    (other / "unlisted.txt").write_text("x\n", encoding="utf-8")
    _edit_manifest(root, lambda m: m["files"].update({f"{NAME}-3/gone.txt": "0" * 64}))
    assert FixtureDriver(root).probe(URL).ok is True


@pytest.mark.parametrize("name", [".git", "files/.git/config", "files/sub/.GIT"])
def test_a_git_entry_is_refused_even_when_listed(root, work, name):
    _add_listed(root, name)
    _assert_refused(root, work, "may not be in a fixture")


def test_an_answer_key_under_files_is_refused_even_when_listed(root, work):
    _add_listed(root, "files/expected.json")
    _assert_refused(root, work, "files/expected.json may not be in a fixture")


def test_a_missing_manifest_is_refused(root, work):
    (root / "manifest.json").unlink()
    _assert_refused(root, work, "manifest.json is missing")


def test_a_fifo_in_place_of_the_manifest_is_refused_without_blocking(root, work, time_limit):
    (root / "manifest.json").unlink()
    os.mkfifo(root / "manifest.json")
    _assert_refused(root, work, "manifest.json isn't a regular file")


def test_a_symlinked_manifest_is_refused(root, work):
    (root / "manifest.json").rename(root / "moved.json")
    (root / "manifest.json").symlink_to(root / "moved.json")
    _assert_refused(root, work, "manifest.json isn't a regular file")


def test_a_manifest_nested_too_deeply_is_refused(root, work):
    depth = 100_000
    (root / "manifest.json").write_text("[" * depth + "]" * depth, encoding="utf-8")
    _assert_refused(root, work, "manifest.json is nested too deeply")


@pytest.mark.parametrize(
    ("text", "hint"),
    [
        ("{", "valid JSON"),
        ("[]", "manifest.v1"),
        ('{"schema": "manifest.v1"}', "manifest.v1"),
        ('{"schema": "manifest.v2", "files": {}}', "manifest.v1"),
        ('{"schema": "manifest.v1", "files": []}', "manifest.v1"),
        ('{"schema": "manifest.v1", "files": {}, "more": 1}', "manifest.v1"),
    ],
)
def test_a_malformed_manifest_is_refused(root, work, text, hint):
    (root / "manifest.json").write_text(text, encoding="utf-8")
    _assert_refused(root, work, hint)


def test_fetch_writes_exactly_the_mapped_files(work):
    result = FixtureDriver(FIXTURES).fetch(URL, work)
    tree = {f"files/{name}" for name in _files(FIXTURES / NAME / "files")}
    assert tree
    assert _files(work) == {"meta.json", "diff.patch"} | tree
    assert result.meta == work / "meta.json"
    assert result.diff == work / "diff.patch"
    assert result.files == work / "files"


def test_each_fetched_file_has_the_hash_of_its_manifest_entry(work):
    FixtureDriver(FIXTURES).fetch(URL, work)
    listed = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))["files"]
    written = _files(work)
    assert written
    for name in written:
        source = "pr.json" if name == "meta.json" else name
        assert _sha256(work / name) == listed[f"{NAME}/{source}"], name


def test_fetch_leaves_out_a_listed_file_outside_the_mapping(root, work):
    _add_listed(root, "notes.txt")
    FixtureDriver(root).fetch(URL, work)
    assert {path.name for path in work.iterdir()} == {"meta.json", "diff.patch", "files"}


@pytest.mark.parametrize(
    ("written", "source"),
    [
        ("meta.json", "pr.json"),
        ("diff.patch", "diff.patch"),
        ("files/src/greet.py", "files/src/greet.py"),
    ],
)
def test_fetch_fails_when_a_written_file_differs(work, monkeypatch, written, source):
    write = Path.write_bytes

    def corrupt(path: Path, content: bytes) -> int:
        return write(path, content + b"x" if path == work / written else content)

    monkeypatch.setattr(Path, "write_bytes", corrupt)
    with pytest.raises(EvalwrightError) as caught:
        FixtureDriver(FIXTURES).fetch(URL, work)
    assert caught.value.code is ErrorCode.PREFLIGHT_FAILED
    assert caught.value.data["check"] == "fixture_manifest"
    assert f"the copy of {source} " in caught.value.data["hint"]


def test_fetch_leaves_no_answer_key_and_no_git_entry(work):
    FixtureDriver(FIXTURES).fetch(URL, work)
    entries = list(work.rglob("*"))
    assert entries
    assert not {"expected.json", ".git"} & {path.name for path in entries}
    key = (FIXTURES / NAME / "expected.json").read_bytes()
    planted = json.loads(key)["planted"][0]["id"].encode("utf-8")
    for path in entries:
        if path.is_file():
            content = path.read_bytes()
            assert key.strip() not in content, path
            assert planted not in content, path


def test_the_driver_imports_no_network_module():
    imported = set()
    for node in ast.walk(ast.parse(Path(fixture.__file__).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported
    assert imported.isdisjoint(NETWORK_MODULES)
