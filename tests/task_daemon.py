"""A real daemon with the fixture driver, for the tests of the ``task.*`` methods.

``serve`` runs it in a thread of the test's process, on a home that must be the ``short_tmp``
fixture. The driver reads ``evals/fixtures/``.
"""

import json
import socket
import sqlite3
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from unittest import mock

from evalwright.adapters.base import Harness
from evalwright.config.load import Config, load
from evalwright.core.clock import FakeClock
from evalwright.daemon import rpc
from evalwright.daemon.doctor import DaemonContext
from evalwright.daemon.server import Daemon
from evalwright.drivers.base import SourceDriver
from evalwright.drivers.fixture import FixtureDriver
from evalwright.retention.sweep import Sweep
from evalwright.store import db
from evalwright.store.repo import SqliteStore

FIXTURES = Path(__file__).resolve().parents[1] / "evals" / "fixtures"
FIXTURE_URL = "fixture://mr-none-check"
NOW = 1000
WAIT_SECONDS = 30  # far longer than anything here takes


def fixture_driver() -> FixtureDriver:
    return FixtureDriver(FIXTURES)


class TaskDaemon:
    """A daemon that is serving, seen from the test."""

    def __init__(
        self, daemon: Daemon, config: Config, conn: sqlite3.Connection, clock: FakeClock
    ) -> None:
        self.daemon = daemon
        self.config = config
        self.conn = conn  # the test's own connection to the daemon's database
        self.clock = clock
        self.store = SqliteStore(conn, clock)

    def call(self, method: str, token: str | None = None, **params: object) -> dict[str, object]:
        """The whole response to one call, made with ``token`` unless it is None."""
        if token is not None:
            params["auth"] = {"token": token}
        request = {"rpc": "2.0", "id": 7, "method": method, "params": params}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(WAIT_SECONDS)
            sock.connect(str(self.config.socket_path()))
            sock.sendall(json.dumps(request).encode() + b"\n")
            with sock.makefile("rb") as stream:
                line = stream.readline()
        assert line.endswith(b"\n"), "the connection closed without an answer"
        return json.loads(line)

    def task_dir(self, task_id: int) -> Path:
        return self.config.home / "tasks" / str(task_id)

    def audit(self) -> list[tuple]:
        """Every audit row, as (at, task_id, actor, action, meta)."""
        rows = self.conn.execute("SELECT at, task_id, actor, action, meta FROM audit ORDER BY seq")
        return [(*row[:4], json.loads(row[4])) for row in rows]


@contextmanager
def serve(
    home: Path,
    *,
    drivers: Sequence[SourceDriver] | None = None,
    after_call: Callable[[str], None] | None = None,
    doctor: DaemonContext | None = None,
    harness: Harness | None = None,
    sweep: Sweep | None = None,
) -> Iterator[TaskDaemon]:
    """Serve on ``home`` until the block ends, by default with only the fixture driver.

    What the daemon registers is gone afterwards. The home stays, and can be served again.
    """
    config = load(home)
    clock = FakeClock(NOW)
    (home / "tasks").mkdir(exist_ok=True)  # as ``evalwright init`` does
    with (
        mock.patch.object(rpc, "_methods", dict(rpc._methods)),
        closing(db.connect(config.db_path())) as conn,
    ):
        db.migrate(conn)
        daemon = Daemon(
            config,
            SqliteStore(conn, clock),
            clock,
            drivers=(fixture_driver(),) if drivers is None else drivers,
            after_call=after_call,
            doctor=doctor,
            harness=harness,
            sweep=sweep,
        )
        ready = threading.Event()
        thread = threading.Thread(
            target=daemon.serve_forever, kwargs={"on_ready": ready.set}, daemon=True
        )
        thread.start()
        try:
            assert ready.wait(WAIT_SECONDS), "the daemon did not start"
            yield TaskDaemon(daemon, config, conn, clock)
        finally:
            daemon.shutdown()
            thread.join(WAIT_SECONDS)
            assert not thread.is_alive(), "the daemon did not stop"
