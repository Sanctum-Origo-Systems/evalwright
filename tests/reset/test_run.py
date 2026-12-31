"""The whole reset: the order of its steps, what stops it, and what is left after each failure."""

import json
import os
import shutil
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from reset import test_snapshot
from reset.test_apply import ALL, DEFAULT, FOLDERS, KEEP, fail_at, make_plan, query, read_rows, tree
from reset.test_checks import GROUP, GROUP_STARTED, Processes
from reset.test_plan import HOME_FILES, store_rows, without

from evalwright.config.load import Config, load
from evalwright.core.clock import FakeClock
from evalwright.daemon.listener import DaemonRunningError, bind_listener
from evalwright.reset import apply as apply_module
from evalwright.reset import run as run_module
from evalwright.reset.export import ExportVerificationError, write_export
from evalwright.reset.plan import ResetFlags, ResetPlan, ResetRefused, StoreSnapshot
from evalwright.reset.run import ResetSummary, run
from evalwright.reset.snapshot import read_snapshots
from evalwright.store import db

pytestmark = pytest.mark.usefixtures("no_hang")

EXPORT = "reset-exports/audit-20270102T030405Z.jsonl"  # the time of the ``clock`` fixture
NOTHING = ResetSummary(rows=0, folders=0, freed_bytes=0)
RUNNER, RUNNER_STARTED = 1, -1  # the runner of the leases in the fixture home
EVERY_PLAN = pytest.mark.parametrize("flags", [DEFAULT, KEEP, ALL], ids=["default", "keep", "all"])

type Replanned = tuple[ResetPlan, StoreSnapshot]
type Contents = tuple[dict[str, list[dict]], dict[str, bytes | None]]


@pytest.fixture
def home(home: Path, db_path: Path, add_audit, monkeypatch) -> Path:
    """The shared home with rows in every table, a valid audit chain and ``FOLDERS``.

    Task 2 with attempt u21 is the fixture task. No row names tasks/7 and evidence/orphan.
    """
    # The hash of the audit row in ``store_rows`` is made up, so its export wouldn't verify.
    monkeypatch.setattr(test_snapshot, "store_rows", lambda: store_rows() | {"audit": []})
    test_snapshot.make_database(db_path)
    execute(db_path, "UPDATE leases SET holder_started_at = ?", RUNNER_STARTED)
    add_audit((1, {"n": 1}), (None, {"n": 2}), (2, {"n": 3}))
    shutil.rmtree(home / "evidence/attempt-1")
    for folder in (*FOLDERS, "selftest/1", "logs"):
        (home / folder / "below").mkdir(parents=True)
        (home / folder / "below/file").write_text(f"in {folder}\n" * 1000, encoding="utf-8")
    (home / "keys").mkdir()
    for name in HOME_FILES:
        (home / name).write_text(f"# A fictitious {name}\n", encoding="utf-8")
    return home


@pytest.fixture
def processes() -> Processes:
    return Processes()


@pytest.fixture
def reset(home: Path, clock: FakeClock, processes: Processes) -> Callable[..., ResetSummary]:
    """Run ``planned``, or else a new plan, with a fake stopper and process check."""

    def reset(
        flags: ResetFlags = DEFAULT, *, planned: ResetPlan | None = None, **steps: object
    ) -> ResetSummary:
        steps = {"stop_daemon": lambda config: None, "processes_alive": processes} | steps
        return run(planned or make_plan(home, flags), flags, home, clock, **steps)

    return reset


def execute(db_path: Path, sql: str, *values: object) -> None:
    with closing(db.connect(db_path)) as conn, conn:
        conn.execute(sql, values)


def contents(home: Path) -> Contents:
    """Every row, and every entry but the database's files and what is made to keep daemons out."""
    entries = {
        name: content
        for name, content in tree(home).items()
        if not name.startswith(("evalwright.db", "evalwright.sock"))
    }
    return read_rows(home / "evalwright.db"), entries


def replanned(home: Path) -> Replanned:
    """What ``replan`` returns if nothing has changed."""
    rows, _ = read_snapshots(load(home))
    return make_plan(home), rows


def never(*args: object) -> None:
    pytest.fail("the reset went on")


def size_on_disk(path: Path) -> int:
    """The bytes of an entry and of all that is in it."""
    found = [entry.lstat() for entry in (path, *path.rglob("*"))]
    return sum(max(status.st_size, status.st_blocks * 512) for status in found)


# The order of the steps


