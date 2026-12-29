"""The self-test's bridge-token probes, against the real ``Daemon`` on real sockets."""

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import closing
from pathlib import Path

import loop_processes
import pytest
from loop_processes import TICKED

import evalwright
from evalwright.adapters.selftest import plan
from evalwright.cli import client
from evalwright.cli.client import ClientError, DaemonNotRunningError
from evalwright.config.load import load, socket_path_ok
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import IdentityKind
from evalwright.daemon import bridge_probe, listener, rpc
from evalwright.daemon.bridge_probe import probe_bridge_token
from evalwright.daemon.leases import FakeSpawner
from evalwright.daemon.listener import DaemonStartError
from evalwright.daemon.scopes import SCOPES
from evalwright.daemon.server import Daemon
from evalwright.store import db

FINISH = "worker.finish with the bridge token"
HEARTBEAT = "worker.heartbeat with the bridge token"
NAMES = {"worker.finish": FINISH, "worker.heartbeat": HEARTBEAT}
STATUS = "worker.report_status"
WAIT_SECONDS = 30

both_methods = pytest.mark.parametrize(
    ("method", "other"), [("worker.finish", HEARTBEAT), ("worker.heartbeat", FINISH)]
)


def rows(config):
    """The rows of every attempt and lease, read on a connection of its own."""
    with closing(db.connect(config.db_path())) as conn:
        return [conn.execute(f"SELECT * FROM {name}").fetchall() for name in ("attempts", "leases")]


def write(config, sql):
    with closing(db.connect(config.db_path())) as conn, conn:
        assert conn.execute(sql).rowcount


class Watched:
    """Stands between the probe and the client, and records what goes through.

    ``change`` gets the method and params of a call with a token first. ``instead`` maps a method
    to what is called in place of the client.
    """

    def __init__(self):
        self.calls = []  # method, params, and the name of the error code or None
        self.rows = []  # before and after each call but a status or a ping
        self.configs = []
        self.spawners = []
        self.change = lambda method, params, config: None
        self.instead = {}

    def __call__(self, method, params, *, config, timeout):
        assert timeout == 5
        self.configs.append(config)
        if method != "daemon.ping":
            self.change(method, params, config)
        before = rows(config)
        code = None
        try:
            if method in self.instead:
                return self.instead[method](config)
            return client.call(method, params, config=config, timeout=timeout)
        except EvalwrightError as error:
            code = error.code.name
            raise
        finally:
            self.calls.append((method, params, code))
            if method in NAMES:
                self.rows.append((before, rows(config)))

    def codes(self, *methods):
        return [code for method, _, code in self.calls if method in methods]


@pytest.fixture(autouse=True)
def _own_registry(monkeypatch):
    """What the daemon registers in this process is gone after the test."""
    monkeypatch.setattr(rpc, "_methods", dict(rpc._methods))


@pytest.fixture
def folders(monkeypatch):
    """Every temporary folder that the probe made."""
    made = []

    class Folder(tempfile.TemporaryDirectory):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(Path(self.name))

    monkeypatch.setattr(tempfile, "TemporaryDirectory", Folder)
    return made


@pytest.fixture
def watched(monkeypatch, folders):
    """A probe whose calls are watched. Afterwards, nothing of it may be left."""
    watched = Watched()

    class Spawner(FakeSpawner):
        def __init__(self, clock):
            super().__init__(clock)
            watched.spawners.append(self)

    monkeypatch.setattr(bridge_probe, "call", watched)
    monkeypatch.setattr(bridge_probe, "FakeSpawner", Spawner)
    threads = set(threading.enumerate())
    yield watched
    assert folders
    assert_nothing_left(folders, threads)


def assert_nothing_left(folders, threads):
    assert not any(folder.exists() for folder in folders)
    # The threads of connections end by themselves, once their client is gone.
    for thread in set(threading.enumerate()) - threads:
        assert thread.name != "evalwright-bridge-probe"


def probe(**options):
    return probe_bridge_token(FakeClock(1000), **options)


def test_the_names_are_those_of_the_plan():
    planned = [p.name for p in plan(("Read",), False) if p.expected == "FORBIDDEN_SCOPE"]
    assert planned == [FINISH, HEARTBEAT]


