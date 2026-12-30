"""``task.add`` on the daemon's socket (SPEC.md#task-lifecycle, SPEC.md#labels-and-endpoints)."""

import hashlib
import inspect
import json
import os
import shutil
import sqlite3
import stat
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from drivers.git_host import HttpsHost
from task_daemon import FIXTURE_URL, FIXTURES, NOW, fixture_driver, serve

from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel
from evalwright.daemon import tasks
from evalwright.daemon.identities import issue_tokens
from evalwright.daemon.preflight import fetch_source
from evalwright.daemon.server import Daemon
from evalwright.drivers import registry
from evalwright.drivers.commands import Commands
from evalwright.drivers.fake import FakeDriver, FakeSource
from evalwright.drivers.fixture import FixtureDriver
from evalwright.drivers.registry import DRIVERS
from evalwright.store import db
from evalwright.store.repo import transaction

FORBIDDEN_SCOPE = 1001
INVALID_STATE = 1007
INVALID_PARAMS = -32602

MARKER = "marker-51c9"
TEXT = f"{MARKER} Größe\r\nsecond line"
MR = {"class": "mr_review", "template": "mr", "source": FIXTURE_URL}
OTHER_URL = "https://example.com/x/y/pull/1"
HOST_MATCH = {"host": "EXAMPLE.*"}  # matches the host of OTHER_URL


@pytest.fixture
def daemon(short_tmp):
    with serve(short_tmp) as running:
        yield running


@pytest.fixture
def conn(short_tmp):
    """A migrated database in a home with an empty ``tasks`` folder, and no daemon."""
    (short_tmp / "tasks").mkdir()
    with closing(db.connect(short_tmp / "evalwright.db")) as connection:
        db.migrate(connection)
        yield connection


def _fake_driver(visibility):
    source = FakeSource("t", "b", "main", "topic", (), "", {}, visibility)
    return FakeDriver({OTHER_URL: source})


def _rows(daemon, sql):
    return daemon.conn.execute(sql).fetchall()


def _stored_values(daemon):
    """Every value in every table."""
    names = [name for (name,) in _rows(daemon, "SELECT name FROM sqlite_master WHERE type='table'")]
    assert {"tasks", "labels", "audit"} <= set(names)
    return [
        value for name in names for row in _rows(daemon, f"SELECT * FROM {name}") for value in row
    ]


def _entries(path):
    """What is at ``path``: a file's bytes, a symlink's target or a folder's entries by name."""
    if path.is_symlink():
        return ("symlink", os.readlink(path))
    if path.is_dir():
        return {child.name: _entries(child) for child in path.iterdir()}
    return path.read_bytes()


def _folders(home):
    return sorted(path.name for path in (home / "tasks").iterdir())


def _assert_nothing_added(daemon):
    assert _rows(daemon, "SELECT * FROM tasks") == []
    assert _rows(daemon, "SELECT * FROM labels") == []
    assert _folders(daemon.config.home) == []


# A task that is added


def test_a_fixture_task_is_queued_as_public(daemon):
    result = daemon.call("task.add", **MR)["result"]
    assert result.keys() == {"task_id", "label"}
    assert result["label"] == "public"
    [row] = _rows(
        daemon,
        "SELECT id, owner, class, template, source, source_key, state, label, created_at "
        "FROM tasks",
    )
    task = (result["task_id"], "user", "mr_review", "mr", FIXTURE_URL, FIXTURE_URL)
    assert row == (*task, "queued", "public", NOW)


def test_the_spec_is_a_file_that_the_row_points_to(daemon):
    task_id = daemon.call("task.add", **MR, text=TEXT)["result"]["task_id"]
    spec = daemon.task_dir(task_id) / "spec.md"
    assert spec.read_bytes() == TEXT.encode()
    task = daemon.store.get_task(task_id)
    assert Path(task.spec_path) == spec
    assert task.spec_sha256 == hashlib.sha256(spec.read_bytes()).hexdigest()
    assert stat.S_IMODE(spec.parent.stat().st_mode) == 0o700


