"""The fake harnesses of the scheduler loop's tests, and the processes that run with them.

``python loop_processes.py worker`` is a worker whose harness writes a review and exits.
``python loop_processes.py comment-worker`` is one whose review has a comment.
``python loop_processes.py finding-worker`` is one whose comment names the planted bug.
``python loop_processes.py daemon <args>`` is ``evalwright <args>`` with that harness, and with a
fixture driver whose ``fetch`` says that it has started and then never returns.

``python loop_processes.py diff-daemon <args>`` is ``evalwright <args>`` with the ``DiffHarness``,
in its workers too, and with its own drivers. It says ``TICKED`` after each tick of its loop, but
not after one that a stop has cut short. Each of its workers says ``WORKED`` when it's done: until
then, its last call may still wait for an answer, and it would try again if the daemon ended.

``python loop_processes.py stuck-daemon <args>`` is ``evalwright <args>`` with a sweep that says
``REMOVING`` at its first path and then never returns.

It is run by path, so it imports nothing else from ``tests``.
"""

import json
import os
import subprocess
import sys
import threading
from functools import partial

from evalwright.adapters.base import SelfTestReport, Trajectory, Usage
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.classes.loader import class_spec
from evalwright.cli import main as cli
from evalwright.core.clock import SystemClock
from evalwright.daemon import selftests
from evalwright.daemon.loop import SchedulerLoop
from evalwright.daemon.spawner import ProcessSpawner
from evalwright.drivers.fixture import FixtureDriver
from evalwright.retention import sweep
from evalwright.store.repo import SqliteStore
from evalwright.worker import __main__ as worker

PASSING = SelfTestReport(True, '{"probes": []}', None)
FETCHING = "fetching"
TICKED = "ticked"
WORKED = "worked"
REMOVING = "removing"
ON_THE_DIFF = "This line is in the diff."
OFF_THE_DIFF = "This line is not in the diff."


class ReviewHarness(FakeHarness):
    """Its run writes ``review.json`` and exits at once. ``calls`` names each method called."""

    def __init__(self) -> None:
        summary = {"schema": 1, "source": "claude_stream", "complete": 1}
        super().__init__(
            FakeScript(
                clock=SystemClock(),
                duration_s=0,
                exit_code=0,
                lines=('{"type":"result"}',),
                artifacts={},
                usage=Usage(None, None, None, None, None, None, harness_version="1.2.3"),
                trajectory=Trajectory((), summary=summary),
                self_test=PASSING,
            )
        )
        self.calls: list[str] = []
        self.installed = "1.2.3"

    def start(self, run):
        review = '{"schema": "review.v1", "source": "fixture://mr-none-check", "comments": []}\n'
        (run.task_dir / "artifacts/review.json").write_text(review)
        return super().start(run)

    def version(self):
        self.calls.append("version")
        return self.installed

    def policy_hash(self, tools, sandbox):
        self.calls.append("policy_hash")
        return super().policy_hash(tools, sandbox)


class CommentHarness(ReviewHarness):
    """Its review has one comment, on an added line of ``fixture://mr-none-check``."""

    comment = ON_THE_DIFF

    def start(self, run):
        handle = super().start(run)
        path = run.task_dir / "artifacts/review.json"
        review = json.loads(path.read_text())
        same = {"file": "src/greet.py", "line": 25, "severity": "major", "evidence": ""}
        path.write_text(json.dumps(review | {"comments": [same | {"comment": self.comment}]}))
        return handle


class FindingHarness(CommentHarness):
    """Its comment is on the same line, and names the bug that is planted there."""

    comment = "The nickname is None for an animal without one."


class DiffHarness(ReviewHarness):
    """Its review has two comments on the first changed file: on line 1, and far below its end.

    It leaves its prompt in ``run/prompt.md``, as the real one does, and its environment in
    ``run/env.json``.
    """

    def start(self, run):
        handle = super().start(run)
        meta = json.loads((run.task_dir / "work/meta.json").read_text(encoding="utf-8"))
        same = {"file": meta["changed"][0], "severity": "major", "evidence": ""}
        comments = [
            same | {"line": 1, "comment": ON_THE_DIFF},
            same | {"line": 1000, "comment": OFF_THE_DIFF},
        ]
        review = {"schema": "review.v1", "source": meta["source"], "comments": comments}
        (run.task_dir / "artifacts/review.json").write_text(json.dumps(review))
        (run.task_dir / "run/prompt.md").write_text(run.prompt)
        (run.task_dir / "run/env.json").write_text(json.dumps(dict(os.environ)))
        return handle


def pass_self_test(
    store: SqliteStore,
    config,
    version: str = "1.2.3",
    *,
    index: int = 0,
    report: SelfTestReport = PASSING,
) -> None:
    """Record a passing self-test of ``ReviewHarness`` for the config's endpoint at ``index``.

    With another ``report``, record that one.
    """
    endpoint = config.data["endpoints"][index]
    policy_hash = ReviewHarness().policy_hash(class_spec("mr_review").allowed_tools, False)
    settings = selftests.endpoint_sha256(endpoint["harness"], endpoint.get("env", {}))
    key = (endpoint["id"], version, policy_hash, endpoint["auth"], settings)
    selftests.record(store, *key, report, None, home=config.home)


def _block(self, url, dest):
    print(FETCHING, flush=True)
    threading.Event().wait()


def _say(line):
    """Not with print(): another thread, or a worker, may be printing a line of its own."""
    os.write(1, f"{line}\n".encode())


def _remove_for_ever(parent, name):
    _say(REMOVING)
    threading.Event().wait()


class _TickingLoop(SchedulerLoop):
    def __init__(self, *args, after_tick, **options):
        def say():
            after_tick()
            if not self._stopped.is_set():
                _say(TICKED)

        super().__init__(*args, after_tick=say, **options)


def _start_diff_worker(argv, **options):
    return subprocess.Popen([argv[0], __file__, "diff-worker"], **options)


if __name__ == "__main__":
    if sys.argv[1] == "worker":
        worker.main(harness=ReviewHarness())
    elif sys.argv[1] == "comment-worker":
        worker.main(harness=CommentHarness())
    elif sys.argv[1] == "finding-worker":
        worker.main(harness=FindingHarness())
    elif sys.argv[1] == "diff-worker":
        worker.main(harness=DiffHarness())
        _say(WORKED)
    elif sys.argv[1] == "diff-daemon":
        cli.SchedulerLoop = _TickingLoop
        cli.ProcessSpawner = partial(ProcessSpawner, popen=_start_diff_worker)
        sys.exit(cli.main(sys.argv[2:], harness=DiffHarness()))
    elif sys.argv[1] == "stuck-daemon":
        sweep.remove_entry = _remove_for_ever
        sys.exit(cli.main(sys.argv[2:], harness=ReviewHarness()))
    else:
        FixtureDriver.fetch = _block
        sys.exit(cli.main(sys.argv[2:], harness=ReviewHarness()))
