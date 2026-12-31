"""The task commands: thin clients of the daemon's ``task.*`` methods (FR-7, FR-13).

``gates.py`` uses ``call_for_task``, ``without_an_answer``, ``expected_shape``, ``report`` and
``shown_gate_status`` too. ``clean.py`` uses the middle three of these, and ``doctor.py`` uses
``report``. ``evals.py`` uses the middle three and ``wrap``.

What a command raises, ``main`` prints as one line and turns into the exit code.
"""

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from evalwright.cli.client import ClientError, NoUsableAnswerError, call
from evalwright.cli.text import fitting, one_line
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.daemon.rpc import INVALID_PARAMS
from evalwright.drivers.gitlab_url import _BRANCH

CALL_SECONDS = 30.0
"""How long a call may take. The daemon itself waits up to 5 s for a locked database."""

_MAX_ABOUT_CHARS = 20_000  # as many as meta.json has of the commit messages
_MAX_ABOUT_BYTES = 4 * _MAX_ABOUT_CHARS  # a character has at most 4 bytes in UTF-8

_MAYBE_ADDED = "the task may have been added: look with evalwright status before adding it again"

# What ``show`` prints of a task and of each attempt: in this order, under the daemon's names.
_TASK_FIELDS = (
    "class",
    "template",
    "source",
    "label",
    "state",
    "pinned",
    "created_at",
    "finished_at",
    "purged_at",
    "gate_status",
    "decision",
    "decided_at",
    "fail_code",
    "fail_reason",
    "status_line",
)
_ATTEMPT_FIELDS = (
    "state",
    "error_code",
    "terminal_reason",
    "endpoint",
    "harness",
    "harness_version",
    "model",
    "started_at",
    "ended_at",
    "duration_ms",
    "num_turns",
    "input_tokens",
    "output_tokens",
    "cost_usd",
)


class SourceRefusedError(ClientError):
    """The daemon can't use the source it was given: a usage error.

    The text is the daemon's, unless that is blank.
    """

    exit_code = 2


class AboutRefusedError(ClientError):
    """The file for ``--about`` can't be used: a usage error. The text quotes nothing of it."""

    exit_code = 2

    def __init__(self, problem: str) -> None:
        super().__init__(f"the file for --about {problem}")


class TargetRefusedError(ClientError):
    """The branch for ``--target`` isn't allowed: a usage error. The text doesn't repeat it."""

    exit_code = 2

    def __init__(self) -> None:
        super().__init__(
            "--target can't be used: a branch is 1 to 200 ASCII letters, digits, _, -, . and /"
        )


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
    mr.add_argument(
        "--about",
        metavar="<file>",
        help="a file with the title and description of the PR or MR, or - for stdin",
    )
    mr.add_argument(
        "--target",
        metavar="<branch>",
        help="the branch that the PR or MR goes into; without this option, the one that ?target= "
        "in the URL names, or else the project's default branch",
    )
    mr.set_defaults(func=_cmd_add_mr)
    status = commands.add_parser("status", help="list the tasks, the newest first")
    add_flags(status)
    status.set_defaults(func=_cmd_status)
    show = commands.add_parser("show", help="show a task, its attempts and the sizes of its files")
    show.set_defaults(func=_cmd_show)
    cancel = commands.add_parser("cancel", help="cancel a task that has not ended")
    cancel.set_defaults(func=_cmd_cancel)
    pin = commands.add_parser("pin", help="keep a task's files until it is unpinned")
    pin.set_defaults(func=_cmd_pin, pinned=True)
    unpin = commands.add_parser("unpin", help="let a sweep delete a task's files again")
    unpin.set_defaults(func=_cmd_pin, pinned=False)
    for command in (show, cancel, pin, unpin):
        add_flags(command)
        command.add_argument("task_id", metavar="<id>", type=int, help="the ID of the task")


