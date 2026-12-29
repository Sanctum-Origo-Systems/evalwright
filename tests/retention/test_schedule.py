"""When the daemon sweeps by itself, and what it logs."""

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from evalwright.core.clock import FakeClock
from evalwright.retention.plan import Deletion
from evalwright.retention.schedule import SweepSchedule, last_due
from evalwright.retention.sweep import SweepResult, Swept

MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR
YEAR = 365 * DAY
EAST = timezone(timedelta(hours=2))
MARKER = "marker-in-an-error"
NOTHING = SweepResult(swept=())


def at(text: str, tz=EAST) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=tz).timestamp())


NOON = at("2027-12-28 12:00")


# last_due


@pytest.mark.parametrize(
    ("now", "due"),
    [
        ("2027-12-28 08:59:59", "2027-12-27 09:00"),
        ("2027-12-28 09:00:00", "2027-12-28 09:00"),
        ("2027-12-28 23:59:59", "2027-12-28 09:00"),
        ("2027-12-28 00:00:00", "2027-12-27 09:00"),
        ("2028-01-01 00:00:00", "2027-12-31 09:00"),
    ],
)
def test_the_last_due_time_in_a_fixed_zone(now, due):
    assert last_due(at(now), "09:00", EAST) == at(due)


def test_midnight_is_due_at_midnight():
    midnight = at("2027-12-28 00:00")
    assert last_due(midnight, "00:00", EAST) == midnight
    assert last_due(midnight - 1, "00:00", EAST) == midnight - DAY


def test_without_a_zone_the_local_one_counts(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "XYZ-2")  # a POSIX rule: two hours ahead of UTC
        time.tzset()
        due = last_due(NOON, "09:00")
    time.tzset()
    assert due == at("2027-12-28 09:00")


@pytest.mark.parametrize(
    ("zone", "day"),
    [
        ("Europe/Berlin", "2027-03-28"),  # has no 02:30
        ("Europe/Berlin", "2027-10-31"),  # has it twice
        ("America/New_York", "2027-03-14"),
        ("America/New_York", "2027-11-07"),
    ],
)
def test_a_change_of_summer_time_leaves_one_due_time_a_day(zone, day):
    tz = ZoneInfo(zone)
    start = at(f"{day} 00:00", tz)
    found = set()
    for now in range(start - DAY, start + 2 * DAY, 10 * MINUTE):
        due = last_due(now, "02:30", tz)
        assert now - 25 * HOUR <= due <= now
        found.add(due)
    days = [datetime.fromtimestamp(due, tz).date() for due in sorted(found)]
    assert len(days) == len(set(days)) == 4  # the first is from the day before the range


def test_a_day_that_a_zone_has_skipped_is_not_due_in_the_future():
    tz = ZoneInfo("Pacific/Apia")  # went from the end of 29 December to 31 December
    now = at("2011-12-31 00:10", tz)
    assert last_due(now, "02:30", tz) == at("2011-12-29 02:30", tz)


# SweepSchedule


