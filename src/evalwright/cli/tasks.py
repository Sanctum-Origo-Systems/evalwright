"""The task commands: thin clients of the daemon's ``task.*`` methods (FR-13).

What a command raises, ``main`` prints as one line and turns into the exit code.
"""

import argparse
import json
import os
import sys
from collections.abc import Callable, Iterable

from evalwright.cli.client import ClientError, NoUsableAnswerError, call
from evalwright.cli.text import one_line
from evalwright.core.clock import Clock
from evalwright.daemon.rpc import INVALID_PARAMS

CALL_SECONDS = 30.0
"""How long a call may take. The daemon itself waits up to 5 s for a locked database."""

_MAYBE_ADDED = "the task may have been added: look with evalwright status before adding it again"


class SourceRefusedError(ClientError):
    """The daemon can't use the source it was given: a usage error.

    The text is the daemon's, unless that is blank.
    """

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
        result = call("task.add", params, home=args.home, timeout=CALL_SECONDS)
        _report(
            args,
            result,
            lambda: [f"task {result['task_id']} added, label {result['label']}"],
            done=f"task {result.get('task_id')} was added, but ",
        )
    except KeyboardInterrupt as error:
        raise ClientError(f"interrupted: {_MAYBE_ADDED}") from error
    except NoUsableAnswerError as error:
        raise ClientError(f"{error.what}: {_MAYBE_ADDED}") from error
    except ClientError as error:
        if error.code != INVALID_PARAMS:
            raise
        # The URL is the only param that the user chose.
        text = error.message
        if not text.strip():
            text = "the daemon refused the URL without a reason: see evalwright add mr --help"
        raise SourceRefusedError(text) from error
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    result = call("task.list", {}, home=args.home, timeout=CALL_SECONDS)
    _report(args, result, lambda: _status_lines(result["tasks"], args.clock))
    return 0


def _report(
    args: argparse.Namespace,
    result: dict[str, object],
    lines: Callable[[], Iterable[str]],
    *,
    done: str = "",
) -> None:
    """Print the ``result`` of a call: as it is with ``--json``, else as ``lines``.

    If the output can't be written, ``done`` starts the error's text: what the call did anyway.
    """
    if args.json:
        output = [json.dumps(result, sort_keys=True)]
    else:
        try:
            output = [one_line(line) for line in lines()]
        except (KeyError, TypeError, AttributeError) as error:
            raise NoUsableAnswerError(
                "the daemon's answer has the wrong shape: "
                "it may be another version of evalwright, so restart it",
                "then try again",
            ) from error
    try:
        for line in output:
            print(line)
        if sys.stdout is not None:  # None if it was closed before the start
            sys.stdout.flush()  # not left to Python's exit, where a failure can't be handled
    except OSError as error:
        _discard_stdout()
        if isinstance(error, BrokenPipeError):
            return  # the reader has what it wanted
        raise ClientError(
            f"{done}the output can't be written: {error.strerror}: check the disk it goes to"
        ) from error


def _discard_stdout() -> None:
    """Send what is left in the buffer of stdout nowhere, or Python fails on it again at exit."""
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, sys.stdout.fileno())
    os.close(devnull)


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
