"""The preflight pipeline (SPEC.md#task-lifecycle), and its checks of the fetched source."""

import json
import os
import random
import shutil
from contextlib import closing
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

from evalwright.adapters.fake import FakeHarness
from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Check, FetchResult, Task, TaskLabel, TaskState
from evalwright.daemon import preflight
from evalwright.daemon.leases import FakeSpawner
from evalwright.daemon.loop import EndpointChooser
from evalwright.daemon.preflight import Preflight, fetch_source, no_git_in_work
from evalwright.daemon.scheduler import Scheduler
from evalwright.drivers.fixture import FixtureDriver
from evalwright.store import db
from evalwright.store.repo import SqliteStore

FIXTURE = Path(__file__).resolve().parents[2] / "evals/fixtures/mr-none-check"
URL = "fixture://mr-none-check"
OTHER_URL = "https://github.com/o/r/pull/1"
MARKER = "marker-7f3a"
FETCH_HINT = "the driver can't serve the task's source"  # the text of fetch_source itself

TASK = Task(
    id=1,
    owner="user",
    class_="mr_review",
    template="mr_review",
    source=None,
    source_key=None,
    spec_path="tasks/1/spec.yaml",
    spec_sha256="0" * 64,
    label=TaskLabel.PRIVATE,
    state=TaskState.PREFLIGHT,
    eval_run_id=None,
    not_before=0,
    attempts=0,
    pinned=0,
    fail_code=None,
    fail_reason=None,
    created_at=0,
    finished_at=None,
    purged_at=None,
)
PATH = Path("tasks/1")  # the pipeline hands it on without touching the disk


class Calls:
    """Makes fake checks that record their calls, in one list, as (name, task, path)."""

    def __init__(self):
        self.made = []

    def check(self, name, ok=True):
        def run(task, path):
            self.made.append((name, task, path))
            return Check(ok, name, "" if ok else f"fix {name}")

        return run

    @property
    def names(self):
        return [name for name, _task, _path in self.made]


@pytest.fixture
def calls():
    return Calls()


def _failure(preflight: Preflight) -> EvalwrightError:
    with pytest.raises(EvalwrightError) as caught:
        preflight.run(TASK, PATH)
    return caught.value


def test_passing_checks_each_run_once_in_order_with_the_task_and_path(calls):
    # Not in alphabetical order, so sorting them would show.
    Preflight([calls.check("second"), calls.check("first"), calls.check("third")]).run(TASK, PATH)
    assert calls.names == ["second", "first", "third"]
    assert all(task is TASK and path is PATH for _name, task, path in calls.made)


def test_a_failing_check_is_named_and_stops_the_pipeline(calls):
    error = _failure(
        Preflight([calls.check("one"), calls.check("two", ok=False), calls.check("three")])
    )
    assert error.code is ErrorCode.PREFLIGHT_FAILED
    assert error.data == {"check": "two", "hint": "fix two"}
    assert calls.names == ["one", "two"]


def test_only_the_first_of_two_failing_checks_is_named(calls):
    error = _failure(
        Preflight(
            [calls.check("one"), calls.check("two", ok=False), calls.check("three", ok=False)]
        )
    )
    assert error.code is ErrorCode.PREFLIGHT_FAILED
    assert error.data["check"] == "two"
    assert calls.names == ["one", "two"]


def test_no_checks_pass():
    Preflight([]).run(TASK, PATH)


def test_a_check_that_raises_is_not_a_pass(calls):
    def broken(task, path):
        raise OSError("the check could not run")

    with pytest.raises(OSError, match="could not run"):
        Preflight([broken, calls.check("later")]).run(TASK, PATH)
    assert calls.names == []


# The harness, whose version is needed before the checks


class UnstartableHarness(FakeHarness):
    def __init__(self):
        pass  # it needs no script: it never runs

    def version(self):
        raise RuntimeError("fictitious text")

    def policy_hash(self, tools, sandbox):
        return "ab" * 32


def test_a_harness_that_cannot_be_started_is_named_like_a_failed_check(tmp_path):
    with closing(db.connect(tmp_path / "evalwright.db")) as conn:
        store = SqliteStore(conn, FakeClock(1_800_000_000))
        chooser = EndpointChooser(load(tmp_path), store, UnstartableHarness())
        with pytest.raises(EvalwrightError) as caught:
            chooser.choose_endpoint(replace(TASK, label=TaskLabel.PUBLIC))
    assert caught.value.code is ErrorCode.PREFLIGHT_FAILED
    assert caught.value.data == {
        "check": "harness_installed",
        "hint": "the daemon can't start claude: install it, or put it on the PATH that the daemon "
        "is started with",
    }
    assert "fictitious text" not in str(caught.value)