def _cmd_add_mr(args: argparse.Namespace) -> int:
    source = args.url if args.target is None else _with_target(args.url, args.target)
    params = {"class": "mr_review", "template": "mr", "source": source}
    if args.about is not None:
        params["text"] = _read_about(args.about)
    try:
        with without_an_answer(_MAYBE_ADDED):
            result = call("task.add", params, home=args.home, timeout=CALL_SECONDS)
            report(
                args,
                result,
                lambda: [f"task {result['task_id']} added, label {result['label']}"],
                done=f"task {result.get('task_id')} was added, but ",
            )
    except ClientError as error:
        if error.code != INVALID_PARAMS:
            raise
        # Of the params that the user chose, only the URL can be wrong: the rest was checked.
        text = error.message
        if not text.strip():
            text = "the daemon refused the URL without a reason: see evalwright add mr --help"
        raise SourceRefusedError(text) from error
    return 0


def _with_target(url: str, branch: str) -> str:
    """``url`` with ``?target=<branch>`` in place of its query and fragment.

    Raises ``TargetRefusedError`` for a branch that isn't allowed: a ``#`` or ``&`` in it would cut
    the name short, and the task would compare with another branch.
    """
    if _BRANCH.fullmatch(branch) is None:
        raise TargetRefusedError
    return f"{re.split('[?#]', url, maxsplit=1)[0]}?target={branch}"


def _read_about(name: str) -> str:
    """The text of the file ``name``, or of stdin if that is ``-``, with the line breaks it has.

    Raises ``AboutRefusedError`` if it can't be read, or isn't UTF-8 of an allowed length.
    """
    is_stdin = name == "-"
    if is_stdin and sys.stdin is None:  # None if it was closed before the start
        raise AboutRefusedError("can't be read: stdin is closed: name a file instead")
    data = b""
    try:
        # Unbuffered, because a buffer would read more than it is asked for.
        source = sys.stdin.fileno() if is_stdin else name
        with open(source, "rb", buffering=0, closefd=not is_stdin) as file:
            # One byte over the limit is enough to know that the text is too long.
            while piece := os.read(file.fileno(), _MAX_ABOUT_BYTES + 1 - len(data)):
                data += piece
    except OSError as error:
        raise AboutRefusedError(f"can't be read: {error.strerror}: check its path") from error
    too_long = f"is over {_MAX_ABOUT_CHARS:,} characters: shorten it"
    if len(data) > _MAX_ABOUT_BYTES:  # checked first: its last character may be cut
        raise AboutRefusedError(too_long)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise AboutRefusedError("is not UTF-8: save it as UTF-8") from None
    if len(text) > _MAX_ABOUT_CHARS:
        raise AboutRefusedError(too_long)
    if not text.strip():
        raise AboutRefusedError("is empty: copy the title and description into it")
    return text


def _cmd_status(args: argparse.Namespace) -> int:
    result = call("task.list", {}, home=args.home, timeout=CALL_SECONDS)
    report(args, result, lambda: _status_lines(result["tasks"], args.clock))
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    result = call_for_task("task.show", args)
    report(args, result, lambda: _show_lines(result, args.clock, args.home))
    return 0


def _cmd_cancel(args: argparse.Namespace) -> int:
    maybe = f"the task may have been cancelled: look with evalwright show {args.task_id}"
    with without_an_answer(maybe):
        result = call_for_task("task.cancel", args)
        report(
            args,
            result,
            lambda: [f"task {result['task_id']} {result['state']}"],
            done=f"task {args.task_id} was cancelled, but ",
        )
    return 0


def _cmd_pin(args: argparse.Namespace) -> int:
    """``pin`` and ``unpin``: ``args.pinned`` says which."""
    done = "pinned" if args.pinned else "unpinned"
    maybe = f"the task may have been {done}: look with evalwright show {args.task_id}"
    with without_an_answer(maybe):
        params = {"task_id": args.task_id, "pinned": args.pinned}
        result = call_for_task("task.pin", args, params)
        report(
            args,
            result,
            lambda: [_pin_line(result)],
            done=f"task {args.task_id} was {done}, but ",
        )
    return 0


def _pin_line(result: dict[str, object]) -> str:
    if result["pinned"]:
        return f"task {result['task_id']} pinned"
    after = "its files go at the next sweep if their time is over"
    return f"task {result['task_id']} unpinned: {after}"


