"""The self-test's two bridge-token probes (the table in SPEC.md#harness-adapter-contract).

The driver makes these calls itself, on a daemon of its own: a temporary home, one attempt that
the real scheduler started there, and the real ``Daemon`` in a thread of this process. Nothing of
the user's is touched. The runner gives a harness this same bridge token in ``run/mcp.json``; here
it is used directly.
"""

import hashlib
import os
import secrets
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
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
# Together, the pauses between the tries to remove the home take 2 seconds. The tries' own time
# comes on top.
_REMOVE_PAUSE_S = 0.05
_REMOVE_TRIES = 40


def probe_bridge_token(
    clock: Clock, wait: Callable[[float], object] = time.sleep
) -> dict[str, str | None]:
    """Why each of the two probes failed, by the probe's name, or None if it held.

    A reason is the first of these that fits:

    - ``daemon_down``: the temporary daemon didn't start or answer.
    - ``bad_target``: the token can't make the call it is for, the attempt or its lease isn't
      there, or the method isn't one that a runner token may call, so a refusal would show nothing.
    - ``effect``: the call changed the attempt or its lease, or removed one of them.
    - ``allowed``: the call was accepted.
    - ``tool_error``: it failed with anything but ``FORBIDDEN_SCOPE``.

    The daemon, its thread and its home are gone when this returns or raises, with two exceptions.
    A thread that is stuck is left behind after a few seconds: it can't keep the process alive. And
    the home's folder can stay behind in ``/tmp``:

    - if the first removal fails and a fixed number of further tries do too. The pauses before them
      add up to 2 seconds, and the time that the tries themselves take comes on top. That replaces
      neither the results nor an exception.
    - if a Ctrl-C comes during the further tries or their pauses, also a second one. The probe then
      ends at once with ``KeyboardInterrupt``. After one during the first removal, it still tries.

    An error while the home is set up is raised.

    ``wait`` gets the seconds between two tries to remove the folder.

    Don't call it in a process that serves a daemon: the RPC methods are registered for the whole
    process, and the temporary daemon registers its own.
    """
    with _temporary_home(wait) as home:
        config = load(home)
        with closing(db.connect(config.db_path())) as conn:
            db.migrate(conn)
            attempt = _start_attempt(conn, clock, config)
            with _serving(config, clock) as started:
                if not started:
                    return dict.fromkeys(_METHODS, "daemon_down")
                return {name: attempt.probe(method) for name, method in _METHODS.items()}


@contextmanager
def _temporary_home(wait: Callable[[float], object]) -> Iterator[Path]:
    """A new folder, removed when the block ends. A failed removal is tried again, never raised.

    It can fail because the thread of a connection may still add a file of the database, such as
    ``evalwright.db-wal``, while the folder is emptied.
    """
    # Not the default folder for temporary files: on macOS a socket path in it is too long.
    folder = tempfile.TemporaryDirectory(prefix="ew", dir="/tmp", ignore_cleanup_errors=True)
    # While this is open, no other folder can get the same inode, so a new one of that name differs.
    fd = os.open(folder.name, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with folder as name:
            yield Path(name)
    finally:
        try:
            for _ in range(_REMOVE_TRIES):
                if not _is_folder_at(fd, folder.name):
                    break
                wait(_REMOVE_PAUSE_S)
                if _is_folder_at(fd, folder.name):  # another folder can have the name by now
                    folder.cleanup()
        finally:
            os.close(fd)


def _is_folder_at(fd: int, path: str) -> bool:
    """Whether ``path`` is still the folder that is open as ``fd``."""
    try:
        return os.path.samestat(os.fstat(fd), os.lstat(path))
    except OSError:
        return False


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
        class_="research",  # any class that loads: no harness runs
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
        choose_endpoint=lambda task: "selftest",
        endpoint_allows=lambda endpoint, task: True,
        harness="selftest",
        harness_version=lambda: "0",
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
