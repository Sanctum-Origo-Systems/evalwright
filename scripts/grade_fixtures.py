#!/usr/bin/env python3
"""How often reviews of the made-up merge requests found the planted bug.

    evalwright add mr fixture://mr-none-check          (three times or more for each fixture)
    uv run --locked python scripts/grade_fixtures.py 12-23

It asks the running daemon about the tasks, grades each ``artifacts/review.json`` with
``evals/graders.py`` and prints one table for each endpoint and prompt. To compare two of them, name
the tasks of both. It calls no model and changes nothing.

Grade before you decide: only a task that waits at its gate, or that failed, is graded. An accepted
draft would change the next review of the same fixture. Afterwards, ``evalwright cancel`` removes
the drafts from ``evalwright gates``.

Exit 0 when every task was graded, whatever was found, and 1 if one couldn't be.
"""

import argparse
import json
import os
import statistics
import sys
from collections import defaultdict
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NamedTuple

from evalwright.cli.client import DEFAULT_HOME, HOME_VARIABLE, ClientError, call
from evalwright.core.errors import EvalwrightError
from evalwright.worker.grading import load_graders

EVALS = Path(__file__).resolve().parents[1] / "evals"
GRADERS = ("planted_found", "distractor_not_flagged")  # the ones that need an answer key
PREFIX = "fixture://"

Show = Callable[[int], dict]


class CannotGrade(Exception):
    """A task can't be graded. The text says which and why."""


class Graded(NamedTuple):
    task_id: int
    fixture: str
    setup: tuple[str, str]  # endpoint and prompt
    model: str | None  # None for an attempt that ended without a result, like the next three
    version: str | None
    details: dict[str, tuple[bool, str]]  # by grader
    places: list[str]  # of the comments above a nit
    cost: float | None
    seconds: float | None


def task_ids(texts: Sequence[str]) -> list[int]:
    """``["3", "12-14"]`` as ``[3, 12, 13, 14]``. Raises ``ValueError``."""
    ids: list[int] = []
    for text in texts:
        first, dash, last = text.partition("-")
        ids += range(int(first), int(last if dash else first) + 1)
    if not ids:
        raise ValueError("no task")
    return sorted(set(ids))


def grade(task_id: int, home: Path, evals: Path, show: Show) -> Graded:
    task = show(task_id)
    source, state = str(task["source"]), task["state"]
    fixture = source.removeprefix(PREFIX)
    if not source.startswith(PREFIX):
        raise CannotGrade(f"task {task_id} is no fixture://")
    if not (evals / "fixtures" / fixture / "expected.json").is_file():
        raise CannotGrade(f"task {task_id}: this checkout has no fixture {fixture}")
    if state not in ("waiting_gate", "failed"):
        raise CannotGrade(f"task {task_id} is {state}, not waiting_gate or failed")
    attempt = task["attempts"][-1] if task["attempts"] else {}
    artifacts = home / "tasks" / str(task_id) / "artifacts"
    if state == "failed":
        details = dict.fromkeys(GRADERS, (False, "the task failed"))
        places = []
    else:
        graders = load_graders(evals / "graders.py")
        results = {n: graders[n](artifacts, {}, evals / "fixtures" / fixture) for n in GRADERS}
        details = {name: (result.passed, result.detail) for name, result in results.items()}
        comments = _json(artifacts / "review.json").get("comments", [])
        places = [f"{c['file']}:{c['line']}" for c in comments if c["severity"] != "nit"]
    setup = (
        str(attempt.get("endpoint") or "none"),
        str(_json(artifacts / "run.json").get("prompt_sha256", "unknown"))[:8],
    )
    duration = attempt.get("duration_ms")
    seconds = None if duration is None else duration / 1000
    model, version = attempt.get("model"), attempt.get("harness_version")
    cost = attempt.get("cost_usd")
    return Graded(task_id, fixture, setup, model, version, details, places, cost, seconds)


def _json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def report(graded: Sequence[Graded]) -> list[str]:
    lines: list[str] = []
    setups = defaultdict(list)
    for one in graded:
        setups[one.setup].append(one)
    for (endpoint, prompt), ones in setups.items():
        models = ", ".join(sorted({one.model for one in ones if one.model})) or "unknown"
        versions = ", ".join(sorted({one.version for one in ones if one.version})) or "unknown"
        costs = [one.cost for one in ones if one.cost is not None]
        seconds = [one.seconds for one in ones if one.seconds is not None]
        lines += [
            f"endpoint {endpoint}, prompt {prompt}, model {models}, Claude Code {versions}",
            f"{len(ones)} reviews, ${sum(costs):.2f}, "
            f"median {statistics.median(seconds) if seconds else 0:.0f} s",
            f"{'fixture':<20} {'bug found':<10} {'trap left alone':<16} comments",
        ]
        for fixture in sorted({one.fixture for one in ones}):
            mine = [one for one in ones if one.fixture == fixture]
            found, left = (
                f"{sum(one.details[name][0] for one in mine)} of {len(mine)}" for name in GRADERS
            )
            comments = sum(len(one.places) for one in mine)
            lines.append(f"{fixture:<20} {found:<10} {left:<16} {comments}")
        for one in ones:
            for name, (passed, detail) in one.details.items():
                word = "pass" if passed else "FAIL"
                lines.append(f"  task {one.task_id} {one.fixture} {name}: {word}, {detail}")
            if not all(passed for passed, _ in one.details.values()) and one.places:
                lines.append(f"    its comments are on {', '.join(one.places)}")
        lines.append("")
    return lines


def main(argv: Sequence[str], show: Show | None = None, evals: Path = EVALS) -> int:
    parser = argparse.ArgumentParser(description="Grade reviews of fixture:// tasks.")
    parser.add_argument("tasks", nargs="+", metavar="<id or first-last>")
    parser.add_argument("--home", default=os.environ.get(HOME_VARIABLE) or DEFAULT_HOME)
    args = parser.parse_args(argv)
    home = Path(args.home).expanduser()
    if show is None:

        def show(task_id: int) -> dict:
            return call("task.show", {"task_id": task_id}, home=home, timeout=30)

    try:
        ids = task_ids(args.tasks)
    except ValueError:
        parser.error("name tasks like 12 or 12-23")
    try:
        graded = [grade(task_id, home, evals, show) for task_id in ids]
    except (CannotGrade, ClientError, EvalwrightError) as error:
        print(f"nothing graded: {error}", file=sys.stderr)
        return 1
    print("\n".join(report(graded)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
