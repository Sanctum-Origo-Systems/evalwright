"""The task commands: thin clients of the daemon's ``task.*`` methods (FR-13).

What a command raises, ``main`` prints as one line and turns into the exit code.
"""

import argparse
import json
from collections.abc import Callable, Iterable

from evalwright.cli.client import ClientError, call
from evalwright.core.clock import Clock
from evalwright.daemon.rpc import INVALID_PARAMS


class SourceRefusedError(ClientError):
    """The daemon can't use the source it was given: a usage error. The text is the daemon's."""

    exit_code = 2


def add_commands(
    commands: argparse._SubParsersAction, add_flags: Callable[[argparse.ArgumentParser], None]
) -> None:
    """Add this module's commands. ``add_flags`` gives a command's parser the global flags."""
    add = commands.add_parser("add", help="queue a task")
    add_flags(add)
    templates = add.add_subparsers(dest="template", metavar="<template>", required=True)
    mr = templates.add_parser("mr", help="review a PR or MR")
    add_flags(mr)
    mr.add_argument("url", metavar="<url>", help="where the PR or MR is")
    mr.set_defaults(func=_cmd_add_mr)
    status = commands.add_parser("status", help="list the tasks, the newest first")
    add_flags(status)
    status.set_defaults(func=_cmd_status)


def _cmd_add_mr(args: argparse.Namespace) -> int:
    params = {"class": "mr_review", "template": "mr", "source": args.url}
    try:
        result = call("task.add", params, home=args.home)
    except ClientError as error:
        if error.code != INVALID_PARAMS:
            raise
        # The URL is the only param that the user chose.
        raise SourceRefusedError(error.message) from error
    _report(args, result, lambda: [f"task {result['task_id']} added, label {result['label']}"])
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    result = call("task.list", {}, home=args.home)
    _report(args, result, lambda: _status_lines(result["tasks"], args.clock))
    return 0


def _report(
    args: argparse.Namespace, result: dict[str, object], lines: Callable[[], Iterable[str]]
) -> None:
    """Print the ``result`` of a call: as it is with ``--json``, else as ``lines``."""
    if args.json:
        print(json.dumps(result, sort_keys=True))
        return
    for line in lines():
        print(line)


def _status_lines(tasks: list[dict[str, object]], clock: Clock) -> list[str]:
    """A line per task, in columns as wide as their longest value."""
    now = clock.now()
    rows = [
        (
            str(task["task_id"]),
            task["state"],
            task["label"],
            task["class"],
            _age(now - task["created_at"]),
            f"attempts {task['attempts']}",
        )
        for task in tasks
    ]
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]


def _age(seconds: int) -> str:
    """The age in its largest whole unit, up to days."""
    seconds = max(seconds, 0)  # the clock may have been set back since
    for unit, size in (("d", 86_400), ("h", 3_600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"
