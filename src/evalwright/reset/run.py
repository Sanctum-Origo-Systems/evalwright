"""Carry out a confirmed reset: stop the daemon, check everything again, export, then delete.

It only connects the steps. What each one does and refuses is in its own module.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType

from evalwright.config.load import Config, load
from evalwright.core.clock import Clock
from evalwright.reset.apply import apply_plan
from evalwright.reset.checks import (
    ProcessCheck,
    _refusal,
    check_containment,
    check_leases,
    check_tasks_without_rows,
)
from evalwright.reset.export import verify_export, write_export
from evalwright.reset.plan import HOME_FILES, ResetFlags, ResetPlan, StoreSnapshot
from evalwright.reset.plan import plan as make_plan
from evalwright.reset.snapshot import read_snapshots
from evalwright.reset.stop import keep_daemons_out, stop_daemon
from evalwright.retention.remove import size_of


@dataclass(frozen=True, kw_only=True)
class ResetSummary:
    """What a reset has deleted. All zero if there was nothing to delete."""

    rows: int  # without those of ``audit``, which are in the export
    folders: int  # entries of tasks/, evidence/ and evals/, without the config and key files
    freed_bytes: int  # of every deleted path, those files too, but not of the database


def run(
    plan: ResetPlan,
    flags: ResetFlags,
    home: Path,
    clock: Clock,
    *,
    stop_daemon: Callable[[Config], None] = stop_daemon,
    write_export: Callable[[Path, Path, Clock], Path] = write_export,
    replan: Callable[[Config], tuple[ResetPlan, StoreSnapshot]] | None = None,
    processes_alive: ProcessCheck | None = None,
) -> ResetSummary:
    """Delete what ``plan`` lists in ``home``. ``flags`` are those that it was made with.

    ``dry_run`` isn't looked at: for a dry run, the caller doesn't call this. ``replan`` gives the
    plan for the home as it is now and the rows it was made from, by default from one call of
    ``read_snapshots``. ``processes_alive`` is as in ``check_leases``.

    Raises ``ResetRefused`` if a check fails or the home no longer matches ``plan``, and otherwise
    what the failed step raises. Until the export is verified, no row and no folder has changed.
    After that, the database keeps all its rows until the folders are gone, and a new plan then does
    the rest.
    """
    config = load(home)
    stop_daemon(config)
    with keep_daemons_out(config):
        # From here on, turning a link in either path to something else changes nothing.
        home = Path(os.path.realpath(home, strict=True))
        real = load(home)
        if real.data != config.data:  # the locks may not be those of the database it names now
            raise _refusal(
                f"the config of {home} has changed since the reset began", "run the reset again"
            )
        database = Path(os.path.realpath(real.db_path()))
        config = replace(real, data=MappingProxyType({**real.data, "db": str(database)}))

        current, rows = _replan(config, flags) if replan is None else replan(config)
        if current != plan:
            raise _refusal(
                "what the reset would delete has changed since it was confirmed",
                "run the reset again and look at the new list",
            )
        check_leases(rows, home, processes_alive)
        check_tasks_without_rows(rows, current.paths, home, processes_alive)
        check_containment(config, current.paths)
        if current.empty:
            return ResetSummary(rows=0, folders=0, freed_bytes=0)

        # Before the export, so that a path that can't be measured leaves no file.
        freed_bytes = sum(size_of((home / path).parent, Path(path).name) for path in current.paths)
        if _is_there(database):
            verify_export(write_export(database, home, clock), database)
        apply_plan(current, home, database)
        return ResetSummary(
            rows=len(current.rows),
            folders=sum(path not in HOME_FILES for path in current.paths),
            freed_bytes=freed_bytes,
        )


def _replan(config: Config, flags: ResetFlags) -> tuple[ResetPlan, StoreSnapshot]:
    rows, folders = read_snapshots(config)
    return make_plan(rows, folders, flags), rows


def _is_there(database: Path) -> bool:
    """Whether there is a database. ``Path.exists`` would hide one that can't be looked at."""
    try:
        database.stat()
    except FileNotFoundError:
        return False
    return True
