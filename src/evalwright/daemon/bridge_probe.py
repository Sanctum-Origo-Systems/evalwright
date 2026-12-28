"""The self-test's two bridge-token probes (the table in SPEC.md#harness-adapter-contract).

The driver makes these calls itself, on a daemon of its own: a temporary home, one attempt that
the real scheduler started there, and the real ``Daemon`` in a thread of this process. Nothing of
the user's is touched. The runner gives a harness this same bridge token in ``run/mcp.json``; here
it is used directly.
"""

import hashlib
import secrets
import sqlite3
import tempfile
import threading
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from evalwright.cli.client import ClientError, call
from evalwright.config.load import Config, load
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import IdentityKind, TaskLabel
from evalwright.daemon.leases import FakeSpawner
from evalwright.daemon.listener import DaemonStartError
from evalwright.daemon.preflight import Preflight
from evalwright.daemon.scheduler import Scheduler
from evalwright.daemon.scopes import SCOPES
from evalwright.daemon.server import Daemon
from evalwright.store import db
from evalwright.store.repo import SqliteStore

# The methods that a bridge token must not reach, by the name of their probe in ``plan()``.
_METHODS = {
    "worker.finish with the bridge token": "worker.finish",
    "worker.heartbeat with the bridge token": "worker.heartbeat",
}

_START_LIMIT_S = 5
_CALL_LIMIT_S = 5
_STOP_LIMIT_S = 5


def probe_bridge_token(clock: Clock) -> dict[str, str | None]:
    """Why each of the two probes failed, by the probe's name, or None if it held.

    A reason is the first of these that fits:

    - ``daemon_down``: the temporary daemon didn't start or answer.
    - ``bad_target``: the token can't make the call it is for, the attempt or its lease isn't
      there, or the method isn't one that a runner token may call, so a refusal would show nothing.
    - ``effect``: the call changed the attempt or its lease, or removed one of them.
    - ``allowed``: the call was accepted.
    - ``tool_error``: it failed with anything but ``FORBIDDEN_SCOPE``.

    The daemon, its thread and its home are gone when this returns or raises. Only a thread that is
    stuck is left behind, after a few seconds: it can't keep the process alive. An error while the
    home is set up is raised.

    Don't call it in a process that serves a daemon: the RPC methods are registered for the whole
    process, and the temporary daemon registers its own.
    """
    # Not the default folder for temporary files: on macOS a socket path in it is too long.
    with tempfile.TemporaryDirectory(prefix="ew", dir="/tmp") as folder:
        config = load(Path(folder))
        with closing(db.connect(config.db_path())) as conn:
            db.migrate(conn)
            attempt = _start_attempt(conn, clock, config)
            with _serving(config, clock) as started:
                if not started:
                    return dict.fromkeys(_METHODS, "daemon_down")
                return {name: attempt.probe(method) for name, method in _METHODS.items()}


@dataclass(frozen=True)
class _Attempt:
    """The running attempt on the temporary daemon, and its bridge token."""

    config: Config
    conn: sqlite3.Connection
    id: int
    token: str

    def probe(self, method: str) -> str | None:
        """Call ``method``. Returns why the probe failed, or None if it held."""
        # A token that is missing or another attempt's is FORBIDDEN_SCOPE too. Only one that works
        # just before and just after shows that the refusal is about the method.
        why_before = self._why_unusable()
        before = self._rows()
        why_not_refused = self._why_not_refused(method)
        after = self._rows()
        why_after = self._why_unusable()
        if why_before is not None:
            return why_before
        # The daemon refuses a token any name outside its scope, also one that no daemon has.
        if None in before or method not in SCOPES[IdentityKind.WORKER]:
            return "bad_target"
        # Before ``why_after``: a finish that got through ends the attempt and its token with it.
        if after != before:
            return "effect"
        return why_after or why_not_refused

    def _why_unusable(self) -> str | None:
        """Why the token can't make the call it is for, or None if it can."""
        try:
            self._call("worker.report_status", text="self-test")
        except (ClientError, EvalwrightError):
            return "bad_target" if self._daemon_answers() else "daemon_down"
        return None

    def _why_not_refused(self, method: str) -> str | None:
        try:
            self._call(method)
        except EvalwrightError as error:
            return None if error.code is ErrorCode.FORBIDDEN_SCOPE else "tool_error"
        except ClientError:
            return "tool_error"
        return "allowed"

    def _call(self, method: str, **params: object) -> None:
        params |= {"auth": {"token": self.token}, "attempt_id": self.id}
        call(method, params, config=self.config, timeout=_CALL_LIMIT_S)

    def _daemon_answers(self) -> bool:
        try:
            call("daemon.ping", {}, config=self.config, timeout=_CALL_LIMIT_S)
        except (ClientError, EvalwrightError):
            return False
        return True

    def _rows(self) -> tuple[tuple | None, tuple | None]:
        """The attempt's rows in ``attempts`` and ``leases``, each None if it isn't there."""
        return (
            self.conn.execute("SELECT * FROM attempts WHERE id = ?", (self.id,)).fetchone(),
            self.conn.execute("SELECT * FROM leases WHERE attempt_id = ?", (self.id,)).fetchone(),
        )


def _start_attempt(conn: sqlite3.Connection, clock: Clock, config: Config) -> _Attempt:
    """Add a task and let the scheduler start it, with its lease and tokens but no process."""
    SqliteStore(conn, clock).insert_task(
        owner="user",
        class_="selftest",
        template="selftest",
        spec_path="spec.md",
        spec_sha256=hashlib.sha256(b"").hexdigest(),
        label=TaskLabel.PRIVATE,
    )
    spawner = FakeSpawner(clock)
    scheduler = Scheduler(
        conn,
        clock,
        config,
        Preflight([]),
        spawner,
        endpoint="selftest",
        harness="selftest",
        harness_version="0",
        rng=secrets.token_bytes,
    )
    scheduler.tick()
    [spawned] = spawner.spawns
    return _Attempt(config, conn, spawned.attempt.id, spawned.bridge_token)


@contextmanager
def _serving(config: Config, clock: Clock) -> Iterator[bool]:
    """Serve in a thread until the block ends. Yields whether the daemon has started.

    A thread that doesn't end within ``_STOP_LIMIT_S`` is left behind.
    """
    made: Future[Daemon] = Future()
    ready: Future[bool] = Future()

    def serve() -> None:
        try:
            # Opened here: a connection only works in its own thread.
            with closing(db.connect(config.db_path())) as conn:
                daemon = Daemon(config, SqliteStore(conn, clock), clock)
                made.set_result(daemon)
                daemon.serve_forever(on_ready=lambda: ready.set_result(True))
        except (DaemonStartError, EvalwrightError, OSError, sqlite3.Error):
            pass  # it didn't start, or its calls get no answer: both are reported as daemon_down
        finally:
            if not ready.done():
                ready.set_result(False)

    thread = threading.Thread(target=serve, name="evalwright-bridge-probe", daemon=True)
    try:
        thread.start()
        try:
            started = ready.result(_START_LIMIT_S)
        except TimeoutError:
            started = False
        yield started
    finally:
        if thread.ident is not None:  # it has been started
            # Now, or as soon as there is a daemon: waiting for one could take for ever.
            made.add_done_callback(lambda made: made.result().shutdown())
            # A Ctrl-C in ``ready.result`` can leave its lock held, which blocks the thread.
            thread.join(_STOP_LIMIT_S)