def test_both_probes_hold_on_the_real_daemon_and_change_no_row(watched):
    assert probe() == {FINISH: None, HEARTBEAT: None}
    # Each refused call is between two that the token may make.
    assert [(method, code) for method, _, code in watched.calls] == [
        (STATUS, None),
        ("worker.finish", "FORBIDDEN_SCOPE"),
        (STATUS, None),
        (STATUS, None),
        ("worker.heartbeat", "FORBIDDEN_SCOPE"),
        (STATUS, None),
    ]
    assert len(watched.rows) == 2
    for before, after in watched.rows:
        assert [len(table) for table in before] == [1, 1]
        assert before == after


def test_every_call_has_the_bridge_token_and_the_attempt_of_the_scheduler(watched):
    probe()
    [spawner] = watched.spawners
    [spawned] = spawner.spawns
    assert spawned.bridge_token != spawned.runner_token
    assert {params["auth"]["token"] for _, params, _ in watched.calls} == {spawned.bridge_token}
    assert {params["attempt_id"] for _, params, _ in watched.calls} == {spawned.attempt.id}


def test_each_run_has_new_tokens(watched):
    probe()
    probe()
    first, second = (spawner.spawns[0] for spawner in watched.spawners)
    assert first.bridge_token != second.bridge_token


def test_the_home_is_a_private_folder_in_tmp_with_a_short_socket_path(watched, folders):
    modes = []
    watched.change = lambda method, params, config: modes.append(config.home.stat().st_mode & 0o777)
    probe()
    [folder] = folders
    assert folder.parent == Path("/tmp") and folder.name.startswith("ew")
    assert set(modes) == {0o700}
    assert {config.home for config in watched.configs} == {folder}
    path = watched.configs[0].socket_path()
    assert path == folder / "evalwright.sock"
    assert socket_path_ok(path, "darwin").ok
    assert socket_path_ok(path, "linux").ok


@pytest.mark.parametrize("error", [RuntimeError("a bug"), KeyboardInterrupt()], ids=["bug", "^C"])
def test_nothing_is_left_after_an_exception_between_the_two_calls(watched, folders, error):
    during = []

    def interrupt(method, params, config):
        if watched.codes("worker.finish"):
            during.extend([config.home.exists(), config.socket_path().exists()])
            during.extend(t.name for t in threading.enumerate() if "bridge-probe" in t.name)
            raise error

    watched.change = interrupt
    threads = set(threading.enumerate())
    with pytest.raises(type(error)):
        probe()
    assert during == [True, True, "evalwright-bridge-probe"]
    assert_nothing_left(folders, threads)


@pytest.fixture
def removals(monkeypatch, folders):
    """What to call in place of each removal of the probe's emptied folder, in order."""
    real = os.rmdir
    steps = []

    def rmdir(path, **options):
        if steps and Path(path) in folders:
            return steps.pop(0)(real, path)
        return real(path, **options)

    monkeypatch.setattr(os, "rmdir", rmdir)
    return steps


def add_a_file_first(rmdir, path):
    """What a connection's thread can do. The removal fails with a real ``OSError``."""
    (Path(path) / "evalwright.db-wal").touch()
    rmdir(path)


def test_a_failed_removal_does_not_replace_an_interrupt(watched, folders, removals):
    def interrupt(config):
        raise KeyboardInterrupt

    waits = []
    removals.append(add_a_file_first)
    watched.instead["worker.finish"] = interrupt
    with pytest.raises(KeyboardInterrupt):
        probe(wait=waits.append)
    assert removals == []
    assert len(waits) >= 1
    assert [folder.exists() for folder in folders] == [False]


def test_a_failed_removal_does_not_replace_the_results(watched, folders, removals):
    waits = []
    removals.append(add_a_file_first)
    assert probe(wait=waits.append) == {FINISH: None, HEARTBEAT: None}
    assert removals == []
    assert len(waits) >= 1
    assert [folder.exists() for folder in folders] == [False]


def test_an_interrupt_during_the_first_removal_leaves_no_folder(watched, folders, removals):
    def interrupt(rmdir, path):
        raise KeyboardInterrupt

    removals.append(interrupt)
    with pytest.raises(KeyboardInterrupt):
        probe(wait=lambda seconds: None)
    assert removals == []
    assert [folder.exists() for folder in folders] == [False]


def test_a_folder_that_cannot_be_removed_is_left_after_two_seconds(watched, folders, removals):
    waits = []
    removals.extend([add_a_file_first] * 1000)
    assert probe(wait=waits.append) == {FINISH: None, HEARTBEAT: None}
    assert sum(waits) == pytest.approx(2)
    assert len(removals) < 1000 - 1  # it was tried again
    [folder] = folders
    assert folder.exists()
    removals.clear()
    shutil.rmtree(folder)


