"""The contract every ``Store`` keeps. A new implementation joins by adding a line to FACTORIES."""

import json
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace

import pytest

from evalwright.core.clock import Clock, FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import AuditEvent, Identity, IdentityKind, TaskState
from evalwright.store import db
from evalwright.store.base import FakeStore, Store
from evalwright.store.repo import SqliteStore

TASK = 7
OTHER_TASK = 8
UNKNOWN_TASK = 99
ATTEMPT = 41
OTHER_ATTEMPT = 42


@dataclass(frozen=True)
class Subject:
    """A store, with the seeding and read-back that the protocol leaves out."""

    store: Store
    seed: Callable[[int, TaskState], None]
    state: Callable[[int], TaskState | None]  # None if there is no such task
    events: Callable[[], list[AuditEvent]]  # oldest first
    seed_attempt: Callable[[int, int], None]  # its ID, then its task's, already seeded


@contextmanager
def _fake(clock: Clock) -> Iterator[Subject]:
    store = FakeStore(clock)
    # The fake keeps no attempts, so there is nothing to seed.
    yield Subject(store, store.seed, store.state, store.events, lambda attempt_id, task_id: None)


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

        def seed_attempt(attempt_id: int, task_id: int) -> None:
            conn.execute(
                "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, "
                "state, started_at, evidence_dir) "
                "VALUES (?, ?, ?, 1, 'fake', 'fake', '1.0.0', 'running', 0, 'e')",
                (attempt_id, f"uid-{attempt_id}", task_id),
            )
            conn.commit()

        yield Subject(SqliteStore(conn, clock), seed, state, events, seed_attempt)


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


def _add_identities(subject: Subject, task_id: int, attempt_id: int) -> tuple[str, str]:
    """Seed an attempt and add its two identities; return the worker's hash and the bridge's."""
    subject.seed(task_id, TaskState.RUNNING)
    subject.seed_attempt(attempt_id, task_id)
    worker, bridge = f"worker-hash-{attempt_id}", f"bridge-hash-{attempt_id}"
    subject.store.add_worker_identities(
        owner="user",
        task_id=task_id,
        attempt_id=attempt_id,
        token_hashes={IdentityKind.WORKER: worker, IdentityKind.WORKER_BRIDGE: bridge},
        at=500,
    )
    return worker, bridge


def test_an_added_identity_is_found_by_its_token_hash(subject):
    hashes = _add_identities(subject, TASK, ATTEMPT)
    worker, bridge = (subject.store.identity_by_token_hash(h) for h in hashes)
    assert worker == Identity(
        id=worker.id,
        kind=IdentityKind.WORKER,
        owner="user",
        task_id=TASK,
        attempt_id=ATTEMPT,
        token_hash=hashes[0],
        public_key=None,
        key_id=None,
        created_at=500,
        revoked_at=None,
    )
    assert bridge == replace(
        worker, id=bridge.id, kind=IdentityKind.WORKER_BRIDGE, token_hash=hashes[1]
    )
    assert worker.id != bridge.id
    # A StrEnum equals its plain string, so the comparisons above don't cover the type.
    assert type(worker.kind) is IdentityKind


def test_an_unknown_token_hash_finds_nothing(subject):
    _add_identities(subject, TASK, ATTEMPT)
    assert subject.store.identity_by_token_hash("other") is None


def test_revoking_changes_only_that_attempts_identities_and_only_once(subject):
    hashes = _add_identities(subject, TASK, ATTEMPT)
    others = _add_identities(subject, OTHER_TASK, OTHER_ATTEMPT)
    find = subject.store.identity_by_token_hash
    before = [find(h) for h in hashes]
    others_before = [find(h) for h in others]

    subject.store.revoke_identities(ATTEMPT, at=600)
    subject.store.revoke_identities(ATTEMPT, at=700)

    assert [find(h) for h in hashes] == [replace(i, revoked_at=600) for i in before]
    assert [find(h) for h in others] == others_before


@pytest.mark.parametrize("revoked_at", [None, 600], ids=["live", "revoked"])
def test_an_attempt_gets_its_identities_only_once(subject, revoked_at):
    hashes = _add_identities(subject, TASK, ATTEMPT)
    if revoked_at is not None:
        subject.store.revoke_identities(ATTEMPT, at=revoked_at)
    find = subject.store.identity_by_token_hash
    before = [find(h) for h in hashes]
    assert [i.revoked_at for i in before] == [revoked_at, revoked_at]

    with pytest.raises(EvalwrightError) as caught:
        subject.store.add_worker_identities(
            owner="user",
            task_id=TASK,
            attempt_id=ATTEMPT,
            token_hashes={IdentityKind.WORKER: "new-1", IdentityKind.WORKER_BRIDGE: "new-2"},
            at=700,
        )

    assert caught.value.code is ErrorCode.INVALID_STATE
    assert [find(h) for h in hashes] == before
    assert [find("new-1"), find("new-2")] == [None, None]
