"""The sweep after a step of the clock: it deletes nothing for 20 hours."""

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.types import TaskLabel, TaskState
from evalwright.retention.sweep import Sweep, SweepResult
from evalwright.store import db
from evalwright.store.repo import SqliteStore, append_audit, transaction

HOUR = 3_600
DAY = 24 * HOUR
NOW = 1_829_980_800  # 2027-12-28 08:00:00 UTC
YEAR = 365 * DAY
LATER = NOW + YEAR
HOLD = 20 * HOUR
STEP = 14 * DAY
WAIT_S = 30

CLOCK_STEP = ("sweep", "refused", None, {"reason": "clock_step"})


class Home:
    """A home with its database. Each call makes a new ``Sweep`` at the time it is given."""

    def __init__(self, path: Path, conn: sqlite3.Connection) -> None:
        self.path = path
        self.conn = conn
        self.config = load(path)

    def connect(self) -> sqlite3.Connection:
        return db.connect(self.config.db_path())

    def run(self, now: int) -> SweepResult:
        return Sweep(self.config, FakeClock(now)).run(self.conn)

    def planned(self, now: int) -> SweepResult:
        return Sweep(self.config, FakeClock(now)).planned(self.conn)

    def add(self, finished_at: int, *, purged_at: int | None = None) -> int:
        """A failed task: its workspace is due after 3 days, the rest after 30."""
        task_id = SqliteStore(self.conn, FakeClock(finished_at)).insert_task(
            owner="user",
            class_="research",
            template="research",
            spec_path="spec.md",
            spec_sha256="ab" * 32,
            label=TaskLabel.WORK_CONFIDENTIAL,
        )
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE tasks SET state = ?, finished_at = ?, purged_at = ? WHERE id = ?",
                (TaskState.FAILED, finished_at, purged_at, task_id),
            )
        work = self.path / "tasks" / str(task_id) / "work"
        work.mkdir(parents=True)
        (work / "a.txt").write_text("content")
        return task_id

    def write_row(self, at: int, conn: sqlite3.Connection | None = None) -> None:
        """An audit row of something else."""
        conn = conn or self.conn
        with transaction(conn):
            append_audit(conn, at=at, task_id=None, actor="user", action="pinned", meta={})

    def audit(self) -> list[tuple]:
        """Every audit row, as (at, actor, action, task_id, meta)."""
        rows = self.conn.execute("SELECT at, actor, action, task_id, meta FROM audit ORDER BY seq")
        return [(*row[:4], json.loads(row[4])) for row in rows]

    def steps(self) -> list[int]:
        """When each ``refused`` row was written."""
        refused = [row for row in self.audit() if row[2] == "refused"]
        assert all(row[1:] == CLOCK_STEP for row in refused)
        return [row[0] for row in refused]

    def state(self) -> tuple[list[str], list[str]]:
        """The whole database, and every path in ``tasks/``."""
        return list(self.conn.iterdump()), sorted(map(str, (self.path / "tasks").rglob("*")))

    def tasks(self) -> list[int]:
        return sorted(int(path.name) for path in (self.path / "tasks").iterdir())


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Home]:
    path = tmp_path / "home"
    (path / "tasks").mkdir(parents=True)
    with closing(db.connect(path / "evalwright.db")) as conn:
        db.migrate(conn)
        yield Home(path, conn)


@pytest.fixture
def one_hour_ahead_of_utc() -> Iterator[None]:
    # A POSIX rule, so the test doesn't need the machine's time zone database.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "XYZ-1")
        time.tzset()
        yield
    time.tzset()


def task_ids(result: SweepResult) -> list[int]:
    return [swept.deletion.task_id for swept in result.swept]


def once_before(conn: sqlite3.Connection, start: str, change: Callable[[], None]) -> list[str]:
    """Call ``change`` before the first statement on ``conn`` that begins with ``start``.

    Returns a list that has that statement once it was called.
    """
    called = []

    def trace(statement: str) -> None:
        if statement.startswith(start) and not called:
            called.append(statement)
            change()

    conn.set_trace_callback(trace)
    return called