# The checks of the fetched source


class Driver:
    """Handles every URL. ``fetch`` records the URL, writes one file and then calls ``then``."""

    def __init__(self, then=lambda work: None):
        self.fetched = []
        self._then = then

    def handles(self, url):
        return True

    def fetch(self, url, dest):
        self.fetched.append(url)
        (dest / "files").mkdir()
        (dest / "files/app.py").write_text("x = 1\n")
        self._then(dest)
        return FetchResult(dest / "meta.json", dest / "diff.patch", dest / "files")


def _raiser(error):
    def then(work):
        raise error

    return then


@pytest.fixture
def task_dir(tmp_path):
    folder = tmp_path / "tasks/1"
    folder.mkdir(parents=True)
    return folder


@pytest.fixture
def outside(tmp_path):
    """A folder outside the task, that holds a repository."""
    (tmp_path / "outside/.git").mkdir(parents=True)
    (tmp_path / "outside/.git/config").write_text("outside\n")
    return tmp_path / "outside"


def _tree(folder):
    """Every entry under ``folder``: a file's content, a symlink's target, None for a folder."""
    tree = {}
    for path in folder.rglob("*"):
        name = path.relative_to(folder).as_posix()
        if path.is_symlink():
            tree[name] = os.readlink(path)
        else:
            tree[name] = None if path.is_dir() else path.read_bytes()
    return tree


def _checks(*drivers):
    """Both checks, with these drivers, or with the registered ones if there are none."""
    fetch = partial(fetch_source, drivers=drivers) if drivers else fetch_source
    return Preflight([fetch, no_git_in_work])


def _fetch(task_dir, *drivers, url=URL):
    return fetch_source(replace(TASK, source=url), task_dir, drivers=drivers)


def _tick(home, checks, url=URL):
    """Dispatch a task for ``url`` and tick again an hour later. Returns the task and its audit.

    If it failed, it was for good: it has no attempt or lease, and was not requeued.
    """
    clock = FakeClock(1_800_000_000)
    spawner = FakeSpawner(clock)
    with closing(db.connect(home / "evalwright.db")) as conn:
        db.migrate(conn)
        store = SqliteStore(conn, clock)
        task_id = store.insert_task(
            owner="user",
            class_="mr_review",
            template="mr",
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=TaskLabel.PUBLIC,
            source=url,
        )
        assert task_id == 1  # so its folder is task_dir
        scheduler = Scheduler(
            conn,
            clock,
            load(home),
            checks,
            spawner,
            choose_endpoint=lambda task: "fake",
            endpoint_allows=lambda endpoint, task: True,
            harness="fake",
            harness_version=lambda: "1",
            rng=random.Random(0).randbytes,
        )
        scheduler.tick()
        clock.advance(3600)
        scheduler.tick()
        task = store.get_task(task_id)
        if task.state is TaskState.FAILED:
            for table in ("attempts", "leases", "identities"):
                assert conn.execute(f"SELECT * FROM {table}").fetchall() == []
            assert spawner.spawns == []
        audit = conn.execute("SELECT action, meta FROM audit ORDER BY seq").fetchall()
        return task, [(action, json.loads(meta)) for action, meta in audit]


def _assert_fails(home, task_dir, checks, name, url=URL):
    """The pipeline raises ``PREFLIGHT_FAILED`` for ``name``, and the scheduler fails the task."""
    with pytest.raises(EvalwrightError) as caught:
        checks.run(replace(TASK, source=url), task_dir)
    assert caught.value.code is ErrorCode.PREFLIGHT_FAILED
    assert caught.value.data["check"] == name
    hint = caught.value.data["hint"]
    assert hint and MARKER not in hint and str(home) not in hint

    task, audit = _tick(home, checks, url)
    assert (task.state, task.fail_code) == ("failed", "PREFLIGHT_FAILED")
    assert task.fail_reason == f"{name}: {hint}"
    assert audit == [
        ("preflight_started", {}),
        ("preflight_failed", {"check": name, "code": "PREFLIGHT_FAILED"}),
    ]


def test_a_fixture_is_fetched_into_the_work_folder(tmp_path, task_dir):
    task, _ = _tick(tmp_path, _checks())
    assert task.state is TaskState.RUNNING
    work = task_dir / "work"
    assert {path.name for path in work.iterdir()} == {"meta.json", "diff.patch", "files"}
    assert (work / "meta.json").read_bytes() == (FIXTURE / "pr.json").read_bytes()
    assert (work / "diff.patch").read_bytes() == (FIXTURE / "diff.patch").read_bytes()
    assert _tree(work / "files") == _tree(FIXTURE / "files") != {}


