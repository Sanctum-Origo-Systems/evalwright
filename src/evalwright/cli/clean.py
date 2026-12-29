"""``clean`` and ``clean --dry-run``: delete what retention no longer keeps, or only list it (FR-7).

SPEC.md#retention. The command deletes nothing itself: it asks the daemon for a sweep. That takes
only what is due, so there is no confirmation.

What the command raises, ``main`` prints as one line and turns into the exit code.
"""

import argparse
import time
from collections.abc import Callable

from evalwright.cli import tasks
from evalwright.cli.client import call
from evalwright.cli.text import MAX_COLUMNS, columns, one_line, shorten

CLEAN_SECONDS = 600.0
"""How long either call may take: both measure every folder and hash the files of each review."""

_MAYBE_DELETING = "the daemon may still be deleting: look with evalwright clean --dry-run"
_KIND_COLUMNS = len("workspace")  # the longest kind
_GAP = "  "


def add_commands(
    commands: argparse._SubParsersAction, add_flags: Callable[[argparse.ArgumentParser], None]
) -> None:
    """Add this module's command. ``add_flags`` gives a command's parser the global flags."""
    clean = commands.add_parser("clean", help="delete the old files that are due now")
    add_flags(clean)
    clean.add_argument(
        "--dry-run", action="store_true", help="only list what would be deleted, and delete nothing"
    )
    clean.set_defaults(func=_cmd_clean)


def _cmd_clean(args: argparse.Namespace) -> int:
    if args.dry_run:
        result = call("clean.plan", {}, home=args.home, timeout=CLEAN_SECONDS)
        tasks.report(args, result, lambda: _lines(result, dry_run=True))
        return 0
    with tasks.without_an_answer(_MAYBE_DELETING):
        result = call("clean.run", {}, home=args.home, timeout=CLEAN_SECONDS)
        with tasks.expected_shape():
            held = result["held_until"] is not None
            failed = any(deletion["failed"] for deletion in result["deletions"])
        tasks.report(
            args,
            result,
            lambda: _lines(result, dry_run=False),
            done="the sweep has ended, but ",
        )
    return 1 if held or failed else 0


def _lines(result: dict[str, object], *, dry_run: bool) -> list[str]:
    """A line per path and per task that is kept, then the sum, then until when nothing goes."""
    deletions, kept = result["deletions"], result["kept"]
    failed = [not dry_run and deletion["failed"] for deletion in deletions]
    sizes = [
        "NOT DELETED" if has_failed else _size(deletion["bytes"])
        for deletion, has_failed in zip(deletions, failed, strict=True)
    ]
    task_width = max((len(_task(item["task_id"])) for item in [*deletions, *kept]), default=0)
    size_width = max(map(len, sizes), default=0)

    lines = []
    for deletion, size in zip(deletions, sizes, strict=True):
        start = _start(deletion["kind"], deletion["task_id"], task_width)
        start += size.ljust(size_width) + _GAP
        # Escaped before it is cut: an escape is longer than its character.
        path = one_line(deletion["path"])
        lines.append(start + shorten(path, MAX_COLUMNS - columns(start)))
    for item in kept:
        task_id, decision = item["task_id"], item["decision"].upper()
        lines.append(
            _start("kept", task_id, task_width)
            + f"its decision is {decision}: look with evalwright show {task_id}"
        )
    lines.append(_sum(len(deletions), sum(failed), result["bytes"], dry_run=dry_run))
    if result["held_until"] is not None:
        until = time.strftime("%Y-%m-%d %H:%M", time.localtime(result["held_until"]))
        lines.append(f"nothing is deleted before {until}: the clock went far ahead, check it")
    return lines


def _start(kind: str, task_id: int | None, task_width: int) -> str:
    """The first columns of a line. Without a task, the column for it is left out."""
    start = kind.ljust(_KIND_COLUMNS) + _GAP
    return start if task_id is None else start + _task(task_id).ljust(task_width) + _GAP


def _task(task_id: int | None) -> str:
    return "" if task_id is None else f"task {task_id}"


def _sum(count: int, failed: int, size: int, *, dry_run: bool) -> str:
    if count == 0:
        return "nothing to delete"
    done = count - failed
    folders = "1 folder" if done == 1 else f"{done} folders"
    line = f"{folders}, {_size(size)} {'would be deleted' if dry_run else 'deleted'}"
    if failed:
        line += f", {failed} failed: see the daemon's log, then run evalwright clean again"
    return line


def _size(size: int) -> str:
    """The size in kB, MB or GB of 1,000, with one decimal under 100."""
    value, unit = size / 1000, "kB"
    for larger in ("MB", "GB"):
        if value < 999.5:  # what is more would be rounded to 1000
            break
        value, unit = value / 1000, larger
    return f"{value:.1f} {unit}" if value < 99.95 else f"{value:.0f} {unit}"
