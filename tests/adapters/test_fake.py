"""The fake harness's own behavior, beyond the contract every ``Harness`` keeps."""

import ast
import dataclasses
from pathlib import Path

import pytest

from evalwright.adapters import fake
from evalwright.adapters.base import RunHandle, RunStatus, SelfTestReport, Trajectory, Usage
from evalwright.adapters.fake import FakeHarness, FakeScript
from evalwright.core.clock import FakeClock


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(1000)


@pytest.fixture
def script(clock: FakeClock) -> FakeScript:
    return FakeScript(
        clock=clock,
        duration_s=60,
        exit_code=3,
        lines=('{"type":"result"}',),
        artifacts={"review.md": "Looks fine.\n", "notes/extra.txt": "café"},
        usage=Usage(None, None, None, None, None, None, harness_version="1.2.3"),
        trajectory=Trajectory(({"type": "result"},)),
        self_test=SelfTestReport(passed=False, report='{"reason":"probe"}', cost_usd=0.5),
    )


def test_a_script_is_frozen(script):
    with pytest.raises(dataclasses.FrozenInstanceError):
        script.duration_s = 1


def test_the_handle_has_the_task_folder_and_the_clock_reading_at_start(script, clock, run_spec):
    clock.advance(5)
    handle = FakeHarness(script).start(run_spec)
    clock.advance(5)
    assert handle == RunHandle(task_dir=run_spec.task_dir, started_at=1005)


def test_start_writes_the_artifacts_under_the_evidence_folder(script, run_spec):
    FakeHarness(script).start(run_spec)
    folder = run_spec.evidence_dir
    written = {
        path.relative_to(folder).as_posix(): path.read_text(encoding="utf-8")
        for path in folder.rglob("*")
        if path.is_file()
    }
    assert written == script.artifacts


def test_a_run_exits_with_the_scripted_code_once_its_duration_has_passed(script, clock, run_spec):
    clock.advance(100)
    harness = FakeHarness(script)
    handle = harness.start(run_spec)
    clock.advance(59)
    assert harness.status(handle) == RunStatus("running")
    clock.advance(1)
    assert harness.status(handle) == RunStatus("exited", 3)
    assert harness.collect(handle).exit_code == 3


def test_a_run_with_no_duration_exits_at_once(script, run_spec):
    harness = FakeHarness(dataclasses.replace(script, duration_s=0))
    assert harness.status(harness.start(run_spec)) == RunStatus("exited", 3)


def test_each_cancel_is_recorded_with_its_handle_and_grace(script, clock, run_spec):
    harness = FakeHarness(script)
    first = harness.start(run_spec)
    clock.advance(1)
    second = harness.start(run_spec)
    assert harness.cancels == []
    harness.cancel(second, grace_s=3)
    harness.cancel(first)
    assert harness.cancels == [(second, 3), (first, 10)]


def test_cancelling_one_run_leaves_another_running(script, clock, run_spec):
    harness = FakeHarness(script)
    first = harness.start(run_spec)
    clock.advance(1)
    second = harness.start(run_spec)
    harness.cancel(first)
    assert harness.status(first) == RunStatus("killed")
    assert harness.status(second) == RunStatus("running")


def test_cancelling_an_exited_run_is_recorded_but_changes_nothing(script, clock, run_spec):
    harness = FakeHarness(script)
    handle = harness.start(run_spec)
    clock.advance(60)
    harness.cancel(handle)
    assert harness.cancels == [(handle, 10)]
    assert harness.status(handle) == RunStatus("exited", 3)


def test_a_run_restarted_in_the_same_second_is_not_killed(script, run_spec):
    harness = FakeHarness(script)
    harness.cancel(harness.start(run_spec))
    assert harness.status(harness.start(run_spec)) == RunStatus("running")


def test_each_run_is_recorded_in_order(script, run_spec, tmp_path):
    harness = FakeHarness(script)
    assert harness.runs == []
    other = dataclasses.replace(run_spec, task_dir=tmp_path / "other", turn_cap=1)
    for spec in (run_spec, other, run_spec):
        harness.start(spec)
    assert harness.runs == [run_spec, other, run_spec]


def test_each_run_can_have_a_script_of_its_own(script, clock, run_spec, tmp_path):
    def of_its_own(spec):
        name = spec.task_dir.name
        return dataclasses.replace(
            script,
            duration_s={"a": 10, "b": 20}[name],
            exit_code={"a": 0, "b": 1}[name],
            lines=(name,),
            artifacts={f"{name}.md": name},
            usage=dataclasses.replace(script.usage, model=name),
            trajectory=Trajectory(({"type": "result", "of": name},)),
        )

    specs = {
        name: dataclasses.replace(
            run_spec, task_dir=tmp_path / name, evidence_dir=tmp_path / f"evidence-{name}"
        )
        for name in ("a", "b")
    }
    harness = FakeHarness(script, of_its_own)
    # Both start before either is looked at, so a run can't answer with the latest one's results.
    handles = {name: harness.start(spec) for name, spec in specs.items()}
    clock.advance(10)
    assert harness.status(handles["a"]) == RunStatus("exited", 0)
    assert harness.status(handles["b"]) == RunStatus("running")
    clock.advance(10)
    assert harness.status(handles["b"]) == RunStatus("exited", 1)
    for name, handle in handles.items():
        result = harness.collect(handle)
        assert result.usage.model == name
        assert result.transcript.read_text(encoding="utf-8") == f"{name}\n"
        assert harness.trajectory(handle).events == ({"type": "result", "of": name},)
        [artifact] = specs[name].evidence_dir.iterdir()
        assert (artifact.name, artifact.read_text(encoding="utf-8")) == (f"{name}.md", name)
    # What isn't about one run still comes from the harness's own script.
    assert harness.version() == "1.2.3"


def test_the_version_trajectory_and_self_test_come_from_the_script(script, run_spec, tmp_path):
    harness = FakeHarness(script)
    assert harness.version() == "1.2.3"
    assert harness.trajectory(harness.start(run_spec)) == script.trajectory
    assert harness.self_test(tmp_path, ("Read",), False) == script.self_test


def test_the_name_is_fake(script):
    assert FakeHarness(script).name == "fake"


def test_the_policy_hash_depends_on_the_tools_and_the_sandbox(script):
    harness = FakeHarness(script)
    policy_hash = harness.policy_hash(("Read",), False)
    assert harness.policy_hash(("Read",), False) == policy_hash
    assert harness.policy_hash(("Read", "Write"), False) != policy_hash
    assert harness.policy_hash(("Read",), True) != policy_hash


def test_the_fake_imports_no_process_socket_or_time_module():
    imported = set()
    for node in ast.walk(ast.parse(Path(fake.__file__).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported
    assert imported.isdisjoint({"subprocess", "socket", "time"})
