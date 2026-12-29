"""The two checks before a reset deletes anything: no live lease, and nothing outside the home.

Both only read. Each returns if the reset may go on and raises ``ResetRefused`` if it may not.
"""

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Protocol

from evalwright.cli.text import one_line
from evalwright.config.load import Config
from evalwright.core.types import Lease
from evalwright.daemon.leases import _read_pgid_file
from evalwright.daemon.spawner import ProcessSpawner
from evalwright.reset.plan import ResetRefused, StoreSnapshot

_HINT = "stop it or wait until it has ended, then try again"


class ProcessCheck(Protocol):
    """The questions of ``daemon.leases.Spawner`` about processes, without what changes any."""

    def process_started_at(self, pid: int) -> int | None: ...

    def process_alive(self, pid: int, started_at: int) -> bool: ...

    def group_gone(self, pgid: int) -> bool: ...

    def group_has_tmpdir(self, pgid: int, tmpdir: Path) -> bool: ...

    def restarted_since(self, at: int) -> bool: ...


def check_leases(rows: StoreSnapshot, home: Path, processes: ProcessCheck | None = None) -> None:
    """Refuse if the runner of a lease is alive or its harness group isn't known to be gone.

    The rules are those of SPEC.md#leases-retries-and-caps. ``processes`` looks at the real ones by
    default.
    """
    if processes is None:
        processes = ProcessSpawner(_build_no_context, home / "evalwright.sock")
    started = {attempt.id: attempt.started_at for attempt in rows.attempts}
    for lease in rows.leases:
        # The runner comes first, so a harness it started just before it died is still seen.
        _check_runner(lease, processes)
        if lease.harness_gone_at is None:
            _check_harness(lease, started.get(lease.attempt_id), home, processes)


def check_containment(config: Config, paths: Iterable[str]) -> None:
    """Refuse if the database or the folder that holds one of ``paths`` is really outside the home.

    ``paths`` are those of a ``ResetPlan``. Such an entry isn't followed if it is a link, and
    nothing in it is looked at: the reset removes links, not what they point at.
    """
    home = _real(config.home)
    database = config.db_path()
    if home not in _real(database).parents:
        raise _outside(f"the database {database}", config.home)
    for path in paths:
        entry = home / path
        if entry.name == "..":  # not a name in the folder before it
            entry = _real(entry)
        if not _real(entry.parent).is_relative_to(home):
            raise _outside(str(config.home / path), config.home)


def _check_runner(lease: Lease, processes: ProcessCheck) -> None:
    runner = f"the runner of task {lease.task_id} (PID {lease.holder_pid})"
    try:
        alive = processes.process_alive(lease.holder_pid, lease.holder_started_at)
    except Exception as error:  # whatever it is, the runner may be alive
        raise _unknown(runner, error) from error
    if alive:
        raise _refusal(f"{runner} is alive", _HINT)


def _check_harness(
    lease: Lease, attempt_started_at: int | None, home: Path, processes: ProcessCheck
) -> None:
    task_dir = home / "tasks" / str(lease.task_id)
    group = _recorded_group(lease, task_dir / "run" / "harness.pgid")
    if group is None:
        return
    pgid, started_at = group
    harness = f"the harness of task {lease.task_id} (process group {pgid})"
    try:
        if attempt_started_at is None:  # only a damaged database has no attempt for a lease
            raise LookupError
        gone = _group_gone(
            pgid, started_at, attempt_started_at, task_dir / "work" / "tmp", processes
        )
    except Exception as error:  # whatever it is, the group may be there
        raise _unknown(harness, error) from error
    if not gone:
        raise _refusal(f"{harness} isn't gone", _HINT)


def _recorded_group(lease: Lease, path: Path) -> tuple[int, int | None] | None:
    """The harness group's ID and its leader's start time, from the lease or else from the file.

    None if there is no such file either: the harness never started. Refuses if there is something
    at ``path`` that doesn't name a group.
    """
    if lease.harness_pgid is not None:
        return lease.harness_pgid, lease.harness_started_at
    harness = f"the harness of task {lease.task_id}"
    try:
        group = _read_pgid_file(path)
    except OSError as error:
        raise _unknown(harness, error) from error
    if group is None and os.path.lexists(path):
        raise _refusal(f"can't tell whether {harness} has ended: {path} names no group", _HINT)
    return group


def _group_gone(
    pgid: int,
    started_at: int | None,
    attempt_started_at: int,
    tmpdir: Path,
    processes: ProcessCheck,
) -> bool:
    """Whether nothing is left of the harness group. The daemon's ``Leases`` has the same rule."""
    leader = processes.process_started_at(pgid)
    if leader is not None:
        # Without a recorded time, nothing says that the leader is another one.
        return started_at is not None and leader != started_at
    if processes.group_gone(pgid):
        return True
    # The harness started after its attempt did. ``started_at`` can't be compared with the boot:
    # its unit depends on the platform.
    restarted = processes.restarted_since(attempt_started_at)
    return restarted and not processes.group_has_tmpdir(pgid, tmpdir)


def _build_no_context(*_: object) -> None:
    raise NotImplementedError("a reset starts no runner")


def _real(path: Path) -> Path:
    """Where ``path`` really is, whether or not it exists. Refuses if that can't be found out."""
    try:
        try:
            return Path(os.path.realpath(path, strict=True))
        except FileNotFoundError:
            return Path(os.path.realpath(path))
    except OSError as error:
        raise _refusal(
            f"can't tell where {path} really is: {error.strerror}", "check the links in it"
        ) from error


def _outside(what: str, home: Path) -> ResetRefused:
    return _refusal(
        f"{what} is really outside the home {home}", "move it into the home, or use another --home"
    )


def _unknown(what: str, error: Exception) -> ResetRefused:
    # Only the type: the message may hold anything.
    return _refusal(f"can't tell whether {what} has ended ({type(error).__name__})", _HINT)


def _refusal(problem: str, hint: str) -> ResetRefused:
    return ResetRefused(one_line(f"{problem}: {hint}"))