def test_only_the_owner_can_read_the_spec_whatever_the_umask(short_tmp, conn):
    before = os.umask(0)
    try:
        tasks.add_task(conn, FakeClock(NOW), short_tmp, MR, owner="user", rules=())
    finally:
        os.umask(before)
    folder = short_tmp / "tasks" / "1"
    assert stat.S_IMODE((folder / "spec.md").stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_the_spec_and_its_folders_are_synced_before_the_commit(short_tmp, conn, monkeypatch):
    synced = []

    def fsync(fd):
        status = os.fstat(fd)
        size = status.st_size if stat.S_ISREG(status.st_mode) else None
        synced.append((status.st_ino, size, conn.in_transaction))

    monkeypatch.setattr(tasks.os, "fsync", fsync)
    tasks.add_task(conn, FakeClock(NOW), short_tmp, MR | {"text": TEXT}, owner="user", rules=())

    folder = short_tmp / "tasks" / "1"
    assert synced == [
        ((folder / "spec.md").stat().st_ino, len(TEXT.encode()), True),
        (folder.stat().st_ino, None, True),
        (folder.parent.stat().st_ino, None, True),
    ]


def test_without_a_text_the_spec_is_empty(daemon):
    task_id = daemon.call("task.add", **MR)["result"]["task_id"]
    assert (daemon.task_dir(task_id) / "spec.md").read_bytes() == b""
    assert daemon.store.get_task(task_id).spec_sha256 == hashlib.sha256(b"").hexdigest()


def test_the_store_never_holds_the_text(daemon):
    daemon.call("task.add", **MR, text=TEXT)
    values = _stored_values(daemon)
    assert FIXTURE_URL in values  # so the scan does see what was added
    assert [value for value in values if MARKER in str(value)] == []


def test_it_writes_one_label_row_and_two_audit_rows(daemon):
    result = daemon.call("task.add", **MR)["result"]
    task_id = result["task_id"]
    columns = "task_id, from_label, to_label, reason, rule, approval_id, at"
    assert _rows(daemon, f"SELECT {columns} FROM labels") == [
        (task_id, None, result["label"], "derived", "proof:public", None, NOW)
    ]
    assert daemon.audit() == [
        (NOW, task_id, "user", "queued", {}),
        (NOW, task_id, "user", "label_set", {"label": "public", "rule": "proof:public"}),
    ]


def test_each_task_gets_its_own_folder(daemon):
    ids = [daemon.call("task.add", **MR, text=text)["result"]["task_id"] for text in ("a", "b")]
    assert len(set(ids)) == 2
    assert [(daemon.task_dir(i) / "spec.md").read_text() for i in ids] == ["a", "b"]


def test_a_task_is_still_there_when_the_home_is_served_again(short_tmp):
    with serve(short_tmp) as daemon:
        first = daemon.call("task.add", **MR, text="a")["result"]["task_id"]
    with serve(short_tmp) as daemon:
        assert daemon.store.get_task(first).source == FIXTURE_URL
        assert (daemon.task_dir(first) / "spec.md").read_text() == "a"
        assert daemon.call("task.add", **MR)["result"]["task_id"] != first


@pytest.mark.parametrize("partial", [None, b"", b"an older text, cut o"], ids=ascii)
def test_a_leftover_folder_is_replaced(daemon, partial):
    first = daemon.call("task.add", **MR)["result"]["task_id"]
    leftover = daemon.task_dir(first + 1)
    leftover.mkdir()
    if partial is not None:
        (leftover / "spec.md").write_bytes(partial)

    result = daemon.call("task.add", **MR, text="new")["result"]

    assert result == {"task_id": first + 1, "label": "public"}
    assert _entries(leftover) == {"spec.md": b"new"}
    assert stat.S_IMODE(leftover.stat().st_mode) == 0o700
    assert daemon.store.get_task(first + 1).spec_sha256 == hashlib.sha256(b"new").hexdigest()


@pytest.mark.parametrize("visibility", ["private", "unknown"])
def test_a_source_not_proven_public_is_private(short_tmp, visibility):
    with serve(short_tmp, drivers=[_fake_driver(visibility)]) as daemon:
        result = daemon.call("task.add", **MR | {"source": OTHER_URL})["result"]
        assert result["label"] == "private"
        assert _rows(daemon, "SELECT label FROM tasks") == [("private",)]
        assert _rows(daemon, "SELECT to_label, rule FROM labels") == [("private", "unknown")]


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError(MARKER),
        EvalwrightError(ErrorCode.PREFLIGHT_FAILED, MARKER, {"check": MARKER, "hint": MARKER}),
    ],
    ids=["bug", "evalwright-error"],
)
def test_a_driver_that_raises_makes_the_task_private(short_tmp, monkeypatch, capsys, error):
    driver = _fake_driver("public")

    def visibility(url):
        raise error

    monkeypatch.setattr(driver, "visibility", visibility)
    with serve(short_tmp, drivers=[driver]) as daemon:
        response = daemon.call("task.add", **MR | {"source": OTHER_URL})
        assert response["result"]["label"] == "private"
        assert _rows(daemon, "SELECT label FROM tasks") == [("private",)]
        assert _rows(daemon, "SELECT to_label, rule FROM labels") == [("private", "unknown")]
        assert MARKER not in str(response)
        assert [value for value in _stored_values(daemon) if MARKER in str(value)] == []
    assert MARKER not in capsys.readouterr().err