@pytest.mark.parametrize(
    ("error", "name"),
    [
        (EvalwrightError(ErrorCode.PREFLIGHT_FAILED, MARKER), "fetch_source"),
        (OSError(MARKER), "fetch_source"),
        (
            EvalwrightError(ErrorCode.PREFLIGHT_FAILED, MARKER, {"hint": MARKER}),
            "fetch_source",
        ),
        (
            EvalwrightError(ErrorCode.PREFLIGHT_FAILED, MARKER, {"check": "fixture_manifest"}),
            "fixture_manifest",
        ),
        (
            EvalwrightError(ErrorCode.PREFLIGHT_FAILED, MARKER, {"check": 7}),
            "fetch_source",
        ),
        (
            EvalwrightError(ErrorCode.PREFLIGHT_FAILED, MARKER, {"check": ""}),
            "fetch_source",
        ),
        (
            EvalwrightError(
                ErrorCode.PREFLIGHT_FAILED, MARKER, {"check": f"https://example.com/{MARKER}"}
            ),
            "fetch_source",
        ),
        (
            EvalwrightError(ErrorCode.PREFLIGHT_FAILED, MARKER, {"check": "x\udcff"}),
            "fetch_source",
        ),
    ],
    ids=[
        "no-data",
        "os-error",
        "no-check",
        "names-its-check",
        "number",
        "empty",
        "url",
        "lone-surrogate",
    ],
)
def test_a_failed_fetch_fails_the_task(tmp_path, task_dir, error, name):
    _assert_fails(tmp_path, task_dir, _checks(Driver(_raiser(error))), name)


@pytest.mark.parametrize(
    ("data", "name", "hint"),
    [
        ({"check": "source_login", "hint": "sign in again"}, "source_login", "sign in again"),
        ({"check": "source_login"}, "source_login", FETCH_HINT),
        ({"check": "source_login", "hint": ""}, "source_login", FETCH_HINT),
        ({"check": "source_login", "hint": 7}, "source_login", FETCH_HINT),
        ({"hint": MARKER}, "fetch_source", FETCH_HINT),
        ({"check": f"not a name: {MARKER}", "hint": MARKER}, "fetch_source", FETCH_HINT),
        (None, "fetch_source", FETCH_HINT),
    ],
    ids=["both", "no-hint", "empty-hint", "number", "no-check", "bad-check", "no-data"],
)
def test_the_hint_of_a_driver_is_passed_on_with_its_check(task_dir, data, name, hint):
    error = EvalwrightError(ErrorCode.PREFLIGHT_FAILED, MARKER, data)
    assert _fetch(task_dir, Driver(_raiser(error))) == Check(False, name, hint)


def test_a_fixture_with_a_changed_file_fails_the_task_with_the_hint(tmp_path, task_dir):
    root = tmp_path / "fixtures"
    shutil.copytree(FIXTURE, root / FIXTURE.name)
    shutil.copy(FIXTURE.parent / "manifest.json", root)
    (root / FIXTURE.name / "diff.patch").write_text(MARKER)
    task, audit = _tick(tmp_path, _checks(FixtureDriver(root)))
    assert (task.state, task.fail_code) == ("failed", "PREFLIGHT_FAILED")
    assert task.fail_reason == (
        "fixture_manifest: mr-none-check/diff.patch doesn't match its sha256 in manifest.json"
    )
    assert audit[-1] == (
        "preflight_failed",
        {"check": "fixture_manifest", "code": "PREFLIGHT_FAILED"},
    )


def test_a_bug_in_a_driver_is_raised(task_dir):
    with pytest.raises(ValueError, match=MARKER):
        _fetch(task_dir, Driver(_raiser(ValueError(MARKER))))


def test_a_retry_starts_from_a_clean_work_folder(task_dir, outside):
    for name in ("artifacts", "run"):
        (task_dir / name).mkdir()
        (task_dir / name / "kept.txt").write_text("kept\n")
    task, checks, work = replace(TASK, source=URL), _checks(), task_dir / "work"
    checks.run(task, task_dir)
    first = _tree(task_dir)

    (work / "extra.txt").write_text("extra\n")
    (work / "tmp/sub").mkdir(parents=True)
    (work / "tmp/sub/extra.txt").write_text("extra\n")
    (work / "files/linked").symlink_to(outside)
    (work / "files/src/greet.py").write_text("changed\n")
    before = _tree(outside)
    checks.run(task, task_dir)

    assert _tree(task_dir) == first
    assert _tree(outside) == before