def test_the_steps_come_in_order(home, reset, monkeypatch):
    before, planned, log = contents(home), make_plan(home), []

    def logged(name: str, call: Callable) -> Callable:
        def wrapper(*args: object) -> object:
            log.append(name)
            if name in ("stop", "replan", "write", "verify"):
                rows, entries = contents(home)
                entries = {path: entries[path] for path in entries if "reset-exports" not in path}
                assert (rows, entries) == before
            result = call(*args)
            log.append(f"{name} done")
            return result

        return wrapper

    for module, function, name in (
        (run_module, "verify_export", "verify"),
        (apply_module, "remove_entry", "remove"),
        (apply_module, "_rebuild", "rebuild"),
    ):
        monkeypatch.setattr(module, function, logged(name, getattr(module, function)))
    reset(
        planned=planned,
        stop_daemon=logged("stop", lambda config: None),
        replan=logged("replan", lambda config: replanned(config.home)),
        write_export=logged("write", write_export),
    )
    steps = ["stop", "replan", "write", "verify", *["remove"] * len(planned.paths), "rebuild"]
    assert log == [event for step in steps for event in (step, f"{step} done")]


@pytest.mark.parametrize("fails", [False, True])
def test_no_daemon_can_start_until_the_end(home, reset, monkeypatch, fails):
    path = home / "evalwright.sock"
    kept_out = []

    def check(step: str) -> None:
        with pytest.raises(DaemonRunningError):
            bind_listener(path)
        kept_out.append(step)

    def replan(config: Config) -> Replanned:
        check("replan")
        return replanned(home)

    def export(*args: object) -> Path:
        check("export")
        return write_export(*args)

    real = apply_module.remove_entry

    def remove(parent: int, name: str) -> None:
        if "delete" not in kept_out:
            check("delete")
            if fails:
                raise OSError("made to fail")
        real(parent, name)

    monkeypatch.setattr(apply_module, "remove_entry", remove)
    try:
        reset(replan=replan, write_export=export)
        assert not fails
    except OSError as error:
        assert fails and str(error) == "made to fail"
    assert kept_out == ["replan", "export", "delete"]
    bind_listener(path).close()


# A reset that completes


@EVERY_PLAN
def test_it_works_without_any_keyword_argument(home, db_path, clock, flags):
    planned = make_plan(home, flags)
    before, entries = contents(home)
    assert isinstance(run(planned, flags, home, clock), ResetSummary)

    after, left = contents(home)
    assert after == without(before, planned) | {"audit": []}
    stays = {
        name: entries[name]
        for name in entries
        if not any(name == gone or name.startswith(f"{gone}/") for gone in planned.paths)
    }
    assert left.keys() - stays.keys() == {"reset-exports", EXPORT}
    assert {name: left[name] for name in stays} == stays
    assert make_plan(home, flags).empty
    kept = flags == KEEP
    assert (home / "tasks/2").exists() is kept
    assert (home / "evidence/u21").exists() is kept
    assert query(db_path, "SELECT id FROM tasks") == ([(2,)] if kept else [])


def test_the_export_has_every_former_audit_row_in_order(home, db_path, reset):
    before = read_rows(db_path)["audit"]
    assert [row["seq"] for row in before] == [1, 2, 3]
    reset()
    lines = (home / EXPORT).read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == before
    assert query(db_path, "SELECT * FROM audit") == []


@EVERY_PLAN
def test_the_summary_says_what_is_gone(home, db_path, reset, flags):
    before = read_rows(db_path)
    sizes = {name: size_on_disk(home / name) for name in (*FOLDERS, *HOME_FILES)}
    summary = reset(flags)
    after = read_rows(db_path)
    gone = {name for name in sizes if not (home / name).exists()}
    assert summary == ResetSummary(
        rows=sum(len(before[table]) - len(after[table]) for table in before if table != "audit"),
        folders=len(gone - set(HOME_FILES)),
        freed_bytes=sum(sizes[name] for name in gone),
    )
    assert summary.rows > 0
    # With keep_fixtures, tasks/2, evidence/u21 and the two entries of evals/ stay.
    assert summary.folders == len(FOLDERS) - (4 if flags == KEEP else 0)
    assert (set(HOME_FILES) <= gone) is flags.all


def test_a_second_reset_has_nothing_to_delete(home, reset, clock):
    reset()
    before = contents(home)
    clock.advance(60)
    assert reset() == NOTHING
    assert contents(home) == before


def test_an_empty_plan_changes_nothing(home, db_path, reset, add_audit):
    reset()
    shutil.rmtree(home / "reset-exports")
    add_audit((None, {}))
    before, data = contents(home), db_path.read_bytes()
    assert before[0]["audit"]
    assert reset(write_export=never) == NOTHING
    assert db_path.read_bytes() == data
    assert contents(home) == before