# A step


def test_a_step_without_a_row_is_written_down_and_holds_for_20_hours(home):
    home.write_row(NOW)
    task_id = home.add(NOW)
    before = home.state()

    assert home.run(LATER) == SweepResult(swept=(), held_until=LATER + HOLD)
    assert home.state()[1] == before[1]
    assert home.audit()[1:] == [(LATER, *CLOCK_STEP)]

    held = home.state()
    for later in (0, 19 * HOUR, HOLD - 1):
        assert home.run(LATER + later) == SweepResult(swept=(), held_until=LATER + HOLD)
    assert home.state() == held

    result = home.run(LATER + 21 * HOUR)
    assert (task_ids(result), result.held_until) == ([task_id], None)
    assert home.tasks() == []
    assert home.steps() == [LATER]


def test_the_hold_ends_after_exactly_20_hours(home):
    home.write_row(NOW)
    task_id = home.add(NOW)
    home.run(LATER)

    result = home.run(LATER + HOLD)

    assert (task_ids(result), result.held_until) == ([task_id], None)


def test_a_row_written_after_the_jump_is_the_step(home):
    home.write_row(NOW)
    task_id = home.add(NOW)
    home.write_row(LATER)
    home.write_row(LATER + HOUR)
    before = home.state()

    for later in (2 * HOUR, 19 * HOUR):
        assert home.run(LATER + later) == SweepResult(swept=(), held_until=LATER + HOLD)
    assert home.state() == before

    assert task_ids(home.run(LATER + 21 * HOUR)) == [task_id]
    assert home.steps() == []


@pytest.mark.parametrize("written", [False, True])
def test_a_step_is_more_than_14_days(home, written):
    task_id = home.add(NOW - 40 * DAY)
    home.write_row(NOW)
    at = NOW + STEP + 1
    if written:
        home.write_row(at)

    assert home.planned(at).held_until == at + HOLD
    assert home.run(at) == SweepResult(swept=(), held_until=at + HOLD)
    assert home.tasks() == [task_id]


@pytest.mark.parametrize("written", [False, True])
def test_exactly_14_days_are_no_step(home, written):
    task_id = home.add(NOW - 40 * DAY)
    home.write_row(NOW)
    if written:
        home.write_row(NOW + STEP)

    assert home.planned(NOW + STEP).held_until is None
    result = home.run(NOW + STEP)

    assert (task_ids(result), result.held_until) == ([task_id], None)
    assert home.steps() == []


def test_the_newest_of_several_steps_counts(home):
    home.add(NOW)
    home.write_row(NOW)
    home.write_row(LATER)
    second = LATER + STEP + 1
    home.write_row(second)

    assert home.run(second + HOUR).held_until == second + HOLD


def test_the_newest_step_is_the_last_one_written_not_the_latest(home):
    task_id = home.add(NOW - YEAR)
    home.write_row(NOW)
    home.write_row(LATER)
    home.write_row(NOW + DAY)  # the clock was set back
    home.write_row(NOW + 20 * DAY)
    for days in range(30, 365, 10):
        home.write_row(NOW + days * DAY)

    # The time of the first step has come at last.
    result = home.run(LATER + HOUR)
    assert (task_ids(result), result.held_until) == ([task_id], None)


def test_a_step_of_the_future_does_not_hide_one_that_still_holds(home):
    home.add(NOW)
    home.write_row(NOW)
    home.write_row(LATER)
    home.write_row(LATER + YEAR)

    assert home.run(LATER + HOUR) == SweepResult(swept=(), held_until=LATER + HOLD)
    assert home.steps() == [LATER + HOUR]  # the way back


def test_a_purge_that_has_begun_waits_too(home):
    task_id = home.add(NOW - 40 * DAY, purged_at=NOW)
    home.write_row(NOW)

    assert home.run(LATER) == SweepResult(swept=(), held_until=LATER + HOLD)
    assert home.tasks() == [task_id]
    assert task_ids(home.run(LATER + HOLD)) == [task_id]