def test_a_linked_work_folder_is_not_fetched_into(tmp_path, task_dir, outside):
    (task_dir / "work").symlink_to(outside)
    before = _tree(outside)
    driver = Driver()
    _assert_fails(tmp_path, task_dir, _checks(driver), "fetch_source")
    assert driver.fetched == []
    assert _tree(outside) == before


@pytest.mark.parametrize("error", [OSError(MARKER), RecursionError(MARKER)], ids=["os", "deep"])
def test_nothing_is_fetched_if_the_work_folder_cannot_be_emptied(task_dir, monkeypatch, error):
    monkeypatch.setattr(preflight, "empty_work_folder", _raiser(error))
    driver = Driver()
    check = _fetch(task_dir, driver)
    assert (check.ok, check.name) == (False, "fetch_source")
    assert MARKER not in check.hint
    assert driver.fetched == []


def test_the_fixture_driver_is_not_selected_for_another_url(tmp_path, task_dir, monkeypatch):
    fetched = []
    monkeypatch.setattr(FixtureDriver, "fetch", lambda self, url, dest: fetched.append(url))
    _assert_fails(tmp_path, task_dir, _checks(), "fetch_source", OTHER_URL)
    assert fetched == []


def test_a_task_without_a_source_fails(task_dir):
    driver = Driver()
    check = _fetch(task_dir, driver, url=None)
    assert (check.ok, check.name) == (False, "fetch_source")
    assert driver.fetched == []


def test_the_first_driver_that_handles_the_url_is_used(task_dir):
    fixtures, first, second = FixtureDriver(FIXTURE.parent), Driver(), Driver()
    assert _fetch(task_dir, fixtures, first, second, url=OTHER_URL).ok is True
    assert (first.fetched, second.fetched) == ([OTHER_URL], [])


def _git_folder(work):
    (work / "files/sub/.git").mkdir(parents=True)


def _git_file(work):
    (work / "files/sub").mkdir()
    (work / "files/sub/.git").write_text("gitdir: elsewhere\n")


def _git_link(work):
    (work / ".git").symlink_to("files")


def _dangling_git_link(work):
    (work / ".git").symlink_to("nowhere")


def _upper_case_git_folder(work):
    (work / ".GIT").mkdir()


@pytest.mark.parametrize(
    "plant", [_git_folder, _git_file, _git_link, _dangling_git_link, _upper_case_git_folder]
)
def test_a_git_entry_in_the_source_fails_the_task(tmp_path, task_dir, plant):
    _assert_fails(tmp_path, task_dir, _checks(Driver(plant)), "no_git_in_work")


GIT_ENTRY_HINT = "the source holds a .git entry"
GIT_FOLDER_HINT = "the change holds a git repository made of ordinary files"


def _git_check(task_dir, *names):
    """Check a work folder with these entries. A name that ends with a slash is a folder's."""
    for name in names:
        path = task_dir / "work" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if name.endswith("/"):
            path.mkdir()
        else:
            path.write_text(MARKER)
    return no_git_in_work(TASK, task_dir)


@pytest.mark.parametrize("folder", ["", "files/", f"files/{MARKER}/b/"])
@pytest.mark.parametrize(
    "names",
    [
        ["HEAD", "objects/", "refs/"],
        ["HEAD", "commondir"],
        ["HEAD/", "objects", "refs"],
        ["HEAD/", "commondir/"],
        ["head", "Objects/", "REFS/"],
        ["Head", "CommonDir"],
        ["HE\u200cAD", "objects/", "refs/"],
        ["HEAD", "obj\u200cects/", "refs/"],
        ["HEAD", "objects/", "refs\u200c/"],
        ["HEAD", "\u200ccommondir"],
    ],
)
def test_a_folder_that_git_takes_for_a_repository_fails_the_git_check(task_dir, folder, names):
    check = _git_check(task_dir, *(folder + name for name in names))
    assert check == Check(False, "no_git_in_work", GIT_FOLDER_HINT)


def test_a_repository_of_ordinary_files_fails_the_task(tmp_path, task_dir):
    def plant(work):
        for name in ("objects", "refs"):
            (work / "files" / name).mkdir()
        (work / "files/HEAD").write_text("ref: refs/heads/main\n")

    _assert_fails(tmp_path, task_dir, _checks(Driver(plant)), "no_git_in_work")