def test_the_first_driver_that_handles_the_source_decides(short_tmp):
    drivers = [fixture_driver(), _fake_driver("private"), _fake_driver("public")]
    with serve(short_tmp, drivers=drivers) as daemon:
        result = daemon.call("task.add", **MR | {"source": OTHER_URL})["result"]
        assert result["label"] == "private"


class _TwoSpellings(FakeDriver):
    """Handles each URL with a slash at its end too. Records the URLs ``visibility`` gets."""

    def __init__(self, fixtures):
        super().__init__(fixtures)
        self.asked = []

    def handles(self, url):
        return super().handles(url.removesuffix("/"))

    def canonical(self, url):
        return super().canonical(url.removesuffix("/"))

    def visibility(self, url):
        self.asked.append(url)
        return super().visibility(url)


def test_both_spellings_of_a_source_are_stored_as_the_canonical_one(short_tmp):
    source = FakeSource("t", "b", "main", "topic", (), "", {}, "public")
    driver = _TwoSpellings({OTHER_URL: source})
    with serve(short_tmp, drivers=[driver]) as daemon:
        for spelling in (OTHER_URL, f"{OTHER_URL}/"):
            result = daemon.call("task.add", **MR | {"source": spelling})["result"]
            assert result["label"] == "public"
        stored = _rows(daemon, "SELECT source, source_key FROM tasks")
    assert stored == [(OTHER_URL, OTHER_URL)] * 2
    assert driver.asked == [OTHER_URL] * 2


def test_a_driver_that_may_use_the_network_is_not_probed(short_tmp, monkeypatch):
    driver = _fake_driver("public")
    probed = []

    def probe(url):
        probed.append(url)
        raise RuntimeError(MARKER)

    monkeypatch.setattr(driver, "probe", probe)
    with serve(short_tmp, drivers=[fixture_driver(), driver]) as daemon:
        response = daemon.call("task.add", **MR | {"source": OTHER_URL})
        assert response["result"]["label"] == "public"
    assert probed == []


def test_the_preflight_still_checks_a_fixture_that_was_fine_when_added(short_tmp, tmp_path):
    root = shutil.copytree(FIXTURES, tmp_path / "fixtures")
    driver = FixtureDriver(root)
    with serve(short_tmp, drivers=[driver]) as daemon:
        task_id = daemon.call("task.add", **MR)["result"]["task_id"]
        (root / "mr-none-check/files/README.md").write_text("changed\n")
        check = fetch_source(
            daemon.store.get_task(task_id), daemon.task_dir(task_id), drivers=[driver]
        )
    assert (check.ok, check.name) == (False, "fixture_manifest")


