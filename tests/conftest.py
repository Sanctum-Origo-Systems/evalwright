"""Shared test setup. Every test runs behind the live-call guard (``guard.py``, BT-18)."""

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from guard import no_live_calls

from evalwright.adapters.base import RunSpec
from evalwright.daemon import log as log_module


@pytest.fixture(autouse=True)
def _no_live_calls(request: pytest.FixtureRequest) -> Iterator[None]:
    yield from no_live_calls(request)


@pytest.fixture(autouse=True)
def _own_command_on_path() -> Iterator[None]:
    """``evalwright`` on PATH is the one under test, even if its environment isn't activated."""
    folder = os.path.dirname(sys.executable)
    # Not the ``monkeypatch`` fixture: asked for here, it would be undone after ``tmp_path`` is
    # removed, and what a test has patched in ``os`` would break that.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", f"{folder}{os.pathsep}{os.environ.get('PATH', os.defpath)}")
        yield


@pytest.fixture(autouse=True)
def _no_home_from_the_shell() -> Iterator[None]:
    """The home of whoever runs the tests is never that of a test."""
    # Not the ``monkeypatch`` fixture, as above.
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("EVALWRIGHT_HOME", raising=False)
        yield


@pytest.fixture(autouse=True)
def _own_log_writer() -> Iterator[None]:
    """A daemon that ran in this process leaves the log writing directly in the next test."""
    # Not the ``monkeypatch`` fixture, as above.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(log_module, "_writer", None)
        yield


@pytest.fixture
def short_tmp() -> Iterator[Path]:
    """A fresh folder with a short path, for Unix sockets.

    macOS caps a socket path at 104 bytes and Linux at 108, and pytest's ``tmp_path`` on a
    macOS runner (under ``/private/var/folders/...``) is already longer than that. So every
    test that binds a socket uses this folder, never ``tmp_path``.
    """
    folder = Path(tempfile.mkdtemp(prefix="ew", dir="/tmp"))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def no_hang() -> Iterator[None]:
    """Fail a test that blocks, instead of hanging the whole run."""

    def fail(signum, frame):
        raise AssertionError("the call blocked")

    previous = signal.signal(signal.SIGALRM, fail)
    signal.alarm(20)  # far longer than anything here takes, also on a busy machine
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)


@pytest.fixture
def leaderless_group() -> Iterator[Callable[..., int]]:
    """Run a command as the leader of a new group, and return the group's ID once it has ended.

    The command leaves a process behind, and a line is printed when that one runs. What is left of
    the group is killed at the end of the test.
    """
    pgids = []

    def start(argv: list[str], **env: str) -> int:
        with subprocess.Popen(
            argv, env={**os.environ, **env}, stdout=subprocess.PIPE, start_new_session=True
        ) as leader:
            pgids.append(leader.pid)
            assert leader.stdout.readline()
        assert leader.returncode == 0
        return leader.pid

    yield start
    for pgid in pgids:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pgid, signal.SIGKILL)


@pytest.fixture
def run_spec(tmp_path: Path) -> RunSpec:
    """A run for a harness adapter. None of its folders exist yet."""
    task_dir = tmp_path / "task"
    return RunSpec(
        task_dir=task_dir,
        prompt="Summarize notes.txt.",
        turn_cap=5,
        allowed_tools=("Read", "Write"),
        endpoint_env={},
        mcp_config=task_dir / "run/mcp.json",
        sandbox=False,
        evidence_dir=tmp_path / "evidence",
    )
