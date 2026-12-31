"""``python -m evalwright.worker``: the process that the daemon starts for one attempt.

It gets the attempt on stdin, cuts its own environment down to the harness's allowlist, and only
then runs the attempt. So whatever a harness starts can inherit nothing else. The runner token
stays in memory: it's never written to a file or put in an environment.

If an error ends it early, it says so in one line on stderr. With the argument ``--debug``, the
stack trace follows.
"""

import os
import signal

if __name__ == "__main__":
    # Before the slow imports: main() sets its own handlers later, and until then Python would
    # answer a Ctrl-C with a stack trace. There is no harness to stop yet.
    for _signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(_signum, lambda signum, frame: os._exit(128 + signum))

import sys
import time
import traceback
from collections.abc import Callable, Sequence
from pathlib import Path
from types import FrameType
from typing import NoReturn

from evalwright.adapters.base import Harness
from evalwright.adapters.claude_code import ClaudeCode
from evalwright.adapters.replay import ReplayHarness
from evalwright.cli.client import call
from evalwright.cli.text import one_line
from evalwright.config.load import Config
from evalwright.core.clock import Clock, SystemClock
from evalwright.daemon.log import log
from evalwright.worker.context import read_context
from evalwright.worker.env import build_env
from evalwright.worker.grading import grading_hook
from evalwright.worker.runner import AttemptContext, RpcClient, run_attempt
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
    on_context: Callable[[AttemptContext], object] = lambda ctx: None,
) -> None:
    """Run the attempt that ``write_context`` put on stdin.

    ``on_context`` gets the context as soon as it's read. The other arguments are for tests.

    It replaces ``os.environ`` and the handlers of SIGTERM, SIGINT and SIGHUP, and leaves them so:
    the process has nothing else to do. A SIGHUP that is ignored, as under ``nohup``, stays so.
    Raises what ``read_context``, ``build_env`` and ``run_attempt`` raise.
    """
    ctx, socket_path = read_context(sys.stdin.buffer.read())
    on_context(ctx)
    run = ctx.run_spec
    env = build_env(os.environ, run.task_dir / "work", ctx.home / "cache", run.endpoint_env)
    os.environ.clear()
    os.environ.update(env)

    clock = clock or SystemClock()
    harness = harness or _harness(ctx, clock)
    client = client or SocketClient(ctx.home, socket_path)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
        signal.signal(signal.SIGHUP, _stop)
    graders = grading_hook(ctx)  # it loads their code, so it comes before the harness starts
    run_attempt(ctx, harness, client, clock, wait, graders=graders)


def _harness(ctx: AttemptContext, clock: Clock) -> Harness:
    """What the attempt runs in: a replay if the daemon named a recording, else Claude Code."""
    if ctx.recording is not None:
        return ReplayHarness(ctx.recording, clock=clock)
    return ClaudeCode(ctx.home, dict(os.environ), clock)


def _stop(signum: int, frame: FrameType | None) -> NoReturn:
    """End the process by an exception, on which ``run_attempt`` first stops the harness.

    Later signals are ignored, so that they can't interrupt that.
    """
    _ignore_signals()
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise Stopped(128 + signum)


def _ignore_signals() -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)


def run(argv: Sequence[str], **parts: object) -> int:
    """Call ``main``, log in one line which error ended it, and return the exit code.

    Nothing is logged about a signal. The line has only the type of the error, because its message
    may hold a path. ``parts`` go to ``main`` and are for tests.
    """
    worker = "worker"

    def on_context(ctx: AttemptContext) -> None:
        nonlocal worker
        worker = f"worker of attempt {ctx.attempt_id}"

    try:
        try:
            main(**parts, on_context=on_context)
        finally:
            _ignore_signals()  # one that interrupts this is still caught below
    except KeyboardInterrupt:
        return 128 + signal.SIGINT
    except Stopped as stopped:
        return stopped.code
    except BaseException as error:  # a SystemExit too, which Python wouldn't report
        log(f"{worker} ended: {type(error).__name__}")
        if "--debug" in argv:
            # Escaped line by line: an error's message may hold any text.
            for line in "".join(traceback.format_exception(error)).removesuffix("\n").split("\n"):
                log(one_line(line))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
