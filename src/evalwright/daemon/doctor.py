"""The doctor's checks that run inside the daemon: what ``doctor.daemon`` returns.

They are here so that the client never opens the database, and because the daemon knows its own
PID. ``doctor/checks.py`` asks for them.
"""

import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from evalwright import SCHEMA_VERSION
from evalwright.doctor.checks import Status, as_check
from evalwright.security.keystore_macos import Runner, run_security
from evalwright.store import db

_SOCKET_LINK = re.compile(r"socket:\[(\d+)\]")
_INODE_FIELD = 9  # of a line in /proc/<pid>/net/tcp and the like, counting from 0
_LSOF_PROTOCOL = re.compile(r"\b(?:TCP|UDP)\b")

_NETWORK_HINT = "stop it and find out what opened that, as evalwright only uses its Unix socket"


@dataclass(frozen=True)
class DaemonContext:
    """What the checks look at. A test injects all of it."""

    db_path: Path
    pid: int  # the daemon's
    platform: str = sys.platform
    proc: Path = Path("/proc")  # not used on macOS
    run: Runner = run_security  # used on macOS only, for lsof
    sqlite_version: tuple[int, ...] = sqlite3.sqlite_version_info


@as_check
def db_schema(ctx: DaemonContext) -> tuple[Status, str]:
    if ctx.sqlite_version < db.MIN_SQLITE:
        found, needed = (".".join(map(str, v)) for v in (ctx.sqlite_version, db.MIN_SQLITE))
        return Status.FAIL, f"SQLite {found} is too old: use a Python with SQLite {needed} or later"
    with closing(db.connect(ctx.db_path)) as conn:
        [version] = conn.execute("SELECT version FROM schema_version").fetchone()
    if version == SCHEMA_VERSION:
        return Status.PASS, ""
    fix = "restart the daemon" if version < SCHEMA_VERSION else "upgrade evalwright"
    return Status.FAIL, f"the database has schema {version}, not {SCHEMA_VERSION}: {fix}"


@as_check
def no_inet_listener(ctx: DaemonContext) -> tuple[Status, str]:
    """The daemon holds no TCP or UDP socket, listening or not."""
    return _ask_lsof(ctx) if ctx.platform == "darwin" else _look_in_proc(ctx)


def _look_in_proc(ctx: DaemonContext) -> tuple[Status, str]:
    process = ctx.proc / str(ctx.pid)
    try:
        held = _socket_inodes(process / "fd")
        tables = [
            name
            for name in ("tcp", "tcp6", "udp", "udp6")
            if held & _table_inodes(process / "net" / name)
        ]
    except OSError as error:
        return Status.FAIL, (
            f"can't read {process} ({type(error).__name__}): "
            "check that /proc is mounted and readable, then try again"
        )
    if tables:
        return Status.FAIL, f"the daemon holds a {', '.join(tables)} socket: {_NETWORK_HINT}"
    return Status.PASS, ""


def _socket_inodes(folder: Path) -> set[str]:
    """The inode of each socket, of any kind, among the file descriptors in ``folder``."""
    inodes = set()
    for name in os.listdir(folder):
        try:
            target = os.readlink(folder / name)
        except FileNotFoundError:  # closed since it was listed, as the listing's own one is
            continue
        if match := _SOCKET_LINK.fullmatch(target):
            inodes.add(match[1])
    return inodes


def _table_inodes(path: Path) -> set[str]:
    """The inode of each socket in a table, which lists those of every process."""
    try:
        lines = path.read_text(encoding="ascii").splitlines()
    except FileNotFoundError:
        if path.name.endswith("6"):  # a kernel without IPv6 has no such table
            return set()
        raise
    return {line.split()[_INODE_FIELD] for line in lines[1:]}


def _ask_lsof(ctx: DaemonContext) -> tuple[Status, str]:
    try:
        done = ctx.run(["lsof", "-a", "-p", str(ctx.pid), "-i"], b"")
    except OSError as error:
        return Status.FAIL, (
            f"can't run lsof ({type(error).__name__}): put it on the daemon's PATH, "
            "then restart the daemon"
        )
    if done.returncode == 1 and not done.stdout and not done.stderr:  # no match
        return Status.PASS, ""
    if _LSOF_PROTOCOL.search(done.stdout.decode(errors="replace")):
        return Status.FAIL, f"the daemon holds a TCP or UDP socket: {_NETWORK_HINT}"
    return Status.FAIL, (
        f"lsof exited {done.returncode} without a usable answer: "
        f"run lsof -a -p {ctx.pid} -i to see why"
    )


@as_check
def lease_stuck(ctx: DaemonContext) -> tuple[Status, str]:
    """No attempt that couldn't be stopped still holds its lease.

    The deletion of a lease leaves no audit row, so this looks for the lease itself. A stuck
    attempt is its task's last one, so if its task has a lease, that is the stuck one.
    """
    with closing(db.connect(ctx.db_path)) as conn:
        rows = conn.execute(
            "SELECT task_id, meta FROM audit WHERE action = 'lease_stuck' "
            "AND task_id IN (SELECT task_id FROM leases) ORDER BY seq"
        ).fetchall()
    if not rows:
        return Status.PASS, ""
    stuck = "; ".join(_survivors(task_id, json.loads(meta)) for task_id, meta in rows)
    return Status.FAIL, f"could not be stopped: {stuck}: check with ps, then kill them by hand"


def _survivors(task_id: int, meta: dict[str, object]) -> str:
    # Either is null if the daemon found no such process, or couldn't tell.
    pid, pgid = ("unknown" if meta[key] is None else meta[key] for key in ("pid", "pgid"))
    return f"task {task_id} (PID {pid}, process group {pgid})"


def run_checks(ctx: DaemonContext) -> dict[str, object]:
    """The ``result`` of ``doctor.daemon``: a list of ``results``, each a ``CheckResult``."""
    checks = (db_schema, no_inet_listener, lease_stuck)
    return {"results": [asdict(check(ctx)) for check in checks]}
