"""``python -m evalwright.worker``: the process that the daemon starts for one attempt.

It gets the attempt on stdin, cuts its own environment down to the harness's allowlist, and only
then runs the attempt. So whatever a harness starts can inherit nothing else. The runner token
stays in memory: it's never written to a file or put in an environment.
"""

import os
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import NoReturn

from evalwright.adapters.base import Harness
from evalwright.adapters.claude_code import ClaudeCode
from evalwright.cli.client import call
from evalwright.config.load import Config
from evalwright.core.clock import Clock, SystemClock
from evalwright.worker.context import read_context
from evalwright.worker.env import build_env
from evalwright.worker.grading import grading_hook
from evalwright.worker.runner import RpcClient, run_attempt
from evalwright.worker.stopped import Stopped

CALL_SECONDS = 10.0
"""The time limit of one call to the daemon. It's longer than the 5 s that the daemon may wait for
a database lock, and well below the 30 s of the sandbox check, which shares a loop with the calls.
"""


class SocketClient:
    """The ``RpcClient`` that calls the daemon on its socket. It reads no config file."""

    def __init__(self, home: Path, socket_path: Path) -> None:
        self._config = Config(home=home, data={"socket": str(socket_path)})

    def call(self, method: str, params: dict[str, object]) -> dict[str, object]:
        return call(method, params, config=self._config, timeout=CALL_SECONDS)


def main(
    *,
    harness: Harness | None = None,
    client: RpcClient | None = None,
    clock: Clock | None = None,
    wait: Callable[[float], object] = time.sleep,
) -> None:
    """Run the attempt that ``write_context`` put on stdin. The arguments are for tests.

    It replaces ``os.environ`` and the handlers of SIGTERM, SIGINT and SIGHUP, and leaves them so:
    the process has nothing else to do. A SIGHUP that is ignored, as under ``nohup``, stays so.
    Raises what ``read_context``, ``build_env`` and ``run_attempt`` raise.
    """
    ctx, socket_path = read_context(sys.stdin.buffer.read())
    run = ctx.run_spec
    env = build_env(os.environ, run.task_dir / "work", ctx.home / "cache", run.endpoint_env)
    os.environ.clear()
    os.environ.update(env)

    clock = clock or SystemClock()
    harness = harness or ClaudeCode(ctx.home, dict(os.environ), clock)
    client = client or SocketClient(ctx.home, socket_path)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
        signal.signal(signal.SIGHUP, _stop)
    graders = grading_hook(ctx)  # it loads their code, so it comes before the harness starts
    run_attempt(ctx, harness, client, clock, wait, graders=graders)


def _stop(signum: int, frame: FrameType | None) -> NoReturn:
    """End the process by an exception, on which ``run_attempt`` first stops the harness.

    Later signals are ignored, so that they can't interrupt that.
    """
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise Stopped(128 + signum)


if __name__ == "__main__":
    main()