def _write_rules(home, *rules):
    """Write a config with these label rules, each an ID, a ``match`` and a label."""
    rules = [{"id": id_, "match": match, "label": label} for id_, match, label in rules]
    # JSON is YAML too.
    (home / "config.yaml").write_text(json.dumps({"labels": {"rules": rules}}), encoding="utf-8")


def _recording_driver(visibility):
    return _TwoSpellings({OTHER_URL: FakeSource("t", "b", "main", "topic", (), "", {}, visibility)})


def _assert_labelled(daemon, result, label, rule):
    """The answer, the task, its label row and its audit row all say the same."""
    task_id = result["task_id"]
    assert result["label"] == label
    assert _rows(daemon, "SELECT id, label FROM tasks") == [(task_id, label)]
    assert _rows(daemon, "SELECT task_id, to_label, rule FROM labels") == [(task_id, label, rule)]
    assert daemon.audit()[-1] == (NOW, task_id, "user", "label_set", {"label": label, "rule": rule})


@pytest.mark.parametrize("label", ["work_confidential", "private"])
def test_a_matching_host_rule_decides_and_the_driver_is_not_asked(short_tmp, label):
    _write_rules(short_tmp, ("other", {"host": "*.test"}, "private"), ("ours", HOST_MATCH, label))
    driver = _recording_driver("public")
    with serve(short_tmp, drivers=[driver]) as daemon:
        result = daemon.call("task.add", **MR | {"source": OTHER_URL})["result"]
        _assert_labelled(daemon, result, label, "ours")
    assert driver.asked == []


@pytest.mark.parametrize(
    ("visibility", "label", "rule"),
    [("public", "public", "proof:public"), ("private", "private", "unknown")],
)
@pytest.mark.parametrize(
    "unused",
    [
        ("other-host", {"host": "*.test"}, "work_confidential"),
        ("public-label", {"host": "*"}, "public"),
        ("with-a-path", {"path": "**"}, "work_confidential"),
    ],
    ids=lambda unused: unused[0],
)
def test_without_a_match_the_driver_is_asked_once(short_tmp, unused, visibility, label, rule):
    _write_rules(short_tmp, unused)
    driver = _recording_driver(visibility)
    with serve(short_tmp, drivers=[driver]) as daemon:
        result = daemon.call("task.add", **MR | {"source": OTHER_URL})["result"]
        _assert_labelled(daemon, result, label, rule)
    assert driver.asked == [OTHER_URL]


def test_a_fixture_has_no_host_for_a_rule_to_match(short_tmp):
    _write_rules(short_tmp, ("every-host", {"host": "*"}, "private"))
    with serve(short_tmp) as daemon:
        result = daemon.call("task.add", **MR)["result"]
        _assert_labelled(daemon, result, "public", "proof:public")


def test_the_rules_are_those_the_daemon_started_with(short_tmp):
    _write_rules(short_tmp, ("before", HOST_MATCH, "work_confidential"))
    with serve(short_tmp, drivers=[_fake_driver("public")]) as daemon:
        _write_rules(short_tmp, ("after", HOST_MATCH, "private"))
        result = daemon.call("task.add", **MR | {"source": OTHER_URL})["result"]
        _assert_labelled(daemon, result, "work_confidential", "before")


@pytest.mark.parametrize("function", [tasks.add_task, Daemon])
def test_the_drivers_are_those_of_preflight_by_default(function):
    assert inspect.signature(function).parameters["drivers"].default is DRIVERS


# A merge request


GITLAB = "gitlab.example.test"
PROJECT_URL = f"https://{GITLAB}/fox-team/{MARKER}"


@pytest.fixture
def started(monkeypatch):
    """The arguments of every process that is started."""
    started = []
    real_init = subprocess.Popen.__init__

    def init(self, args, *rest, **options):
        started.append(args)
        real_init(self, args, *rest, **options)

    monkeypatch.setattr(subprocess.Popen, "__init__", init)
    return started