def call_for_task(
    method: str,
    args: argparse.Namespace,
    params: dict[str, object] | None = None,
    more_hints: Mapping[ErrorCode, str] | None = None,
) -> dict[str, object]:
    """Call a method on the task the user named. A refusal names that task and gets a hint.

    Without ``params``, the only one is the task's ID.
    """
    task_id = args.task_id
    if params is None:
        params = {"task_id": task_id}
    hints = {
        ErrorCode.NOT_FOUND: "list the tasks with evalwright status",
        ErrorCode.INVALID_STATE: f"look at the task with evalwright show {task_id}",
        **(more_hints or {}),
    }
    try:
        return call(method, params, home=args.home, timeout=CALL_SECONDS)
    except EvalwrightError as error:
        if error.code not in hints:
            raise
        message = f"task {task_id}: {error.message or error.code.name}"
        data = {"hint": hints[error.code]} | (error.data or {})
        raise EvalwrightError(error.code, message, data) from error


@contextmanager
def without_an_answer(maybe: str) -> Iterator[None]:
    """Around a call that changes something: if no usable answer comes, the error says ``maybe``."""
    try:
        yield
    except KeyboardInterrupt as error:
        raise ClientError(f"interrupted: {maybe}") from error
    except NoUsableAnswerError as error:
        raise ClientError(f"{error.what}: {maybe}") from error


@contextmanager
def expected_shape() -> Iterator[None]:
    """Around reading an answer: one of the wrong shape is a ``NoUsableAnswerError``."""
    try:
        yield
    except (KeyError, TypeError, AttributeError) as error:
        raise NoUsableAnswerError(
            "the daemon's answer has the wrong shape: "
            "it may be another version of evalwright, so restart it",
            "then try again",
        ) from error


def report(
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
        with expected_shape():
            output = [one_line(line) for line in lines()]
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


def shown_gate_status(status: str | None) -> str | None:
    """A gate's status as it is printed: in capitals if its decision can't be trusted."""
    return status.upper() if status in ("tampered", "unverified") else status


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


def _show_lines(task: dict[str, object], clock: Clock, home: Path) -> list[str]:
    """The task, then each attempt: a line for each value it has and for each of its files.

    If the task waits for a decision, the last two lines say what to do next.
    """
    now = clock.now()
    attempts = task["attempts"]
    shown = task | {"gate_status": shown_gate_status(task["gate_status"])}
    lines = [f"task {task['task_id']}", *_value_lines(shown, _TASK_FIELDS, now)]
    if task["state"] == "queued" and task["not_before"] > now:
        lines.append(f"  not_before: in {_age(task['not_before'] - now)}")
    lines.append(f"  attempts: {len(attempts)}")
    for attempt in attempts:
        lines += [f"attempt {attempt['n']}", *_value_lines(attempt, _ATTEMPT_FIELDS, now)]
    if task["state"] == "waiting_gate":
        task_id = task["task_id"]
        is_tampered = task["gate_status"] == "tampered"
        decide = "then accept or reject this review draft"
        if is_tampered:
            decide = "the decision has to be made again"
        lines += [
            f"read the files in {home}/tasks/{task_id}/artifacts/",
            f"{decide}: evalwright accept {task_id} or evalwright reject {task_id}",
        ]
    # Escaped before it is wrapped: an escape is longer than its character.
    return [piece for line in lines for piece in wrap(one_line(line))]


def _value_lines(item: dict[str, object], names: Iterable[str], now: int) -> Iterator[str]:
    for name in names:
        value = item[name]
        if value is None:
            continue
        if name.endswith("_at"):
            value = f"{_age(now - value)} ago"
        elif isinstance(value, bool):
            value = "yes" if value else "no"
        yield f"  {name}: {value}"
    for file in item["files"]:
        # The path comes last, because it may hold any text, also what looks like a size.
        yield f"  file ({file['bytes']} bytes): {file['path']}"


def wrap(line: str) -> Iterator[str]:
    """``line`` in pieces that fit in ``MAX_COLUMNS``, all but the first one indented.

    It breaks at a space, which it drops, or else inside a word.
    """
    indent = " " * 6
    while (end := fitting(line)) < len(line):
        space = line.rfind(" ", len(indent) + 1, end + 1)
        if space == -1:
            yield line[:end]
            line = indent + line[end:]
        else:
            yield line[:space]
            line = indent + line[space + 1 :]
    yield line


def _age(seconds: int) -> str:
    """The age in its largest whole unit, up to days."""
    seconds = max(seconds, 0)  # the clock may have been set back since
    for unit, size in (("d", 86_400), ("h", 3_600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"
