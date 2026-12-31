"""``eval``: run fixtures through the daemon and count what the graders say (FR-18a).

``--replay`` grades the recorded runs again (SPEC.md#replayed-eval-runs), and ``--live`` lets the
real harness review the fixtures (SPEC.md#live-eval-runs). The command only starts the eval run and
waits for its result. The number of paid runs is checked by the daemon. ``--report`` starts nothing
and shows an eval run again.

What the command raises, ``main`` prints as one line and turns into the exit code.
"""

import argparse
import statistics
import sys
from collections.abc import Callable

from evalwright.cli import tasks
from evalwright.cli.client import ClientError, call
from evalwright.cli.text import one_line
from evalwright.core.types import TERMINAL_STATES, TaskState, TerminalReason
from evalwright.daemon.rpc import INVALID_PARAMS

_POLL_SECONDS = 1
_MAYBE_STARTED = "the eval run may have started: look with evalwright status"

_PROMPT_CHARS = 8  # how much of the prompt's hash is shown
_FIXTURE_COLUMNS = 20  # the least width of that column

# The graders that have a column of their own.
_FOUND = "planted_found"
_LEFT_ALONE = "distractor_not_flagged"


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
    command.add_argument(
        "--report",
        metavar="<id>",
        type=int,
        help="start nothing, and show the eval run with this ID, also one that is going on",
    )
    command.set_defaults(func=_cmd_eval)


def _cmd_eval(args: argparse.Namespace) -> int:
    if args.report is not None:
        return _show_report(args)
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


def _show_report(args: argparse.Namespace) -> int:
    """``--report``: print the eval run as it is now. Whatever it says, that is exit 0."""
    values = (args.paid_runs, args.only, args.endpoint)
    if args.live or args.replay or any(value is not None for value in values):
        flags = "--live, --replay, --paid-runs, --only and --endpoint"
        raise EvalUsageError(f"{flags} don't work with --report: leave them out")
    result = _report_of(args, args.report)
    tasks.report(args, result, lambda: _lines(result))
    return 0


def _report_of(args: argparse.Namespace, eval_run_id: int) -> dict[str, object]:
    params = {"eval_run_id": eval_run_id}
    return call("eval.report", params, home=args.home, timeout=tasks.CALL_SECONDS)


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
        result = _report_of(args, eval_run_id)
        with tasks.expected_shape():
            if all(task["state"] in TERMINAL_STATES for task in result["tasks"]):
                return result
        args.wait(_POLL_SECONDS)


def _lines(result: dict[str, object]) -> list[str]:
    """The report as text. That of a live run has its setup, its cost and a table of the finds."""
    live = result["mode"] == "live"
    how = f"{result['mode']}, k {result['k']}"
    if live:
        prompt = result["prompt_sha256"]
        shown = "unknown" if prompt is None else prompt[:_PROMPT_CHARS]
        how = f"{how}, endpoint {result['endpoint']}, prompt {shown}"
    run = f"eval run {result['eval_run_id']}"
    states = [task["state"] for task in result["tasks"]]
    over = sum(state in TERMINAL_STATES for state in states)
    if over < len(states):
        lines = [f"{run} is going on: {over} of {len(states)} tasks are over", how]
    elif live:  # it has no verdict
        lines = [f"{run} ended: {how}"]
    else:
        lines = [f"{run} {'passed' if result['passed'] is True else 'failed'}: {how}"]
    if live:
        lines += [_cost_line(result["attempts"]), *_find_lines(result)]
    else:
        for entry in result["graders"]:
            counts = f"{entry['passed']} of {entry['counted']}"
            lines.append(f"{entry['fixture']}  {entry['grader']}: {counts}")
    # Escaped before it is wrapped: an escape is longer than its character.
    return [piece for line in lines for piece in tasks.wrap(one_line(line))]


def _cost_line(attempts: list[dict[str, object]]) -> str:
    """What the attempts ran with, and what they took. A value that is None is left out."""

    def known(name: str) -> list:
        return [attempt[name] for attempt in attempts if attempt[name] is not None]

    models = " and ".join(sorted(set(known("model")))) or "unknown"
    versions = " and ".join(sorted(set(known("harness_version")))) or "unknown"
    costs, times = known("cost_usd"), known("duration_ms")
    count = "1 attempt" if len(attempts) == 1 else f"{len(attempts)} attempts"
    cost = f"${sum(costs):.2f}" if costs else "cost unknown"
    time = f"median {statistics.median(times) / 1000:.0f} s" if times else "time unknown"
    return f"model {models}, Claude Code {versions}, {count}, {cost}, {time}"


def _find_lines(result: dict[str, object]) -> list[str]:
    """How often the bug was found and the trap left alone in each fixture, then what to look at.

    A task that failed without an attempt has no grades, so it is a miss. A cancelled one isn't
    counted.
    """
    fixtures = {task["task_id"]: task["fixture"] for task in result["tasks"]}
    counted: dict[str, list[int]] = {fixture: [] for fixture in fixtures.values()}
    cancelled = []
    for task in result["tasks"]:
        if task["state"] == TaskState.CANCELLED:
            cancelled.append(task["task_id"])
        elif task["state"] in TERMINAL_STATES:
            counted[task["fixture"]].append(task["task_id"])
    failed: dict[str, dict[str, list[int]]] = {fixture: {} for fixture in counted}
    for entry in result["graders"]:
        failed[entry["fixture"]][entry["grader"]] = entry["failed_task_ids"]

    def named(task_ids: list[int]) -> str:
        return ", ".join(f"task {task_id} {fixtures[task_id]}" for task_id in task_ids)

    width = max(_FIXTURE_COLUMNS, *map(len, counted))
    lines = [f"{'fixture':<{width}} {'bug found':<10} trap left alone"]
    not_found: list[int] = []
    not_run: list[int] = []  # the tasks of a fixture that no other grader has graded
    others: dict[str, list[int]] = {}  # by grader, the tasks that it didn't pass
    for fixture, task_ids in counted.items():
        by_grader = failed[fixture]
        # Without an entry, the grader has graded no task of the fixture.
        missed = by_grader.pop(_FOUND, task_ids)
        flagged = by_grader.pop(_LEFT_ALONE, task_ids)
        found = f"{len(task_ids) - len(missed)} of {len(task_ids)}"
        left_alone = f"{len(task_ids) - len(flagged)} of {len(task_ids)}"
        lines.append(f"{fixture:<{width}} {found:<10} {left_alone}")
        not_found += missed
        if not by_grader:
            not_run += task_ids
        for grader, ids in by_grader.items():
            others.setdefault(grader, []).extend(ids)
    checks = [f"{grader}: {named(ids)}" for grader, ids in others.items() if ids]
    if not_run:
        checks.append(f"not run: {named(not_run)}")
    if not checks:
        checks = ["all passed" if others else "none ran"]
    lines.append(f"other checks: {'; '.join(checks)}")
    if not_found:
        lines.append(f"not found: {named(not_found)}")
    if cancelled:
        lines.append(f"cancelled, so not counted: {named(cancelled)}")
    return lines