def test_without_a_database_the_entries_go_and_nothing_is_made(short_tmp, clock):
    home = short_tmp / "other"
    (home / "tasks/old").mkdir(parents=True)
    (home / "config.yaml").touch()
    size = size_on_disk(home / "tasks/old")
    summary = run(make_plan(home), DEFAULT, home, clock)
    assert summary == ResetSummary(rows=0, folders=1, freed_bytes=size)
    assert set(tree(home)) == {"config.yaml", "tasks", "evalwright.sock.lock"}


def test_a_planned_link_goes_and_the_outside_folder_stays(home, short_tmp, reset):
    outside = short_tmp / "outside"
    shutil.copytree(home / "tasks/3", outside)
    before = tree(outside)
    (home / "tasks/old").symlink_to(outside)
    reset()
    assert not os.path.lexists(home / "tasks/old")
    assert tree(outside) == before != {}


def test_links_that_are_turned_meanwhile_do_not_change_what_is_reset(home, short_tmp, clock):
    link, other, named = short_tmp / "link", short_tmp / "other", home / "evalwright.db"
    (home / "store").mkdir()
    named.rename(home / "store/real.db")
    named.symlink_to("store/real.db")
    shutil.copy(home / "store/real.db", home / "store/other.db")
    shutil.copytree(home, other, symlinks=True)
    link.symlink_to(home)
    before, copy = tree(other), (home / "store/other.db").read_bytes()

    def replan(config: Config) -> Replanned:
        assert config.home == home.resolve()
        assert config.db_path() == (home / "store/real.db").resolve()
        result = replanned(home)
        for path, target in ((link, other), (named, "store/other.db")):
            path.unlink()
            path.symlink_to(target)
        return result

    run(make_plan(link), DEFAULT, link, clock, replan=replan, processes_alive=Processes())
    assert tree(other) == before
    assert (home / "store/other.db").read_bytes() == copy
    assert query(home / "store/real.db", "SELECT * FROM tasks") == []
    assert list((home / "tasks").iterdir()) == []
    assert (home / EXPORT).exists()


# What stops it before the export


def test_a_daemon_that_does_not_end_stops_the_reset(home, reset):
    def stop(config: Config) -> None:
        raise ResetRefused("the daemon hasn't ended")

    before = contents(home)
    with pytest.raises(ResetRefused, match="hasn't ended"):
        reset(stop_daemon=stop, replan=never, write_export=never)
    assert contents(home) == before


def test_a_config_that_changes_while_the_daemon_ends_stops_the_reset(home, reset):
    """Otherwise a daemon could start on the socket and the database that it names now."""
    before = contents(home)

    def stop(config: Config) -> None:
        (home / "config.yaml").write_text(f"db: {home}/other.db\n", encoding="utf-8")

    with pytest.raises(ResetRefused, match="config"):
        reset(stop_daemon=stop, replan=never, write_export=never)
    before[1]["config.yaml"] = (home / "config.yaml").read_bytes()
    assert contents(home) == before


def test_a_task_that_was_added_since_stops_the_reset(home, db_path, reset):
    planned = make_plan(home)
    execute(
        db_path,
        "INSERT INTO tasks (id, owner, class, template, spec_path, spec_sha256, label, state, "
        "created_at) VALUES (11, 'o', 'research', 'research', 'p', 'h', 'public', 'queued', 0)",
    )
    before = contents(home)
    with pytest.raises(ResetRefused, match="has changed"):
        reset(planned=planned, write_export=never)
    assert contents(home) == before


@pytest.mark.parametrize("part", ["rows", "paths"])
def test_another_removal_list_stops_the_reset(home, reset, part):
    planned, rows = replanned(home)
    lists = {"rows": planned.rows, "paths": planned.paths}
    other = ResetPlan(**lists | {part: lists[part][:-1]})
    before = contents(home)
    with pytest.raises(ResetRefused, match="has changed"):
        reset(planned=planned, replan=lambda config: (other, rows), write_export=never)
    assert contents(home) == before


def test_a_refusal_to_plan_again_stops_the_reset(home, reset):
    def replan(config: Config) -> Replanned:
        raise ResetRefused("the reset would delete pinned tasks (1): use --force")

    before = contents(home)
    with pytest.raises(ResetRefused, match="pinned"):
        reset(replan=replan, write_export=never)
    assert contents(home) == before


