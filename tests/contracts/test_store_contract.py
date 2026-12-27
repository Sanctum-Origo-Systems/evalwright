"""The contract every ``Store`` keeps. A new implementation joins by adding a line to FACTORIES."""

import json
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass

import pytest

from evalwright.core.clock import Clock, FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import AuditEvent, TaskState
from evalwright.store import db
from evalwright.store.base import FakeStore, Store
from evalwright.store.repo import SqliteStore

TASK = 7
OTHER_TASK = 8
UNKNOWN_TASK = 99


@dataclass(frozen=True)
class Subject:
    """A store, with the seeding and read-back that the protocol leaves out."""

    store: Store
    seed: Callable[[int, TaskState], None]
    state: Callable[[int], TaskState | None]  # None if there is no such task
    events: Callable[[], list[AuditEvent]]  # oldest first


@contextmanager
def _fake(clock: Clock) -> Iterator[Subject]:
    store = FakeStore(clock)
    yield Subject(store, store.seed, store.state, store.events)


@contextmanager
def _sqlite(clock: Clock) -> Iterator[Subject]:
    with closing(db.connect(":memory:")) as conn:
        db.migrate(conn)

        def seed(task_id: int, state: TaskState) -> None:
            conn.execute(
                "INSERT INTO tasks (id, owner, class, template, spec_path, spec_sha256, label, "
                "state, created_at) VALUES (?, 'user', 'research', 'research', 'spec.md', '', "
                "'private', ?, 0)",
                (task_id, state),
            )
            conn.commit()

        def state(task_id: int) -> TaskState | None:
            row = conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return TaskState(row[0]) if row else None

        def events() -> list[AuditEvent]:
            return [AuditEvent(*row) for row in conn.execute("SELECT * FROM audit ORDER BY seq")]

        yield Subject(SqliteStore(conn, clock), seed, state, events)


FACTORIES = [
    pytest.param(_fake, id="FakeStore"),
    pytest.param(_sqlite, id="SqliteStore"),
]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(1000)


@pytest.fixture(params=FACTORIES)
def subject(request: pytest.FixtureRequest, clock: FakeClock) -> Iterator[Subject]:
    with request.param(clock) as subject:
        yield subject


def _start_preflight(subject: Subject, task_id: int = TASK, meta: dict | None = None) -> None:
    subject.store.transition(
        task_id,
        TaskState.QUEUED,
        TaskState.PREFLIGHT,
        actor="core",
        action="preflight_started",
        meta=meta or {},
    )


def test_a_legal_transition_sets_the_state_and_adds_one_event(subject):
    subject.seed(TASK, TaskState.QUEUED)
    subject.seed(OTHER_TASK, TaskState.QUEUED)
    before = len(subject.events())
    meta = {"pick": 1, "note": "é"}

    _start_preflight(subject, meta=meta)

    assert subject.state(TASK) is TaskState.PREFLIGHT
    assert subject.state(OTHER_TASK) is TaskState.QUEUED
    [event] = subject.events()[before:]
    assert (event.task_id, event.actor, event.action) == (TASK, "core", "preflight_started")
    assert json.loads(event.meta) == meta


def test_meta_is_stored_as_canonical_json(subject):
    subject.seed(TASK, TaskState.QUEUED)
    _start_preflight(subject, meta={"b": "é", "a": [1, 2]})
    assert subject.events()[-1].meta == '{"a":[1,2],"b":"é"}'


def test_the_event_is_stamped_with_the_clocks_time(subject, clock):
    subject.seed(TASK, TaskState.QUEUED)
    clock.advance(60)
    _start_preflight(subject)
    assert clock.now() == 1060
    assert subject.events()[-1].at == clock.now()


def test_two_transitions_add_two_events_in_call_order(subject):
    subject.seed(TASK, TaskState.QUEUED)
    before = len(subject.events())

    _start_preflight(subject)
    subject.store.transition(
        TASK,
        TaskState.PREFLIGHT,
        TaskState.RUNNING,
        actor="core",
        action="preflight_ok",
        meta={},
    )

    assert subject.state(TASK) is TaskState.RUNNING
    first, second = subject.events()[before:]
    assert (first.action, second.action) == ("preflight_started", "preflight_ok")
    assert second.seq == first.seq + 1


@pytest.mark.parametrize(
    ("current", "expected", "new", "actor"),
    [
        pytest.param(
            TaskState.RUNNING, TaskState.QUEUED, TaskState.PREFLIGHT, "core", id="stale-expected"
        ),
        pytest.param(
            TaskState.QUEUED, TaskState.QUEUED, TaskState.DONE, "core", id="unlisted-pair"
        ),
        pytest.param(
            TaskState.QUEUED, TaskState.QUEUED, TaskState.PREFLIGHT, "user", id="wrong-actor"
        ),
    ],
)
def test_a_refused_transition_changes_nothing(subject, current, expected, new, actor):
    subject.seed(TASK, current)
    before = subject.events()

    with pytest.raises(EvalwrightError) as caught:
        subject.store.transition(
            TASK, expected, new, actor=actor, action="preflight_started", meta={}
        )

    assert caught.value.code is ErrorCode.INVALID_STATE
    assert caught.value.code == 1007
    assert subject.state(TASK) is current
    assert subject.events() == before


def test_an_unknown_task_is_refused_and_not_created(subject):
    subject.seed(TASK, TaskState.QUEUED)
    before = subject.events()

    with pytest.raises(EvalwrightError) as caught:
        _start_preflight(subject, task_id=UNKNOWN_TASK)

    assert caught.value.code is ErrorCode.INVALID_STATE
    assert subject.state(UNKNOWN_TASK) is None
    assert subject.state(TASK) is TaskState.QUEUED
    assert subject.events() == before


def test_a_meta_that_is_not_json_changes_nothing(subject):
    subject.seed(TASK, TaskState.QUEUED)
    before = subject.events()

    with pytest.raises(TypeError):
        _start_preflight(subject, meta={"bad": object()})

    assert subject.state(TASK) is TaskState.QUEUED
    assert subject.events() == before
