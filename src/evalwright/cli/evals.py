"""``eval --replay``: grade the recorded runs again, through the daemon (FR-18a).

SPEC.md#replayed-eval-runs. The command only starts the eval run and waits for its result.

What the command raises, ``main`` prints as one line and turns into the exit code.
"""

import argparse
import sys
from collections.abc import Callable

from evalwright.cli import tasks
from evalwright.cli.client import ClientError, call
from evalwright.cli.text import one_line

_POLL_SECONDS = 1
_MAYBE_STARTED = "the eval run may have started: look with evalwright status"


class LiveEvalError(ClientError):
    """An eval run without ``--replay`` was asked for: a usage error."""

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
    command.set_defaults(func=_cmd_eval)


def _cmd_eval(args: argparse.Namespace) -> int:
    if not args.replay:
        raise LiveEvalError("live eval runs aren't available yet: use evalwright eval --replay")
    with tasks.without_an_answer(_MAYBE_STARTED):
        run = call("eval.run", {"mode": "replay"}, home=args.home, timeout=tasks.CALL_SECONDS)
        with tasks.expected_shape():
            eval_run_id, count = run["eval_run_id"], len(run["task_ids"])
    started = f"eval run {eval_run_id} started: {count} tasks, wait for the result"
    print(one_line(started), file=sys.stderr, flush=True)
    with tasks.without_an_answer(f"eval run {eval_run_id} goes on: look with evalwright status"):
        result = _wait_for_result(args, eval_run_id)
    tasks.report(args, result, lambda: _lines(result))
    return 0 if result["passed"] is True else 1


def _wait_for_result(args: argparse.Namespace, eval_run_id: int) -> dict[str, object]:
    """The first report of the eval run that says whether it passed."""
    while True:
        params = {"eval_run_id": eval_run_id}
        result = call("eval.report", params, home=args.home, timeout=tasks.CALL_SECONDS)
        with tasks.expected_shape():
            if result["passed"] is not None:
                return result
        args.wait(_POLL_SECONDS)


def _lines(result: dict[str, object]) -> list[str]:
    outcome = "passed" if result["passed"] is True else "failed"
    lines = [f"eval run {result['eval_run_id']} {outcome}: {result['mode']}, k {result['k']}"]
    for entry in result["graders"]:
        counts = f"{entry['passed']} of {entry['counted']}"
        lines.append(f"{entry['fixture']}  {entry['grader']}: {counts}")
    return lines
