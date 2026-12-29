"""A home folder with a migrated database, a fake clock and chained ``audit`` rows."""

from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from evalwright.core.clock import FakeClock
from evalwright.store import db
from evalwright.store.repo import append_audit, transaction


@pytest.fixture
def home(short_tmp: Path) -> Path:
    """A home folder with an empty, migrated database, a task folder and an evidence folder."""
    home = short_tmp / "home"
    for folder in ("tasks/1/artifacts", "evidence/attempt-1"):
        (home / folder).mkdir(parents=True)
    (home / "tasks/1/spec.md").write_text("A fictitious spec.\n", encoding="utf-8")
    with closing(db.connect(home / "evalwright.db")) as conn:
        db.migrate(conn)
    return home


@pytest.fixture
def db_path(home: Path) -> Path:
    return home / "evalwright.db"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(int(datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC).timestamp()))


@pytest.fixture
def add_audit(db_path: Path, clock: FakeClock) -> Callable[..., None]:
    """Call it with ``(task_id, meta)`` pairs: each becomes the next row of the audit chain."""

    def add(*events: tuple[int | None, dict]) -> None:
        with closing(db.connect(db_path)) as conn, transaction(conn):
            for task_id, meta in events:
                append_audit(
                    conn, at=clock.now(), task_id=task_id, actor="user", action="refused", meta=meta
                )

    return add
