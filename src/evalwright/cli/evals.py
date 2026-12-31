"""``eval``: run fixtures through the daemon and count what the graders say (FR-18a).

``--replay`` grades the recorded runs again (SPEC.md#replayed-eval-runs), and ``--live`` lets the
real harness review the fixtures (SPEC.md#live-eval-runs). The command only starts the eval run and
waits for its result. The number of paid runs is checked by the daemon.

What the command raises, ``main`` prints as one line and turns into the exit code.
"""

import argparse
import sys
from collections.abc import Callable

from evalwright.cli import tasks
from evalwright.cli.client import ClientError, call
from evalwright.cli.text import one_line
from evalwright.core.types import TERMINAL_STATES, TaskState, TerminalReason
from evalwright.daemon.rpc import INVALID_PARAMS

_POLL_SECONDS = 1
_MAYBE_STARTED = "the eval run may have started: look with evalwright status"


class EvalUsageError(ClientError):
    """The flags of ``eval`` don't go together: a usage error."""

    exit_code = 2


def add_commands(
    commands: argparse._SubParsersAction, add_flags: Callable[[argparse.ArgumentParser], None]
) -> None:
    """Add this module's command. ``add_flags`` gives a command's parser the global flags."""
    command = commands.add_parser("eval", help="run the fixtures and grade the results")
    add_flags(command)
    command.add_argument(
        "--replay", action="store_true", help="replay recorded runs: no model and no login is used"
    )
    command.add_argument(
        "--live",
        action="store_true",
        help="review the made-up changes with real harness runs, which use quota or cost money",
    )
    command.add_argument(
        "--paid-runs",
        metavar="<n>",
        type=int,
        help="how many runs --live starts: without the right number, it only says which that is",
    )
    command.add_argument(
        "--only", metavar="<fixture>", help="review just this made-up change with --live"
    )
    command.add_argument(
        "--endpoint",
        metavar="<id>",
        help="run --live on this endpoint of the config, not on the first one that fits",
    )
    command.set_defaults(func=_cmd_eval)


def _cmd_eval(args: argparse.Namespace) -> int:
    params = _run_params(args)
    with tasks.without_an_answer(_MAYBE_STARTED):
        run = _start(args, params)
        with tasks.expected_shape():
            eval_run_id = run["eval_run_id"]
            started = f"eval run {eval_run_id} started: {_what_runs(run, live=args.live)}"
    print(one_line(started), file=sys.stderr, flush=True)
    with tasks.without_an_answer(f"eval run {eval_run_id} goes on: look with evalwright status"):
        result = _wait_for_result(args, eval_run_id)
        with tasks.expected_shape():
            if args.live:  # whatever the reviews found
                good = all(map(_ended_ok, result["tasks"]))
            else:
                good = result["passed"] is True
    tasks.report(args, result, lambda: _lines(result))
    return 0 if good else 1


def _run_params(args: argparse.Namespace) -> dict[str, object]:
    """The params of ``eval.run``. Raises ``EvalUsageError`` for flags that don't go together."""
    if args.live == args.replay:
        raise EvalUsageError("name either --live or --replay: see evalwright eval --help")
    params = {"mode": "live" if args.live else "replay"}
    if args.paid_runs is not None:
        params["paid_runs"] = args.paid_runs
    if args.only is not None:
        params["fixture"] = args.only
    if args.endpoint is not None:
        params["endpoint"] = args.endpoint
    if args.replay and len(params) > 1:
        flags = "--paid-runs, --only and --endpoint"
        raise EvalUsageError(f"{flags} don't work with --replay: leave them out")
    return params


def _start(args: argparse.Namespace, params: dict[str, object]) -> dict[str, object]:
    try:
        return call("eval.run", params, home=args.home, timeout=tasks.CALL_SECONDS)
    except ClientError as error:
        # The user chose what is wrong in the params, so the daemon's own words are the answer.
        if not args.live or error.code != INVALID_PARAMS or not error.message.strip():
            raise
        raise ClientError(error.message) from error


def _what_runs(run: dict[str, object], *, live: bool) -> str:
    task_ids = run["task_ids"]
    if not live:
        return f"{len(task_ids)} tasks, wait for the result"
    ids = f"tasks {task_ids[0]} to {task_ids[-1]}"  # one transaction added them, so none is between
    return f"{len(task_ids)} paid runs on the endpoint {run['endpoint']}, {ids}"


def _ended_ok(task: dict[str, object]) -> bool:
    # The state too: the attempt of a cancelled task may still have ended ok.
    return task["state"] == TaskState.GRADED and task["terminal_reason"] == TerminalReason.OK


def _wait_for_result(args: argparse.Namespace, eval_run_id: int) -> dict[str, object]:
    """The first report of the eval run in which every task is over."""
    while True:
        params = {"eval_run_id": eval_run_id}
        result = call("eval.report", params, home=args.home, timeout=tasks.CALL_SECONDS)
        with tasks.expected_shape():
            if all(task["state"] in TERMINAL_STATES for task in result["tasks"]):
                return result
        args.wait(_POLL_SECONDS)


def _lines(result: dict[str, object]) -> list[str]:
    how = f"{result['mode']}, k {result['k']}"
    if result["mode"] == "live":  # it has no verdict
        outcome, how = "ended", f"{how}, endpoint {result['endpoint']}"
    else:
        outcome = "passed" if result["passed"] is True else "failed"
    lines = [f"eval run {result['eval_run_id']} {outcome}: {how}"]
    for entry in result["graders"]:
        counts = f"{entry['passed']} of {entry['counted']}"
        lines.append(f"{entry['fixture']}  {entry['grader']}: {counts}")
    return lines
