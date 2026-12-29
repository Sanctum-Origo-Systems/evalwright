"""``evalwright doctor`` without ``--live``: run the checks of ``doctor/checks.py`` and print them.

``main`` has checked the arguments, and handles ``--live`` itself.
"""

import argparse
import os
import select
import selectors
import signal
import subprocess
import time
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import asdict, replace
from functools import partial

from evalwright.adapters.claude_code import env_outside_a_run
from evalwright.adapters.redact import redact
from evalwright.cli import tasks
from evalwright.cli.text import MAX_COLUMNS, columns, fitting, one_line
from evalwright.config.load import Config, load
from evalwright.doctor.checks import CHECKS, CheckResult, DoctorContext, Status
from evalwright.security.keystore import KeyStore
from evalwright.security.keystore_linux import LinuxFileKeyStore
from evalwright.security.keystore_macos import MacKeychainKeyStore, Runner

PROGRAM_SECONDS = 10.0
"""How long a program that a check runs may take."""

MAX_OUTPUT = 1024 * 1024
"""How many bytes a program that a check runs may print, on stdout and stderr together."""

_CUT = "..."
_SHORTEST_PATH = 12  # columns. With them, a line still has room for what is wrong with the path.


def run_checks(args: argparse.Namespace) -> int:
    """Run every check, or just ``args.only``, and print the results. Returns the exit code."""
    ctx = _context(args)
    checks = CHECKS.values() if args.only is None else [CHECKS[args.only]]
    results = [_without_secrets(check(ctx)) for check in checks]
    paths = _shown_paths(ctx)
    tasks.report(
        args,
        {"results": [asdict(result) for result in results]},
        lambda: [_line(result, paths) for result in results],
    )
    return 1 if any(result.status == Status.FAIL for result in results) else 0


def _context(args: argparse.Namespace) -> DoctorContext:
    try:
        config = load(args.home)
    except Exception:  # not only ConfigError: deep nesting is a RecursionError
        config = None  # the ``config`` check says why
    run = args.run
    if run is None:
        # For every program, as ``ClaudeCode.version`` has it for ``claude``.
        env = env_outside_a_run(args.home, os.environ, {})
        run = partial(run_program, env=env, seconds=PROGRAM_SECONDS)
    return DoctorContext(
        config=config,
        home=args.home,
        platform=args.platform,
        clock=args.clock,
        which=args.which,
        run=run,
        key_store=_key_store(args, config, run),
    )


def _key_store(args: argparse.Namespace, config: Config | None, run: Runner) -> KeyStore | None:
    if args.platform != "darwin":
        return LinuxFileKeyStore(args.home, args.tty)
    if config is None:
        return None
    return MacKeychainKeyStore(config.data["signing"]["key_id"], args.tty, run=run)


def run_program(
    argv: list[str], stdin: bytes, *, env: Mapping[str, str], seconds: float
) -> subprocess.CompletedProcess[bytes]:
    """Run a program with ``env`` as its whole environment. Nothing it started outlives the call.

    Raises ``subprocess.TimeoutExpired`` if it, or a child that has its output, takes longer than
    ``seconds``, and another ``subprocess.SubprocessError`` if they print more than ``MAX_OUTPUT``.
    A process that leaves the program's process group isn't followed.
    """
    process = subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        # A new process group, to end it as a whole. In a new session it can't open the terminal.
        start_new_session=True,
    )
    with process:  # closes the pipes and waits for the program
        try:
            stdout, stderr = _communicate(process, stdin, seconds)
        finally:  # after a Ctrl-C too, which doesn't reach another session
            # macOS refuses to signal a group whose processes have all ended but aren't reaped.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def _communicate(
    process: subprocess.Popen[bytes], stdin: bytes, seconds: float
) -> tuple[bytes, bytes]:
    """As ``process.communicate``, which has no limit on what it keeps in memory."""
    deadline = time.monotonic() + seconds
    output = {process.stdout: bytearray(), process.stderr: bytearray()}
    unsent = memoryview(stdin)
    with selectors.DefaultSelector() as selector:
        for pipe in output:
            selector.register(pipe, selectors.EVENT_READ)
        if stdin:
            selector.register(process.stdin, selectors.EVENT_WRITE)
        else:
            process.stdin.close()
        while selector.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(process.args, seconds)
            for key, _ in selector.select(left):
                pipe = key.fileobj
                if pipe is process.stdin:
                    try:
                        # A pipe that is ready takes this much without blocking.
                        unsent = unsent[os.write(key.fd, unsent[: select.PIPE_BUF]) :]
                    except BrokenPipeError:  # the program doesn't read the rest
                        unsent = unsent[:0]
                    ended = not unsent
                else:
                    piece = os.read(key.fd, 65536)
                    if sum(map(len, output.values())) + len(piece) > MAX_OUTPUT:
                        raise subprocess.SubprocessError(f"it printed more than {MAX_OUTPUT} bytes")
                    output[pipe] += piece
                    ended = not piece
                if ended:
                    selector.unregister(pipe)
                    pipe.close()
    process.wait(max(deadline - time.monotonic(), 0))  # it may have closed its output and go on
    return bytes(output[process.stdout]), bytes(output[process.stderr])


def _without_secrets(result: CheckResult) -> CheckResult:
    """A hint may quote the config, a path, a program or the daemon, and each may hold a token."""
    return replace(result, hint=redact(result.hint))


def _shown_paths(ctx: DoctorContext) -> list[str]:
    """The paths that hints name, as they are in there. The longest is first: it may hold others."""
    config = ctx.config or Config(home=ctx.home, data={})
    paths = {redact(one_line(str(path))) for path in (ctx.home, config.socket_path())}
    return sorted(paths, key=len, reverse=True)


def _line(result: CheckResult, paths: Iterable[str]) -> str:
    """The line for one check, cut to ``MAX_COLUMNS``. ``--json`` has the whole hint.

    The paths are shortened first, each in its middle and only as far as needed, so that what
    follows a path is still there. Then the end is cut off.
    """
    line = f"{result.status.upper()} {result.name}"
    if result.hint:
        line += f": {result.hint}"
    for path in paths:
        end = 0
        while columns(path) > _SHORTEST_PATH and (start := line.find(path, end)) != -1:
            excess = columns(line) - MAX_COLUMNS
            if excess <= 0:
                return line
            shown = _shorten(path, max(columns(path) - excess, _SHORTEST_PATH))
            line = line[:start] + shown + line[start + len(path) :]
            end = start + len(shown)
    if columns(line) > MAX_COLUMNS:
        line = line[: fitting(line, MAX_COLUMNS - len(_CUT))] + _CUT
    return line


def _shorten(path: str, limit: int) -> str:
    """``path`` in ``limit`` columns, without its middle. More is left of its end: the name."""
    room = limit - len(_CUT)
    head = room // 3
    tail = fitting(path[::-1], room - head)
    return path[: fitting(path, head)] + _CUT + path[len(path) - tail :]
