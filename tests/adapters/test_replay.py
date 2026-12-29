"""What ``ReplayHarness`` does beyond the contract every ``Harness`` keeps."""

import json
import os
import socket
import subprocess
from pathlib import Path

import pytest

from evalwright.adapters import claude_code
from evalwright.adapters.base import RunHandle, RunStatus, to_jsonl
from evalwright.adapters.replay import ReplayHarness
from evalwright.core.clock import FakeClock

STREAMS = Path(__file__).resolve().parents[2] / "tests/fixtures/streams"
HOOKS = b'{"tool_use_id":"none"}\n'
ARTIFACTS = {"review.json": b'{"findings":[]}\r\n', "notes/deep/raw.bin": b"\x00\xff"}


@pytest.fixture
def recording(tmp_path: Path) -> Path:
    folder = tmp_path / "recording"
    folder.mkdir()
    stream = (STREAMS / "claude-code-2.1.358-normal.jsonl").read_bytes()
    (folder / "harness.jsonl").write_bytes(stream)
    (folder / "hooks.jsonl").write_bytes(HOOKS)
    for name, data in ARTIFACTS.items():
        path = folder / "artifacts" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return folder


@pytest.fixture
def harness(recording: Path) -> ReplayHarness:
    return ReplayHarness(recording, clock=FakeClock(1000))


def _files(folder: Path) -> dict[str, bytes]:
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }


def _refused(harness, run_spec) -> str:
    """The message of the error that ``start`` raises, once nothing was copied."""
    with pytest.raises(ValueError) as caught:
        harness.start(run_spec)
    assert not run_spec.task_dir.exists()
    return str(caught.value)


def test_start_copies_the_recording_byte_for_byte(harness, recording, run_spec):
    before = _files(recording)
    assert harness.start(run_spec) == RunHandle(run_spec.task_dir, started_at=1000)
    assert _files(run_spec.task_dir / "run") == {
        "harness.jsonl": before["harness.jsonl"],
        "hooks.jsonl": HOOKS,
    }
    assert _files(run_spec.task_dir / "artifacts") == ARTIFACTS
    assert _files(recording) == before


def test_other_files_of_the_recording_are_not_copied(harness, recording, run_spec):
    (recording / "README.md").write_text("About this recording.")
    (recording / "more").mkdir()
    (recording / "more/hooks.jsonl").write_text("{}")
    harness.start(run_spec)
    names = {"run/harness.jsonl", "run/hooks.jsonl", *(f"artifacts/{name}" for name in ARTIFACTS)}
    assert set(_files(run_spec.task_dir)) == names


