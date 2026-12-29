"""The fake harness of the scheduler loop's tests, and the two processes that run with it.

``python loop_processes.py worker`` is a worker whose harness writes a review and exits.
``python loop_processes.py daemon <args>`` is ``evalwright <args>`` with that harness, and with a
fixture driver whose ``fetch`` says that it has started and then never returns.

It is run by path, so it imports nothing else from ``tests``.
"""

import sys
import threading

from evalwright.adapters.base import SelfTestReport, Trajectory, Usage
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.classes.loader import class_spec
from evalwright.cli import main as cli
from evalwright.core.clock import SystemClock
from evalwright.daemon import selftests
from evalwright.drivers.fixture import FixtureDriver
from evalwright.store.repo import SqliteStore
from evalwright.worker import __main__ as worker

PASSING = SelfTestReport(True, '{"probes": []}', None)
FETCHING = "fetching"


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


if __name__ == "__main__":
    if sys.argv[1] == "worker":
        worker.main(harness=ReviewHarness())
    else:
        FixtureDriver.fetch = _block
        sys.exit(cli.main(sys.argv[2:], harness=ReviewHarness()))
