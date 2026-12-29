"""Shared test setup. Every test runs behind the live-call guard (``guard.py``, BT-18)."""

import os
import shutil
import signal
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from guard import no_live_calls

from evalwright.adapters.base import RunSpec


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