# The way back


def test_a_clock_that_is_put_back_ends_the_hold(home):
    due, kept = home.add(NOW - 40 * DAY), home.add(NOW)
    home.write_row(NOW)
    assert home.run(LATER).held_until == LATER + HOLD

    result = home.run(NOW + HOUR)

    assert (task_ids(result), result.held_until) == ([due], None)
    assert home.tasks() == [kept]
    assert home.steps() == [LATER, NOW + HOUR]
    assert [row[2] for row in home.audit()] == ["pinned", "refused", "refused", "deleted"]

    before = home.state()
    assert home.run(NOW + HOUR) == SweepResult(swept=())
    assert home.state() == before


def test_a_second_step_ahead_holds_again(home):
    task_id = home.add(NOW)
    home.write_row(NOW)
    assert home.run(LATER).held_until == LATER + HOLD
    assert home.run(NOW + HOUR) == SweepResult(swept=())  # nothing is due

    again = LATER + 26 * HOUR
    assert home.run(again) == SweepResult(swept=(), held_until=again + HOLD)
    assert home.tasks() == [task_id]
    assert home.steps() == [LATER, NOW + HOUR, again]


@pytest.mark.parametrize("back", [1, HOUR, 30 * DAY])
def test_a_clock_that_is_put_only_partly_right_holds_again(home, back):
    task_id = home.add(NOW)
    home.write_row(NOW)
    assert home.run(LATER).held_until == LATER + HOLD

    now = LATER - back
    before = home.state()
    planned = home.planned(now)
    assert (task_ids(planned), planned.held_until) == ([task_id], now + HOLD)
    assert home.state() == before

    # From the second run on, the step is between two rows that have one of the future in between.
    for later in (0, 0, min(back, HOLD) - 1):
        assert home.run(now + later) == SweepResult(swept=(), held_until=now + HOLD)
    assert home.run(now + HOLD - 1).swept == ()
    assert home.tasks() == [task_id]
    assert home.steps() == [LATER, now]


def test_the_hold_of_a_clock_put_partly_right_ends_after_20_hours(home):
    task_id = home.add(NOW)
    home.write_row(NOW)
    home.run(LATER)
    now = LATER - 30 * DAY
    assert home.run(now).held_until == now + HOLD

    result = home.run(now + HOLD)

    assert (task_ids(result), result.held_until) == ([task_id], None)


@pytest.mark.parametrize(("since", "held"), [(STEP, False), (STEP + 1, True)])
def test_a_row_of_the_future_does_not_change_the_limit_of_a_step(home, since, held):
    task_id = home.add(NOW - 40 * DAY)
    home.write_row(NOW)
    home.write_row(LATER)
    now = NOW + since

    result = home.run(now)

    assert result.held_until == (now + HOLD if held else None)
    assert task_ids(result) == ([] if held else [task_id])
    assert home.steps() == [now]  # one row, for the way back and for the step


def test_a_purge_that_began_while_the_clock_was_ahead_goes_on_at_once(home):
    task_id = home.add(NOW - 40 * DAY, purged_at=LATER)
    home.write_row(NOW)
    home.write_row(LATER)
    before = home.audit()

    result = home.run(NOW + HOUR)

    assert (task_ids(result), result.held_until) == ([task_id], None)
    assert home.tasks() == []
    assert home.audit() == [*before, (NOW + HOUR, *CLOCK_STEP)]  # no second ``deleted`` row
    assert home.conn.execute("SELECT purged_at FROM tasks").fetchall() == [(LATER,)]


@pytest.mark.parametrize("due", [False, True])
@pytest.mark.parametrize(("ahead", "rows"), [(DAY, 0), (DAY + 1, 1)])
def test_a_newest_row_over_a_day_ahead_is_the_way_back(home, capsys, due, ahead, rows):
    if due:
        home.add(NOW - 40 * DAY)
    home.write_row(NOW + ahead)
    before = home.state()

    planned = home.planned(NOW)
    assert home.state() == before

    assert home.run(NOW) == planned
    assert (len(planned.swept), planned.held_until) == (int(due), None)
    assert home.steps() == [NOW] * rows
    assert capsys.readouterr().err == ""