@pytest.mark.parametrize("live", ["runner", "harness", "only in the new rows", "without a row"])
def test_a_live_process_stops_the_reset(home, db_path, reset, processes, live):
    task, number, started_at, steps = 1, RUNNER, RUNNER_STARTED, {}
    if live == "harness":
        number, started_at = GROUP, GROUP_STARTED
        sql = "UPDATE leases SET harness_pgid = ?, harness_started_at = ? WHERE task_id = 1"
        execute(db_path, sql, number, started_at)
    elif live == "only in the new rows":
        planned, rows = replanned(home)
        execute(db_path, "DELETE FROM leases")
        steps = {"planned": planned, "replan": lambda config: (planned, rows)}
    elif live == "without a row":
        task, number, started_at = 7, GROUP, GROUP_STARTED
        (home / "tasks/7/run").mkdir()
        (home / "tasks/7/run/harness.pgid").write_text(f"{number} {started_at}")
    processes.processes[number] = started_at
    before = contents(home)
    with pytest.raises(ResetRefused) as refused:
        reset(write_export=never, **steps)
    message = str(refused.value)
    assert message.isprintable()
    assert f"task {task} " in message
    assert f" {number})" in message
    assert contents(home) == before


@pytest.mark.parametrize("fake", [False, True], ids=["default", "fake"])
def test_a_tasks_folder_outside_stops_the_reset(home, short_tmp, reset, fake):
    planned, rows = replanned(home)
    outside = short_tmp / "outside"
    (home / "tasks").rename(outside)
    (home / "tasks").symlink_to(outside)
    before, there = contents(home), tree(outside)
    replan = (lambda config: (planned, rows)) if fake else None
    with pytest.raises(ResetRefused, match="tasks"):
        reset(planned=planned, replan=replan, write_export=never)
    assert contents(home) == before
    assert tree(outside) == there != {}


@pytest.mark.parametrize("linked", [False, True])
def test_a_database_outside_stops_the_reset(home, db_path, short_tmp, reset, linked):
    outside = short_tmp / "outside"
    outside.mkdir()
    named = outside / "my.db"
    shutil.copy(db_path, named)
    if linked:
        named = home / "linked.db"
        named.symlink_to(outside / "my.db")
    (home / "config.yaml").write_text(f"db: {named}\n", encoding="utf-8")
    planned = make_plan(home)
    before, there = contents(home), tree(outside)
    with pytest.raises(ResetRefused, match="outside the home"):
        reset(planned=planned, write_export=never)
    assert contents(home) == before
    assert tree(outside) == there


# The export


def test_an_export_that_fails_stops_the_reset(home, reset):
    def export(*args: object) -> Path:
        raise OSError("made to fail")

    before = contents(home)
    with pytest.raises(OSError, match="made to fail"):
        reset(write_export=export)
    assert contents(home) == before


@pytest.mark.parametrize("change", ["cut off", "a line short", "altered"])
def test_an_export_that_is_not_the_audit_table_stops_the_reset(home, reset, change):
    before = contents(home)

    def export(*args: object) -> Path:
        path = write_export(*args)
        data = path.read_bytes()
        changed = {
            "cut off": data[:-5],
            "a line short": b"".join(data.splitlines(keepends=True)[:-1]),
            "altered": data.replace(b"user", b"core", 1),
        }[change]
        assert changed != data
        path.write_bytes(changed)
        return path

    with pytest.raises(ExportVerificationError):
        reset(write_export=export)
    shutil.rmtree(home / "reset-exports")
    assert contents(home) == before


def test_an_export_that_is_already_there_stays_and_stops_the_reset(home, reset):
    (home / "reset-exports").mkdir()
    (home / EXPORT).write_bytes(b"An older export.\n")
    before = contents(home)
    with pytest.raises(FileExistsError):
        reset()
    assert contents(home) == before


# A deletion that fails


def test_a_folder_that_cannot_go_keeps_the_rows_and_a_new_plan_completes_the_reset(
    home, db_path, reset, clock
):
    before = read_rows(db_path)
    with pytest.MonkeyPatch.context() as patch:
        fail_at(patch, "u101")
        with pytest.raises(OSError, match="made to fail"):
            reset()
    assert read_rows(db_path) == before
    assert not (home / "tasks/1").exists()
    assert (home / "evidence/u101").exists()

    clock.advance(60)
    planned = make_plan(home)
    summary = reset(planned=planned)
    assert (summary.rows, summary.folders) == (len(planned.rows), len(planned.paths))
    assert make_plan(home).empty
    assert read_rows(db_path) == without(before, planned) | {"audit": []}
    assert len(list((home / "reset-exports").iterdir())) == 2
