"""Which tasks replay a recorded run, and which recording (SPEC.md#replayed-eval-runs).

Only the database decides that a task replays: no param, no text and no file of the task can.

This doesn't import ``adapters/replay.py``: the server uses this module, and would import itself.
"""

from pathlib import Path

from evalwright.adapters.claude_stream import read_version
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Task
from evalwright.drivers.fixture import _URL as _FIXTURE_URL
from evalwright.drivers.registry import EVALS_DIR
from evalwright.store.repo import SqliteStore

REPLAY = "replay"
"""The mode of an eval run that replays, and the ``endpoint`` and ``harness`` of its attempts."""

REPLAY_DIR = EVALS_DIR.parent / "tests/fixtures/replay"
"""The recordings of the source checkout. An installed package has none."""

_RECORDING = "recording"  # data.check if there is no recording to replay


def fixture_name(source: str | None) -> str:
    """The fixture that the source of an eval run's task names. Raises ``ValueError`` if none.

    Give it the source in the task's row, never the one in ``work/meta.json``, which the harness
    can write.
    """
    match = _FIXTURE_URL.fullmatch(source or "")
    if match is None:
        raise ValueError("the source of an eval run's task isn't of the form fixture://<name>")
    return match[1]


def recording_of(source: str | None, replay_dir: Path) -> Path:
    """The folder of the recording that a task with this source replays. It may not exist."""
    return replay_dir / fixture_name(source) / "pass"


def recorded_version(source: str | None, replay_dir: Path) -> str:
    """The version of the harness that was recorded.

    Raises ``PREFLIGHT_FAILED`` if there is no recording, or none that has a version.
    """
    try:
        version = read_version(recording_of(source, replay_dir) / "harness.jsonl")
    except OSError:  # its text is dropped, as it holds a path
        version = None
    if version is None:
        hint = (
            f"there is no usable recording of {fixture_name(source)}: "
            "run the daemon from a source checkout of evalwright"
        )
        raise EvalwrightError(
            ErrorCode.PREFLIGHT_FAILED,
            "the run can't be replayed",
            {"check": _RECORDING, "hint": hint},
        )
    return version


def replayed_version(store: SqliteStore, task: Task, replay_dir: Path) -> str | None:
    """The ``recorded_version`` for a task of an eval run with the mode ``replay``, else None."""
    row = store.conn.execute(
        "SELECT mode FROM eval_runs WHERE id = ?", (task.eval_run_id,)
    ).fetchone()
    return recorded_version(task.source, replay_dir) if row == (REPLAY,) else None