class RecordingSweep:
    """A sweep that notes when it runs. ``answers`` has what each run returns or raises."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.began: list[int] = []
        self.answers: list[SweepResult | Exception] = []
        self.connections: list[sqlite3.Connection] = []

    def run(self, conn: sqlite3.Connection) -> SweepResult:
        conn.execute("SELECT 1")  # it is open
        self.connections.append(conn)
        self.began.append(self.clock.now())
        answer = self.answers.pop(0) if self.answers else NOTHING
        if isinstance(answer, Exception):
            raise answer
        return answer


class Scheduled:
    """A ``SweepSchedule`` for 09:00 that is made at noon, and its ``lines`` in the log."""

    def __init__(self) -> None:
        self.clock = FakeClock(NOON)
        self.sweep = RecordingSweep(self.clock)
        self.lines: list[str] = []
        self.open_database = lambda: sqlite3.connect(":memory:")
        self.call = SweepSchedule(
            self.sweep,
            lambda: self.open_database(),
            self.clock,
            "09:00",
            EAST,
            log=self.lines.append,
        )

    def tick_until(self, end: int, every: int = MINUTE) -> None:
        """Call it as the loop does, up to ``end`` without that moment itself."""
        while self.clock.now() < end:
            self.call()
            self.clock.advance(every)


@pytest.fixture
def scheduled() -> Scheduled:
    return Scheduled()


def swept(*failed: bool) -> Swept:
    paths = tuple(f"tasks/7/{n}" for n in range(len(failed)))
    return Swept(Deletion("workspace", 7, paths, 0), (1,) * len(failed), failed)


def test_it_sweeps_at_the_first_call_and_then_once_a_day(scheduled):
    nine = at("2027-12-29 09:00")
    scheduled.tick_until(nine)
    assert scheduled.sweep.began == [NOON]
    scheduled.tick_until(nine + 2 * DAY)
    assert scheduled.sweep.began == [NOON, nine, nine + DAY]


def test_three_days_without_a_call_are_made_up_for_by_one_sweep(scheduled):
    scheduled.call()
    scheduled.clock.advance(3 * DAY)
    scheduled.call()
    scheduled.clock.advance(MINUTE)
    scheduled.call()
    assert scheduled.sweep.began == [NOON, NOON + 3 * DAY]


def test_a_sweep_that_began_at_the_sweep_time_is_the_one_of_that_day(scheduled):
    scheduled.clock.advance(-3 * HOUR)
    scheduled.call()
    scheduled.call()
    assert scheduled.sweep.began == [at("2027-12-28 09:00")]


def test_a_long_sweep_counts_from_its_beginning(scheduled):
    scheduled.clock.advance(-3 * HOUR - MINUTE)  # 08:59
    run = scheduled.sweep.run

    def run_past_nine(conn):
        result = run(conn)
        scheduled.clock.advance(2 * MINUTE)
        return result

    scheduled.sweep.run = run_past_nine
    scheduled.call()
    scheduled.call()
    assert scheduled.sweep.began == [at("2027-12-28 08:59"), at("2027-12-28 09:01")]


def test_after_the_clock_is_set_back_it_sweeps_once_and_then_once_a_day(scheduled):
    scheduled.call()
    scheduled.clock.advance(-YEAR)
    back = NOON - YEAR
    nine = back + 21 * HOUR
    scheduled.tick_until(nine + DAY + HOUR)
    assert scheduled.sweep.began == [NOON, back, nine, nine + DAY]


def test_a_clock_that_is_set_ahead_makes_one_sweep_due(scheduled):
    scheduled.call()
    scheduled.clock.advance(YEAR)
    scheduled.call()
    scheduled.call()
    assert scheduled.sweep.began == [NOON, NOON + YEAR]


def test_a_sweep_that_fails_is_logged_without_its_message_and_waits_a_day(scheduled):
    scheduled.sweep.answers = [OSError(MARKER)]
    nine = at("2027-12-29 09:00")
    scheduled.tick_until(nine)
    assert scheduled.lines == ["sweep failed: OSError"]
    assert scheduled.sweep.began == [NOON]
    scheduled.call()
    assert scheduled.sweep.began == [NOON, nine]
    assert scheduled.lines == ["sweep failed: OSError"]


def test_a_database_that_cannot_be_opened_is_a_sweep_that_fails(scheduled):
    def fail():
        raise sqlite3.OperationalError(MARKER)

    scheduled.open_database = fail
    scheduled.call()
    scheduled.call()
    assert scheduled.lines == ["sweep failed: OperationalError"]


def test_each_sweep_has_a_connection_that_is_closed_afterwards(scheduled):
    scheduled.sweep.answers = [NOTHING, OSError(MARKER)]
    scheduled.call()
    scheduled.clock.advance(DAY)
    scheduled.call()
    first, second = scheduled.sweep.connections
    assert first is not second
    for conn in (first, second):
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


def test_a_sweep_that_did_something_gives_one_line_with_its_paths(scheduled):
    scheduled.sweep.answers = [
        SweepResult(swept=(swept(False, False), swept(False))),
        SweepResult(swept=(swept(False, True), swept(True))),
    ]
    scheduled.call()
    assert scheduled.lines == ["sweep: 3 deleted, 0 failed"]
    scheduled.clock.advance(DAY)
    scheduled.call()
    assert scheduled.lines[1:] == ["sweep: 1 deleted, 2 failed"]


@pytest.mark.parametrize(
    "result",
    [NOTHING, SweepResult(swept=(), held_until=NOON), SweepResult(swept=(), kept=((7, "x"),))],
    ids=["nothing-due", "held", "kept"],
)
def test_a_sweep_that_did_nothing_adds_no_line(scheduled, result):
    scheduled.sweep.answers = [result]
    scheduled.call()
    assert scheduled.sweep.began == [NOON]
    assert scheduled.lines == []