def test_a_replay_starts_no_process_and_opens_no_socket(harness, run_spec, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a replay started a process or opened a socket")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(socket, "socket", refuse)
    assert harness.version() == "2.1.358"
    handle = harness.start(run_spec)
    assert harness.status(handle) == RunStatus("exited", 0)
    assert harness.collect(handle).usage.num_turns == 5
    assert harness.trajectory(handle).summary["complete"] == 1
    harness.cancel(handle)


def test_two_replays_give_equal_results_and_trajectories(recording, run_spec):
    replays = []
    for now in (1000, 2000):
        harness = ReplayHarness(recording, clock=FakeClock(now))
        handle = harness.start(run_spec)
        replays.append((harness.collect(handle), harness.trajectory(handle)))
    assert replays[0] == replays[1]


@pytest.mark.parametrize("name", ["normal", "multitool", "termination"])
def test_the_trajectory_is_the_golden_one(harness, recording, run_spec, name):
    stream = STREAMS / f"claude-code-2.1.358-{name}.jsonl"
    (recording / "harness.jsonl").write_bytes(stream.read_bytes())
    (recording / "hooks.jsonl").write_bytes(b"")
    trajectory = harness.trajectory(harness.start(run_spec))
    assert to_jsonl(trajectory) == stream.with_suffix(".trajectory.jsonl").read_bytes()


def test_the_recorded_hook_lines_reach_the_trajectory(harness, recording, run_spec):
    call = {"type": "tool_use", "id": "c1", "name": "Read", "input": {}}
    event = {"type": "assistant", "message": {"id": "m1", "content": [call]}}
    (recording / "harness.jsonl").write_text(json.dumps(event) + "\n")
    (recording / "hooks.jsonl").write_text('{"tool_use_id":"c1"}\n')
    trajectory = harness.trajectory(harness.start(run_spec))
    assert trajectory.hooks == {"c1": ({"tool_use_id": "c1"},)}


def test_a_recording_that_was_cut_off_counts_as_killed(harness, recording, run_spec):
    stream = recording / "harness.jsonl"
    stream.write_bytes(b"".join(stream.read_bytes().splitlines(keepends=True)[:-1]))
    handle = harness.start(run_spec)
    assert harness.status(handle) == RunStatus("killed")
    assert harness.collect(handle).exit_code is None
    assert harness.trajectory(handle).summary["complete"] == 0


def test_without_recorded_hooks_an_earlier_attempts_are_removed(harness, recording, run_spec):
    harness.start(run_spec)
    (recording / "hooks.jsonl").unlink()
    harness.start(run_spec)
    assert set(_files(run_spec.task_dir / "run")) == {"harness.jsonl"}


def test_start_replaces_a_link_and_never_writes_through_it(harness, run_spec, tmp_path):
    target = tmp_path / "target"
    target.write_text("untouched")
    (run_spec.task_dir / "run").mkdir(parents=True)
    (run_spec.task_dir / "run/harness.jsonl").symlink_to(target)
    harness.start(run_spec)
    assert target.read_text() == "untouched"
    assert not (run_spec.task_dir / "run/harness.jsonl").is_symlink()


@pytest.mark.parametrize(
    "name", ["harness.jsonl", "hooks.jsonl", "artifacts/notes/link", "artifacts/link", "other"]
)
@pytest.mark.parametrize("target", ["file", "folder", "missing"])
def test_a_recording_with_a_symlink_is_refused(
    harness, recording, run_spec, tmp_path, name, target
):
    (tmp_path / "file").write_text("{}")
    (tmp_path / "folder").mkdir()
    (recording / name).unlink(missing_ok=True)
    (recording / name).symlink_to(tmp_path / target)
    assert f"symlink: {name}" in _refused(harness, run_spec)


def test_a_linked_artifacts_folder_is_refused(harness, recording, run_spec, tmp_path):
    (recording / "artifacts").rename(tmp_path / "elsewhere")
    (recording / "artifacts").symlink_to(tmp_path / "elsewhere")
    assert "symlink: artifacts" in _refused(harness, run_spec)


def test_a_recording_that_is_itself_a_link_is_refused(recording, run_spec, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(recording)
    assert str(link) in _refused(ReplayHarness(link), run_spec)


def test_a_recording_without_a_stream_is_refused(harness, recording, run_spec):
    (recording / "harness.jsonl").unlink()
    assert "no harness.jsonl" in _refused(harness, run_spec)


def test_a_recording_that_does_not_exist_is_refused(run_spec, tmp_path):
    absent = tmp_path / "absent"
    assert str(absent) in _refused(ReplayHarness(absent), run_spec)


@pytest.mark.parametrize("name", ["harness.jsonl", "hooks.jsonl"])
def test_a_folder_in_place_of_a_file_is_refused(harness, recording, run_spec, name):
    (recording / name).unlink()
    (recording / name).mkdir()
    assert f"wrong type: {name}" in _refused(harness, run_spec)


def test_a_file_in_place_of_the_artifacts_folder_is_refused(harness, recording, run_spec, tmp_path):
    (recording / "artifacts").rename(tmp_path / "elsewhere")
    (recording / "artifacts").touch()
    assert "wrong type: artifacts" in _refused(harness, run_spec)


@pytest.mark.usefixtures("no_hang")
def test_a_fifo_is_refused_and_never_waited_for(harness, recording, run_spec):
    os.mkfifo(recording / "artifacts/pipe")
    assert "wrong type: artifacts/pipe" in _refused(harness, run_spec)


def test_a_replay_never_vouches_for_the_policy_of_a_real_harness(harness, tmp_path):
    tools = ("Read", "Write")
    report = harness.self_test(tmp_path, tools, False)
    assert report.passed is False
    assert json.loads(report.report) == {"reason": "REPLAY"}
    policy_hash = harness.policy_hash(tools, False)
    assert policy_hash == harness.policy_hash(tools, False)
    others = [
        harness.policy_hash(("Read",), False),
        harness.policy_hash(tools, True),
        claude_code.policy_hash(tools, False),
    ]
    assert policy_hash not in others