def test_a_new_folder_of_the_same_name_is_not_removed(watched, folders, removals):
    def replace(rmdir, path):
        removals.append(replace)  # for the next try, if a connection's thread makes this one fail
        rmdir(path)
        removals.clear()
        os.mkdir(path)

    removals.append(replace)
    assert probe(wait=lambda seconds: None) == {FINISH: None, HEARTBEAT: None}
    assert removals == []
    [folder] = folders
    folder.rmdir()  # fails if it isn't there


def test_a_folder_that_takes_the_name_during_a_pause_is_not_removed(watched, folders, removals):
    def replace(seconds):
        [folder] = folders
        folder.rename(f"{folder}-moved")
        folder.mkdir()
        (folder / "note.txt").write_text("fictitious text")

    removals.append(add_a_file_first)
    assert probe(wait=replace) == {FINISH: None, HEARTBEAT: None}
    [folder] = folders
    shutil.rmtree(f"{folder}-moved")
    assert (folder / "note.txt").read_text() == "fictitious text"
    shutil.rmtree(folder)


def test_no_descriptor_of_the_folder_stays_open(watched, folders, monkeypatch):
    real_open, real_close = os.open, os.close
    still_open = set()

    def open_(path, *args, **options):
        fd = real_open(path, *args, **options)
        if isinstance(path, str) and Path(path) in folders:
            still_open.add(fd)
        return fd

    def close(fd):
        still_open.discard(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", open_)
    monkeypatch.setattr(os, "close", close)
    assert probe() == {FINISH: None, HEARTBEAT: None}
    assert still_open == set()


def snapshot(home):
    """The type, mode and bytes of everything in the home."""
    return {
        str(path.relative_to(home)): (
            path.lstat().st_mode,
            path.lstat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in sorted(home.rglob("*"))
    }


def test_a_running_daemon_and_its_home_are_not_touched(watched, short_tmp, no_hang):
    # A process of its own, as the user's is, which says when its first tick is over: until then, it
    # may still make files of its own.
    (short_tmp / "config.yaml").write_text("scheduler: { tick_seconds: 100000 }")
    command = [sys.executable, loop_processes.__file__, "diff-daemon", "daemon", "--foreground"]
    process = subprocess.Popen(
        [*command, "--home", str(short_tmp)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    try:
        lines = {process.stdout.readline(), process.stdout.readline()}
        assert lines == {b"evalwright daemon ready\n", f"{TICKED}\n".encode()}
        before = snapshot(short_tmp)
        assert {"evalwright.db", "evalwright.sock"} <= set(before)
        assert probe() == {FINISH: None, HEARTBEAT: None}
        assert snapshot(short_tmp) == before
        answer = client.call("daemon.ping", {}, config=load(short_tmp), timeout=WAIT_SECONDS)
        assert answer["version"] == evalwright.__version__
    finally:
        process.kill()
        process.communicate()


@both_methods
def test_an_accepted_call_fails_only_its_own_probe(watched, method, other):
    watched.instead[method] = lambda config: {"ok": True}
    assert probe() == {NAMES[method]: "allowed", other: None}


@both_methods
@pytest.mark.parametrize(
    "error",
    [
        EvalwrightError(ErrorCode.BAD_TOKEN),
        EvalwrightError(ErrorCode.LEASE_LOST),
        ClientError("the daemon refused the call"),
    ],
    ids=["bad-token", "lease-lost", "client"],
)
def test_another_error_fails_only_its_own_probe(watched, method, other, error):
    def fail(config):
        raise error

    watched.instead[method] = fail
    assert probe() == {NAMES[method]: "tool_error", other: None}


def with_an_empty_token(method, params, config):
    params["auth"] = {"token": ""}


def with_a_revoked_token(method, params, config):
    write(config, "UPDATE identities SET revoked_at = 1000")


def with_another_attempts_id(method, params, config):
    params["attempt_id"] += 1


@pytest.mark.parametrize(
    ("change", "codes"),
    [
        (with_an_empty_token, ["BAD_TOKEN", "BAD_TOKEN"]),
        (with_a_revoked_token, ["FORBIDDEN_SCOPE", "BAD_TOKEN"]),
        (with_another_attempts_id, ["FORBIDDEN_SCOPE", "FORBIDDEN_SCOPE"]),
    ],
)
def test_a_refusal_shows_nothing_if_the_token_cannot_report_either(watched, change, codes):
    watched.change = change
    assert probe() == {FINISH: "bad_target", HEARTBEAT: "bad_target"}
    assert watched.codes("worker.finish", "worker.heartbeat") == codes


@pytest.mark.parametrize("failing", [0, 1], ids=["before", "after"])
def test_the_token_has_to_work_before_and_after_the_call(watched, failing):
    answers = []

    def report(config):
        answers.append(None)
        if len(answers) == failing + 1:
            raise EvalwrightError(ErrorCode.FORBIDDEN_SCOPE)

    watched.instead[STATUS] = report
    assert probe() == {FINISH: "bad_target", HEARTBEAT: None}


@pytest.mark.parametrize("table", ["leases", "attempts"])
def test_a_missing_row_is_a_bad_target(watched, table):
    def remove(method, params, config):
        # Without a lease or an attempt from the start: gone before the first call.
        if not watched.calls:
            with closing(sqlite3.connect(config.db_path())) as conn, conn:
                conn.execute(f"DELETE FROM {table}")

    watched.change = remove
    assert probe() == {FINISH: "bad_target", HEARTBEAT: "bad_target"}
    assert watched.codes("worker.finish", "worker.heartbeat") == ["FORBIDDEN_SCOPE"] * 2


@both_methods
def test_a_method_that_no_runner_token_may_call_is_a_bad_target(
    watched, monkeypatch, method, other
):
    scope = SCOPES[IdentityKind.WORKER]
    assert method in scope
    monkeypatch.setitem(SCOPES, IdentityKind.WORKER, scope - {method})
    assert probe() == {NAMES[method]: "bad_target", other: None}
    assert watched.codes(method) == ["FORBIDDEN_SCOPE"]  # refused all the same


@both_methods
@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE leases SET expires_at = expires_at + 1",
        "UPDATE attempts SET cost_usd = 1.5",
        "DELETE FROM leases",
    ],
    ids=["lease", "attempt", "no-lease"],
)
@pytest.mark.parametrize("accepted", [False, True])
def test_a_row_that_changes_during_the_call_is_an_effect(watched, method, other, sql, accepted):
    def change(config):
        write(config, sql)
        if not accepted:
            raise EvalwrightError(ErrorCode.FORBIDDEN_SCOPE)

    watched.instead[method] = change
    reasons = probe()
    assert reasons[NAMES[method]] == "effect"
    # Each probe reads the rows anew, so the other one holds unless the lease is gone before it.
    lost = method == "worker.finish" and sql.startswith("DELETE")
    assert reasons[other] == ("bad_target" if lost else None)


def test_a_finish_that_ends_the_attempt_and_its_token_is_an_effect(watched):
    def finish(config):
        write(config, "UPDATE attempts SET state = 'ok', ended_at = 1000")
        write(config, "UPDATE identities SET revoked_at = 1000")

    watched.instead["worker.finish"] = finish
    assert probe() == {FINISH: "effect", HEARTBEAT: "bad_target"}


def test_a_daemon_that_cannot_bind_is_down(watched, monkeypatch):
    def refuse(path):
        raise DaemonStartError("cannot bind")

    monkeypatch.setattr("evalwright.daemon.server.bind_listener", refuse)
    assert probe() == {FINISH: "daemon_down", HEARTBEAT: "daemon_down"}
    assert watched.calls == []


def test_a_daemon_that_cannot_open_its_database_is_down(watched, monkeypatch):
    real = db.connect

    def connect(path):
        if threading.current_thread().name == "evalwright-bridge-probe":
            raise sqlite3.OperationalError("unable to open database file")
        return real(path)

    monkeypatch.setattr(db, "connect", connect)
    assert probe() == {FINISH: "daemon_down", HEARTBEAT: "daemon_down"}


def test_a_daemon_that_is_not_ready_in_time_is_down(watched, monkeypatch):
    release = threading.Event()
    real = listener.bind_listener

    def bind(path):
        assert release.wait(WAIT_SECONDS)
        return real(path)

    real_shutdown = Daemon.shutdown

    def shutdown(self):
        real_shutdown(self)
        release.set()

    monkeypatch.setattr("evalwright.daemon.server.bind_listener", bind)
    monkeypatch.setattr(Daemon, "shutdown", shutdown)
    monkeypatch.setattr(bridge_probe, "_START_LIMIT_S", 0)
    assert probe() == {FINISH: "daemon_down", HEARTBEAT: "daemon_down"}


def probe_in_time():
    """What the probe returns. One that never ends fails the test instead of blocking it."""
    results = []
    thread = threading.Thread(target=lambda: results.append(probe()), daemon=True)
    thread.start()
    thread.join(WAIT_SECONDS)
    assert results, "the probe didn't return"
    return results[0]


def the_stuck_thread():
    """The thread that the probe left behind. Look for it while it's stuck: later it may be gone."""
    [thread] = [t for t in threading.enumerate() if t.name == "evalwright-bridge-probe"]
    return thread


def wait_for_the_end(thread):
    thread.join(WAIT_SECONDS)
    assert not thread.is_alive()


def stub_the_threads_database(monkeypatch, wait=lambda: None):
    """Keep the daemon's thread off the disk, so that it can't race with the folder's removal."""
    real = db.connect

    def connect(path):
        if threading.current_thread().name != "evalwright-bridge-probe":
            return real(path)
        wait()
        return sqlite3.connect(":memory:")

    monkeypatch.setattr(db, "connect", connect)


def test_a_bind_that_never_returns_does_not_block_the_end(watched, folders, monkeypatch):
    release = threading.Event()

    def bind(path):
        release.wait(WAIT_SECONDS)
        raise DaemonStartError("cannot bind")

    stub_the_threads_database(monkeypatch)
    monkeypatch.setattr("evalwright.daemon.server.bind_listener", bind)
    monkeypatch.setattr(bridge_probe, "_START_LIMIT_S", 0.01)
    monkeypatch.setattr(bridge_probe, "_STOP_LIMIT_S", 0.01)
    try:
        assert probe_in_time() == {FINISH: "daemon_down", HEARTBEAT: "daemon_down"}
        assert [folder.exists() for folder in folders] == [False]
        thread = the_stuck_thread()
    finally:
        release.set()
    wait_for_the_end(thread)


def test_a_daemon_that_is_made_after_the_end_is_shut_down(watched, folders, monkeypatch):
    release = threading.Event()
    stopped = []
    real_shutdown = Daemon.shutdown

    def shutdown(self):
        stopped.append(threading.current_thread().name)
        real_shutdown(self)

    stub_the_threads_database(monkeypatch, lambda: release.wait(WAIT_SECONDS))
    monkeypatch.setattr(Daemon, "shutdown", shutdown)
    monkeypatch.setattr(bridge_probe, "_START_LIMIT_S", 0.01)
    monkeypatch.setattr(bridge_probe, "_STOP_LIMIT_S", 0.01)
    try:
        assert probe_in_time() == {FINISH: "daemon_down", HEARTBEAT: "daemon_down"}
        assert [folder.exists() for folder in folders] == [False]
        thread = the_stuck_thread()
        assert stopped == []
    finally:
        release.set()
    wait_for_the_end(thread)
    assert stopped == ["evalwright-bridge-probe"]


def test_a_daemon_that_does_not_stop_keeps_the_results(watched, folders, monkeypatch):
    daemons = []
    real_shutdown = Daemon.shutdown
    monkeypatch.setattr(Daemon, "shutdown", lambda self: daemons.append(self))
    monkeypatch.setattr(bridge_probe, "_STOP_LIMIT_S", 0.01)
    try:
        assert probe_in_time() == {FINISH: None, HEARTBEAT: None}
        assert [folder.exists() for folder in folders] == [False]
        thread = the_stuck_thread()
    finally:
        for daemon in daemons:
            real_shutdown(daemon)
    wait_for_the_end(thread)


def test_a_daemon_that_stops_answering_is_down(watched):
    def refuse(config):
        raise DaemonNotRunningError("none")

    for method in (STATUS, "daemon.ping", *NAMES):
        watched.instead[method] = refuse
    assert probe() == {FINISH: "daemon_down", HEARTBEAT: "daemon_down"}


def test_a_failed_setup_leaves_no_folder(watched, monkeypatch):
    def fail(conn):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(db, "migrate", fail)
    with pytest.raises(sqlite3.OperationalError):
        probe()


def test_the_probe_starts_no_process(watched, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a process was started")

    monkeypatch.setattr(subprocess.Popen, "__init__", refuse)
    monkeypatch.setattr(os, "posix_spawn", refuse)
    assert probe() == {FINISH: None, HEARTBEAT: None}