@pytest.mark.parametrize("name", ["HEAD", "objects", "refs"])
def test_a_symlink_counts_as_a_part_of_a_repository(task_dir, name):
    _git_check(task_dir, *({"HEAD", "objects", "refs"} - {name}))
    (task_dir / "work" / name).symlink_to("nowhere")
    assert no_git_in_work(TASK, task_dir).hint == GIT_FOLDER_HINT


@pytest.mark.parametrize("code", [0x200C, 0x200F, 0x202A, 0x202E, 0x206A, 0x206F, 0xFEFF], ids=hex)
def test_characters_that_hfs_ignores_do_not_hide_a_git_entry(task_dir, code):
    check = _git_check(task_dir, f"files/.g{chr(code)}it/config")
    assert check == Check(False, "no_git_in_work", GIT_ENTRY_HINT)


@pytest.mark.parametrize("code", [0x200B, 0x2010, 0x2029, 0x202F, 0x2069, 0x2070], ids=hex)
def test_characters_that_hfs_keeps_make_another_name(task_dir, code):
    assert _git_check(task_dir, f"files/.g{chr(code)}it").ok is True


@pytest.mark.parametrize(
    "names",
    [
        ["HEAD"],
        ["objects/", "refs/"],
        ["commondir"],
        ["commondir", "objects/", "refs/"],
        ["HEAD", "objects/"],
        ["HEAD", "refs/"],
        ["HEAD", "sub/objects/", "sub/refs/"],
        ["HEAD", "objects/", "objects/refs/"],
        ["HEAD", "sub/commondir"],
        ["sub/HEAD", "objects/", "refs/"],
        ["HEAD.txt", "objects/", "refs/"],
    ],
)
def test_a_part_of_a_repository_passes(task_dir, names):
    check = _git_check(task_dir, *(f"files/{name}" for name in names))
    assert check == Check(True, "no_git_in_work", "")


def test_the_walk_for_git_follows_no_symlink(task_dir, outside):
    driver = Driver(lambda work: (work / "linked").symlink_to(outside))
    assert _fetch(task_dir, driver).ok is True
    assert (task_dir / "work/linked/.git").is_dir()  # so following it would find one
    assert no_git_in_work(TASK, task_dir) == Check(True, "no_git_in_work", "")


def _make_no_work(work, target):
    pass


def _make_linked_work(work, target):
    target.mkdir()
    work.symlink_to(target)


@pytest.mark.parametrize("make", [_make_no_work, _make_linked_work])
def test_a_work_folder_that_cannot_be_walked_fails_the_git_check(tmp_path, task_dir, make):
    make(task_dir / "work", tmp_path / "elsewhere")
    check = no_git_in_work(TASK, task_dir)
    assert (check.ok, check.name) == (False, "no_git_in_work")
    assert str(tmp_path) not in check.hint


def test_a_folder_that_cannot_be_read_fails_the_git_check(task_dir, monkeypatch):
    locked = task_dir / "work/locked"
    locked.mkdir(parents=True)
    scandir = os.scandir

    def refuse(path):
        if Path(path) == locked:
            raise PermissionError(MARKER)
        return scandir(path)

    monkeypatch.setattr(os, "scandir", refuse)
    check = no_git_in_work(TASK, task_dir)
    assert (check.ok, check.name) == (False, "no_git_in_work")
    assert MARKER not in check.hint


class _UntypedEntry:
    """An entry of a listing without types, in a folder where a ``stat`` is refused."""

    def __init__(self, entry):
        self.name, self.path = entry.name, entry.path

    def is_dir(self, *, follow_symlinks=True):
        raise PermissionError(MARKER)


class _Listing:
    """Stands in for what ``os.scandir`` returns: an iterator that is a context manager."""

    def __init__(self, entries):
        self._entries = iter(entries)

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._entries)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return None


def test_an_entry_whose_type_cannot_be_read_fails_the_git_check(task_dir, monkeypatch):
    locked = task_dir / "work/locked"
    (locked / "sub/.git").mkdir(parents=True)  # not visible: sub can't be told to be a folder
    scandir = os.scandir

    def untyped(path):
        if Path(path) != locked:
            return scandir(path)
        with scandir(path) as entries:
            return _Listing([_UntypedEntry(entry) for entry in entries])

    monkeypatch.setattr(os, "scandir", untyped)
    check = no_git_in_work(TASK, task_dir)
    assert (check.ok, check.name) == (False, "no_git_in_work")
    assert check.hint and MARKER not in check.hint