# No hold


@pytest.mark.parametrize("last", [None, NOW, LATER])
def test_with_nothing_due_there_is_no_hold(home, capsys, last):
    """Also not after a step, with or without a row."""
    home.add(LATER)
    if last is not None:
        home.write_row(NOW)
        home.write_row(last)
    before = home.state()

    for call in (home.planned, home.run):
        assert call(LATER) == SweepResult(swept=(), held_until=None)
    assert home.state() == before
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("rows", [0, 1])
def test_an_empty_log_and_its_first_row_have_no_step(home, capsys, rows):
    task_id = home.add(NOW)
    for _ in range(rows):
        home.write_row(LATER)

    assert home.planned(LATER).held_until is None
    result = home.run(LATER)

    assert (task_ids(result), result.held_until) == ([task_id], None)
    assert home.steps() == []
    assert capsys.readouterr().err == ""


# planned and the log


@pytest.mark.parametrize("written", [False, True])
def test_planned_lists_what_is_held_and_writes_nothing(home, capsys, written):
    tasks = [home.add(NOW), home.add(NOW)]
    home.write_row(NOW)
    if written:
        home.write_row(LATER - HOUR)
    before = home.state()

    planned = home.planned(LATER)

    assert task_ids(planned) == tasks
    assert all(min(swept.sizes) > 0 for swept in planned.swept)
    assert home.state() == before
    assert capsys.readouterr().err == ""
    assert planned.held_until == (LATER - HOUR if written else LATER) + HOLD
    assert home.run(LATER).held_until == planned.held_until


def test_each_held_run_logs_one_line_in_local_time(home, capsys, one_hour_ahead_of_utc):
    home.add(NOW - 400 * DAY)
    home.write_row(NOW - HOLD - 380 * DAY - HOUR)
    expected = (
        "evalwright: nothing is deleted before 2027-12-28 09:00: "
        "the clock went ahead by 380 days, check it\n"
    )

    home.run(NOW - HOLD)
    assert capsys.readouterr().err == expected
    home.run(NOW - HOUR)  # now the step is between two rows
    assert capsys.readouterr().err == expected
    home.run(NOW)
    assert capsys.readouterr().err == ""


# At the same time


@pytest.mark.parametrize("shared", [False, True])
def test_two_threads_at_once_write_one_row(home, shared):
    """Also with a ``Sweep`` each, which don't wait for each other's turn."""
    home.add(NOW)
    home.write_row(NOW)
    barrier = threading.Barrier(2)
    one = Sweep(home.config, FakeClock(LATER))

    def run() -> SweepResult:
        sweep = one if shared else Sweep(home.config, FakeClock(LATER))
        with closing(home.connect()) as conn:
            barrier.wait(WAIT_S)
            return sweep.run(conn)

    with ThreadPoolExecutor(2) as pool:
        runs = [pool.submit(run), pool.submit(run)]
        for future in runs:
            assert future.result(WAIT_S) == SweepResult(swept=(), held_until=LATER + HOLD)
    assert home.steps() == [LATER]


@pytest.mark.parametrize(
    ("call", "statement"), [("run", "BEGIN IMMEDIATE"), ("planned", "SELECT at FROM audit")]
)
def test_a_step_written_a_second_after_the_sweep_began_still_holds(home, call, statement):
    """Its row isn't taken for one of the future."""
    home.add(NOW)
    home.write_row(NOW)
    clock = FakeClock(LATER)

    def write_the_step() -> None:
        clock.advance(1)
        with closing(home.connect()) as other:
            home.write_row(clock.now(), other)

    called = once_before(home.conn, statement, write_the_step)
    result = getattr(Sweep(home.config, clock), call)(home.conn)
    home.conn.set_trace_callback(None)

    assert called
    assert result.held_until == LATER + 1 + HOLD
    assert home.steps() == []
