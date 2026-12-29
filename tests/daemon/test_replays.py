"""Which tasks replay, and what is read of their recordings. ``test_loop.py`` has the dispatch."""

import json
import shutil
from contextlib import closing

import pytest

from evalwright.adapters.replay import ReplayHarness
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel
from evalwright.daemon.replays import (
    REPLAY_DIR,
    fixture_name,
    recorded_version,
    recording_of,
    replayed_version,
)
from evalwright.store import db
from evalwright.store.repo import SqliteStore, transaction

SOURCE = "fixture://mr-none-check"
VERSION = "2.1.358"


def _refused(source, replay_dir):
    """The hint of the error, which must name the check and no path."""
    with pytest.raises(EvalwrightError) as caught:
        recorded_version(source, replay_dir)
    error = caught.value
    assert error.code is ErrorCode.PREFLIGHT_FAILED
    assert error.data.keys() == {"check", "hint"}
    assert error.data["check"] == "recording"
    assert str(replay_dir) not in f"{error.message} {error.data['hint']}"
    return error.data["hint"]


def test_the_recording_is_the_pass_folder_of_the_fixture(tmp_path):
    assert fixture_name(SOURCE) == "mr-none-check"
    assert recording_of(SOURCE, tmp_path) == tmp_path / "mr-none-check/pass"


@pytest.mark.parametrize("source", ["https://example.com/pull/1", "fixture://../x", "", None])
def test_a_source_that_is_no_fixture_has_no_recording(tmp_path, source):
    for read in (recording_of, recorded_version):
        with pytest.raises(ValueError, match="fixture://<name>"):
            read(source, tmp_path)


def test_the_version_is_the_one_that_the_replay_has():
    assert recorded_version(SOURCE, REPLAY_DIR) == VERSION
    assert ReplayHarness(recording_of(SOURCE, REPLAY_DIR)).version() == VERSION


@pytest.mark.parametrize("case", ["nothing", "no-stream", "folder", "symlink", "no-version"])
def test_without_a_usable_recording_the_error_says_what_to_do(tmp_path, case):
    recording = tmp_path / "mr-none-check/pass"
    stream = recording / "harness.jsonl"
    if case != "nothing":
        recording.mkdir(parents=True)
    if case == "folder":
        stream.mkdir()
    elif case == "symlink":
        stream.symlink_to(recording_of(SOURCE, REPLAY_DIR) / "harness.jsonl")
    elif case == "no-version":
        stream.write_text(json.dumps({"type": "result"}) + "\n")
    hint = "there is no usable recording of mr-none-check: "
    assert (
        _refused(SOURCE, tmp_path) == f"{hint}run the daemon from a source checkout of evalwright"
    )


@pytest.fixture
def store(tmp_path):
    with closing(db.connect(tmp_path / "example.db")) as conn:
        db.migrate(conn)
        yield SqliteStore(conn, FakeClock(0))


def _add_task(store, eval_run_id):
    task_id = store.insert_task(
        owner="user",
        class_="mr_review",
        template="mr",
        spec_path="spec.md",
        spec_sha256="a" * 64,
        label=TaskLabel.PUBLIC,
        source=SOURCE,
        eval_run_id=eval_run_id,
    )
    return store.get_task(task_id)


def test_only_a_task_of_an_eval_run_with_the_mode_replay_replays(store, tmp_path):
    with transaction(store.conn):
        for id_, mode in ((3, "replay"), (4, "live")):
            store.conn.execute(
                "INSERT INTO eval_runs (id, mode, suite, k, endpoint, harness_version, started_at) "
                "VALUES (?, ?, 'mvp-v1', 3, 'replay', '1', 0)",
                (id_, mode),
            )
    replayed, live, added = (_add_task(store, run) for run in (3, 4, None))
    assert replayed_version(store, replayed, REPLAY_DIR) == VERSION
    assert replayed_version(store, live, REPLAY_DIR) is None
    assert replayed_version(store, added, REPLAY_DIR) is None

    # The recordings are those of the folder it is given.
    folder = tmp_path / "replay"
    assert replayed_version(store, live, folder) is None
    with pytest.raises(EvalwrightError):
        replayed_version(store, replayed, folder)
    shutil.copytree(REPLAY_DIR, folder)
    assert replayed_version(store, replayed, folder) == VERSION