def _serve_gitlab(home, hosts=(GITLAB,), **config):
    """Serve on ``home`` with the drivers of a config that has these GitLab hosts."""
    config = {"drivers": {"gitlab": {"hosts": list(hosts)}}} | config
    (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")  # JSON is YAML too
    https = Commands(os.environ, transport="https")
    return serve(home, drivers=registry.drivers(load(home), Commands(os.environ), https))


HOST_RULE = {"id": "ours", "match": {"host": GITLAB}, "label": "work_confidential"}


@pytest.mark.parametrize(
    ("rules", "label", "rule"),
    [([HOST_RULE], "work_confidential", "ours"), ([], "private", "unknown")],
    ids=["rule", "no-rule"],
)
def test_a_merge_request_is_added_without_a_process_or_an_endpoint(
    short_tmp, started, rules, label, rule
):
    project = f"fox-team/{MARKER}/-/merge_requests/7"
    canonical = f"https://{GITLAB}/{project}?target=main"
    spelling = f"https://{GITLAB.upper()}/{project}/diffs?tab=x&target=main#note_1"
    # The one endpoint of the default config allows neither label.
    with _serve_gitlab(short_tmp, labels={"rules": rules}) as daemon:
        result = daemon.call("task.add", **MR | {"source": spelling})["result"]
        _assert_labelled(daemon, result, label, rule)
        assert _rows(daemon, "SELECT source, source_key, state FROM tasks") == [
            (canonical, canonical, "queued")
        ]
        others = [value for value in _stored_values(daemon) if MARKER in str(value)]
        assert others == [canonical] * 2
    assert started == []


@pytest.mark.parametrize("hosts", [(), (GITLAB,)], ids=["no-hosts", "a-host"])
@pytest.mark.parametrize(
    "source",
    [
        f"https://code.example.test/fox-team/{MARKER}/-/merge_requests/7",
        f"{PROJECT_URL}/-/issues/7",
        PROJECT_URL,
        MARKER,
    ],
    ids=["other-host", "issue", "project", "no-url"],
)
def test_a_source_that_no_driver_handles_has_one_fixed_message(short_tmp, started, hosts, source):
    with _serve_gitlab(short_tmp, hosts) as daemon:
        response = daemon.call("task.add", **MR | {"source": source})
        assert response["error"] == {
            "code": INVALID_PARAMS,
            "message": "no driver handles the source: use fixture://<name>, "
            "the URL of a pull request on github.com, "
            "or of a merge request on a host in drivers.gitlab.hosts",
        }
        _assert_nothing_added(daemon)
        assert daemon.audit() == []
    assert started == []


# A pull request on GitHub


PULL_URL = "https://github.com/fox-team/brown-fox/pull/7"


@pytest.fixture
def github(tmp_path):
    """The stand-in for github.com, with the pull request of ``PULL_URL``."""
    host = HttpsHost(tmp_path / "host")
    host.pull_request("fox-team/brown-fox")
    return host


def _serve_github(home, github):
    https = Commands(github.environ, poll_s=0.01, transport="https")
    return serve(home, drivers=registry.drivers(load(home), https=https))


def test_a_pull_request_is_public_after_a_probe_and_a_proof(short_tmp, github):
    with _serve_github(short_tmp, github) as daemon:
        result = daemon.call("task.add", **MR | {"source": f"{PULL_URL}/files"})["result"]
        _assert_labelled(daemon, result, "public", "proof:public")
        assert _rows(daemon, "SELECT source, source_key FROM tasks") == [(PULL_URL, PULL_URL)]
    probe, proof = github.calls
    assert "--symref" in probe.args
    assert proof.args[-3:] == ["ls-remote", "--heads", github.url("fox-team/brown-fox")]


@pytest.mark.parametrize("label", ["work_confidential", "private"])
def test_with_a_host_rule_a_pull_request_is_only_probed(short_tmp, github, label):
    _write_rules(short_tmp, ("ours", {"host": "GitHub.com"}, label))
    with _serve_github(short_tmp, github) as daemon:
        result = daemon.call("task.add", **MR | {"source": PULL_URL})["result"]
        _assert_labelled(daemon, result, label, "ours")
    (probe,) = github.calls
    assert "--symref" in probe.args


@pytest.mark.parametrize("rules", [[], [("ours", {"host": "github.com"}, "private")]], ids=len)
def test_a_pull_request_that_cannot_be_read_adds_nothing(short_tmp, github, rules):
    _write_rules(short_tmp, *rules)
    with _serve_github(short_tmp, github) as daemon:
        response = daemon.call("task.add", **MR | {"source": PULL_URL.replace("/7", "/8")})
        assert response["error"] == {
            "code": INVALID_PARAMS,
            "message": "the pull request can't be read: no such pull request",
        }
        _assert_nothing_added(daemon)
        assert daemon.audit() == []
    assert github.asks == ["ls-remote"]


def test_invalid_params_are_refused_before_github_is_asked(short_tmp, github):
    with _serve_github(short_tmp, github) as daemon:
        response = daemon.call("task.add", **MR | {"source": PULL_URL, "text": 7})
        assert response["error"]["code"] == INVALID_PARAMS
    assert github.calls == []


# A task that is refused


@pytest.mark.parametrize(
    "changed",
    [
        {"class": "research"},
        {"class": None},
        {"class": ["mr_review"]},
        {"template": "plan"},
        {"template": None},
        {"source": OTHER_URL},
        {"source": None},
        {"source": 7},
        {"source": ""},
        {"text": 7},
        {"text": "\ud800"},
    ],
    ids=ascii,
)
def test_invalid_params_add_nothing(daemon, changed):
    response = daemon.call("task.add", **MR | changed)
    assert response["error"]["code"] == INVALID_PARAMS
    _assert_nothing_added(daemon)
    assert daemon.audit() == []


def _assert_fixture_refused(daemon, source, hint):
    response = daemon.call("task.add", **MR | {"source": source})
    message = f"the fixture can't be served: {hint}"
    assert response["error"] == {"code": INVALID_PARAMS, "message": message}
    _assert_nothing_added(daemon)
    assert daemon.audit() == []


def test_a_fixture_that_is_not_there_adds_nothing(daemon):
    hint = "there is no fixture folder named no-such-fixture"
    _assert_fixture_refused(daemon, "fixture://no-such-fixture", hint)


def test_a_fixture_with_a_changed_file_adds_nothing(short_tmp, tmp_path):
    root = shutil.copytree(FIXTURES, tmp_path / "fixtures")
    (root / "mr-none-check/files/README.md").write_text("changed\n")
    hint = "mr-none-check/files/README.md doesn't match its sha256 in manifest.json"
    with serve(short_tmp, drivers=[FixtureDriver(root)]) as daemon:
        _assert_fixture_refused(daemon, FIXTURE_URL, hint)


@pytest.mark.parametrize("missing", ["class", "template", "source"])
def test_a_missing_param_adds_nothing(daemon, missing):
    params = {name: value for name, value in MR.items() if name != missing}
    assert daemon.call("task.add", **params)["error"]["code"] == INVALID_PARAMS
    _assert_nothing_added(daemon)


@pytest.mark.parametrize("key", ["label", "txt", f"{MARKER} key"])
def test_an_unknown_param_is_refused_before_a_driver_is_asked(short_tmp, monkeypatch, key):
    driver = _fake_driver("public")
    asked = []
    for name in ("handles", "visibility"):
        monkeypatch.setattr(driver, name, asked.append)
    with serve(short_tmp, drivers=[driver]) as daemon:
        response = daemon.call("task.add", **MR | {"source": OTHER_URL, key: "private"})
        assert response["error"]["code"] == INVALID_PARAMS
        assert MARKER not in str(response)
        _assert_nothing_added(daemon)
        assert daemon.audit() == []
    assert asked == []


def _plant_a_spec_and_another_file(folder, target):
    folder.mkdir()
    (folder / "spec.md").write_bytes(b"old")
    (folder / "notes.md").write_bytes(b"notes")


def _plant_a_symlinked_spec(folder, target):
    folder.mkdir()
    (folder / "spec.md").symlink_to(target / "spec.md")


def _plant_a_symlinked_folder(folder, target):
    folder.symlink_to(target)


@pytest.mark.parametrize(
    "plant", [_plant_a_spec_and_another_file, _plant_a_symlinked_spec, _plant_a_symlinked_folder]
)
def test_what_is_not_a_leftover_is_left_alone(daemon, plant):
    # The target looks just like a leftover, so code that follows the symlink would remove it.
    target = daemon.config.home / "elsewhere"
    target.mkdir()
    (target / "spec.md").write_bytes(b"keep")
    taken = daemon.task_dir(1)
    plant(taken, target)
    before = _entries(taken)

    response = daemon.call("task.add", **MR, text=TEXT)

    assert response["error"]["code"] == INVALID_STATE
    assert _entries(taken) == before
    assert _entries(target) == {"spec.md": b"keep"}
    assert _rows(daemon, "SELECT * FROM tasks") == []
    assert daemon.audit() == []


def test_a_folder_swapped_for_a_symlink_deletes_nothing_in_its_target(daemon, monkeypatch):
    target = daemon.config.home / "elsewhere"
    target.mkdir()
    (target / "spec.md").write_bytes(b"keep")
    taken = daemon.task_dir(1)
    taken.mkdir()
    (taken / "spec.md").write_bytes(b"old")
    moved = daemon.config.home / "moved"
    listdir = os.listdir

    def swapping_listdir(path):
        names = listdir(path)
        if names == ["spec.md"] and not moved.exists():
            taken.rename(moved)
            taken.symlink_to(target)
        return names

    monkeypatch.setattr(tasks.os, "listdir", swapping_listdir)
    response = daemon.call("task.add", **MR, text=TEXT)

    assert moved.is_dir()  # so the swap did happen
    assert response["error"]["code"] == INVALID_STATE
    assert _entries(taken) == ("symlink", str(target))
    assert _entries(target) == {"spec.md": b"keep"}
    assert _rows(daemon, "SELECT * FROM tasks") == []


def test_an_existing_folder_is_left_alone(daemon):
    first = daemon.call("task.add", **MR)["result"]["task_id"]
    taken = daemon.task_dir(first + 1)
    taken.mkdir()
    (taken / "sentinel").write_bytes(b"keep\x00me")
    before = daemon.audit()

    response = daemon.call("task.add", **MR, text=TEXT)

    assert response["error"]["code"] == INVALID_STATE
    assert [path.name for path in taken.iterdir()] == ["sentinel"]
    assert (taken / "sentinel").read_bytes() == b"keep\x00me"
    assert _rows(daemon, "SELECT id FROM tasks") == [(first,)]
    assert _rows(daemon, "SELECT task_id FROM labels") == [(first,)]
    assert daemon.audit() == before


@pytest.mark.parametrize("which", [0, 1], ids=["runner", "bridge"])
def test_a_worker_token_is_refused_and_audited(daemon, which):
    task_id = daemon.store.insert_task(
        owner="user",
        class_="mr_review",
        template="mr",
        spec_path="spec.md",
        spec_sha256="a" * 64,
        label=TaskLabel.PRIVATE,
    )
    with transaction(daemon.conn):
        attempt_id = daemon.conn.execute(
            "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) "
            "VALUES ('u', ?, 1, 'fake', 'fake', '1.0.0', 'running', 0, 'e')",
            (task_id,),
        ).lastrowid
    token = issue_tokens(daemon.store, task_id, attempt_id, daemon.clock)[which]

    # Naming its own attempt doesn't help.
    response = daemon.call("task.add", token, **MR, attempt_id=attempt_id)

    assert response["error"]["code"] == FORBIDDEN_SCOPE
    meta = {"reason": "forbidden_scope", "method": "task.add", "attempt_id": attempt_id}
    assert daemon.audit() == [(NOW, None, f"worker:{attempt_id}", "refused", meta)]
    assert _rows(daemon, "SELECT id FROM tasks") == [(task_id,)]
    assert _rows(daemon, "SELECT * FROM labels") == []
    assert _folders(daemon.config.home) == []


# A failure on the way


@pytest.mark.parametrize("table", ["labels", "audit"])
def test_a_failed_write_leaves_neither_rows_nor_a_folder(short_tmp, conn, table):
    conn.execute(
        f"CREATE TRIGGER fail BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'planted'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="planted"):
        tasks.add_task(conn, FakeClock(NOW), short_tmp, MR, owner="user", rules=())
    assert conn.execute("SELECT * FROM tasks").fetchall() == []
    assert _folders(short_tmp) == []

    conn.execute("DROP TRIGGER fail")
    added = tasks.add_task(conn, FakeClock(NOW), short_tmp, MR, owner="user", rules=())
    assert _folders(short_tmp) == [str(added["task_id"])]


def test_the_clean_up_after_a_failure_holds_the_write_lock(short_tmp, conn, monkeypatch):
    conn.execute(
        "CREATE TRIGGER fail BEFORE INSERT ON labels BEGIN SELECT RAISE(ABORT, 'planted'); END"
    )
    in_transaction = []
    remove_leftover = tasks._remove_leftover

    def recording_remove_leftover(folder):
        in_transaction.append(conn.in_transaction)
        remove_leftover(folder)

    monkeypatch.setattr(tasks, "_remove_leftover", recording_remove_leftover)
    with pytest.raises(sqlite3.IntegrityError, match="planted"):
        tasks.add_task(conn, FakeClock(NOW), short_tmp, MR, owner="user", rules=())
    assert in_transaction == [True, True]  # before the folder is made, and after the failure
    assert _folders(short_tmp) == []


def test_the_clean_up_after_a_failure_keeps_a_file_of_something_else(short_tmp, conn, monkeypatch):
    folder = short_tmp / "tasks" / "1"

    def failing_fsync(fd):
        (folder / "notes.md").write_bytes(b"notes")
        raise OSError("planted")

    monkeypatch.setattr(tasks.os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="planted"):
        tasks.add_task(conn, FakeClock(NOW), short_tmp, MR | {"text": TEXT}, owner="user", rules=())
    assert conn.execute("SELECT * FROM tasks").fetchall() == []
    assert _entries(folder) == {"spec.md": TEXT.encode(), "notes.md": b"notes"}


def test_without_the_write_lock_the_folder_stays_for_the_next_task(short_tmp, conn):
    # RAISE(ROLLBACK) ends the transaction by itself, as a full disk can.
    conn.execute(
        "CREATE TRIGGER fail BEFORE INSERT ON labels BEGIN SELECT RAISE(ROLLBACK, 'planted'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="planted"):
        tasks.add_task(
            conn, FakeClock(NOW), short_tmp, MR | {"text": "first"}, owner="user", rules=()
        )
    assert conn.execute("SELECT * FROM tasks").fetchall() == []
    assert _entries(short_tmp / "tasks") == {"1": {"spec.md": b"first"}}

    conn.execute("DROP TRIGGER fail")
    tasks.add_task(conn, FakeClock(NOW), short_tmp, MR | {"text": "second"}, owner="user", rules=())
    assert _entries(short_tmp / "tasks") == {"1": {"spec.md": b"second"}}


def test_after_a_failed_commit_no_row_is_left_and_the_next_task_is_added(short_tmp, conn):
    # A deferred foreign key is checked by COMMIT.
    conn.execute("CREATE TABLE late (id REFERENCES tasks(id) DEFERRABLE INITIALLY DEFERRED)")
    conn.execute(
        "CREATE TRIGGER fail AFTER INSERT ON labels BEGIN INSERT INTO late VALUES (99); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        tasks.add_task(
            conn, FakeClock(NOW), short_tmp, MR | {"text": "first"}, owner="user", rules=()
        )
    assert conn.execute("SELECT * FROM tasks").fetchall() == []

    conn.execute("DROP TRIGGER fail")
    added = tasks.add_task(
        conn, FakeClock(NOW), short_tmp, MR | {"text": "second"}, owner="user", rules=()
    )
    assert conn.execute("SELECT id FROM tasks").fetchall() == [(added["task_id"],)]
    assert _entries(short_tmp / "tasks") == {str(added["task_id"]): {"spec.md": b"second"}}
