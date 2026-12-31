"""An attempt's folders: nothing a harness plants in the task folder redirects a read or a write."""

import errno
import hashlib
import os
import socket
from pathlib import Path

import pytest

from evalwright.worker.folders import (
    MAX_OUTPUT_BYTES,
    EvidenceEntry,
    StagedEvidence,
    UnsafeOutputError,
    add_runner_file,
    empty_work_folder,
    hash_artifacts,
    list_snapshot,
    prepare_harness_folders,
    read_class_output,
    read_work_file,
    remove_run_files,
    remove_source_folders,
    seal_evidence,
    snapshot_scope,
    stage_evidence,
    write_run_file,
)

RUNNER_FILES = {
    "scores.json": b'{"comments": 4}\n',
    "trajectory.jsonl": b'{"turn": 1}\n{"turn": 2}\n',
    "run.json": b'{"exit_code": 0}\n',
}
CLASS_OUTPUTS = {"review.md": b"# Review\n", "review.json": b'{"comments": []}\x00\xff'}
GRADES = b'[{"grader": "scope", "passed": true}]\n'
OUTSIDE = b"outside the task\n"


@pytest.fixture
def task_dir(short_tmp: Path) -> Path:
    """A task folder as the harness leaves it, with both class outputs."""
    artifacts = short_tmp / "task/artifacts"
    artifacts.mkdir(parents=True)
    for name, data in CLASS_OUTPUTS.items():
        (artifacts / name).write_bytes(data)
    return short_tmp / "task"


@pytest.fixture
def evidence_dir(short_tmp: Path) -> Path:
    """Where the evidence goes. It doesn't exist yet."""
    return short_tmp / "evidence"


@pytest.fixture
def outside(short_tmp: Path) -> Path:
    """A folder outside the task, with files named like the runner's and the class's."""
    folder = short_tmp / "outside"
    folder.mkdir()
    for name in [*RUNNER_FILES, *CLASS_OUTPUTS, "grades.json"]:
        (folder / name).write_bytes(OUTSIDE)
    return folder


def snapshot(folder: Path) -> dict[str, tuple[bytes, int, int]]:
    """Each file's content, inode and modification time."""
    return {
        path.name: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns)
        for path in folder.iterdir()
    }


def contents(folder: Path) -> dict[str, bytes]:
    """Each file's content. Fails on anything but a regular file."""
    paths = list(folder.iterdir())
    assert all(path.is_file(follow_symlinks=False) for path in paths)
    return {path.name: path.read_bytes() for path in paths}


def stage(task_dir: Path, evidence_dir: Path, outputs=tuple(CLASS_OUTPUTS)) -> StagedEvidence:
    return stage_evidence(task_dir, evidence_dir, RUNNER_FILES, outputs)


def test_staging_collects_all_files_and_copies_the_runners_to_artifacts(task_dir, evidence_dir):
    assert stage(task_dir, evidence_dir) == StagedEvidence(unsafe=())
    assert contents(evidence_dir) == RUNNER_FILES | CLASS_OUTPUTS
    assert contents(task_dir / "artifacts") == RUNNER_FILES | CLASS_OUTPUTS


def test_the_evidence_is_private_to_the_owner(task_dir, evidence_dir):
    previous = os.umask(0)
    try:
        stage(task_dir, evidence_dir)
    finally:
        os.umask(previous)
    assert evidence_dir.stat().st_mode & 0o777 == 0o700
    assert {path.stat().st_mode & 0o777 for path in evidence_dir.iterdir()} == {0o600}


def test_a_file_in_artifacts_that_is_no_class_output_is_not_copied(task_dir, evidence_dir):
    (task_dir / "artifacts/extra.txt").write_bytes(b"extra")
    assert stage(task_dir, evidence_dir).unsafe == ()
    assert contents(evidence_dir) == RUNNER_FILES | CLASS_OUTPUTS


def test_an_existing_evidence_folder_is_refused_and_unchanged(task_dir, evidence_dir):
    evidence_dir.mkdir()
    (evidence_dir / "run.json").write_bytes(b"first attempt")
    before = snapshot(evidence_dir)
    with pytest.raises(FileExistsError):
        stage(task_dir, evidence_dir)
    assert snapshot(evidence_dir) == before
    assert contents(task_dir / "artifacts") == CLASS_OUTPUTS


def test_a_linked_artifacts_folder_is_refused(task_dir, evidence_dir, outside):
    (task_dir / "artifacts").rename(task_dir / "moved")
    (task_dir / "artifacts").symlink_to(outside)
    before = snapshot(outside)
    with pytest.raises(OSError):
        stage(task_dir, evidence_dir)
    assert snapshot(outside) == before
    assert contents(evidence_dir) == RUNNER_FILES


def test_a_linked_task_folder_is_refused(task_dir, evidence_dir):
    real = task_dir.rename(task_dir.with_name("moved"))
    task_dir.symlink_to(real)
    before = snapshot(real / "artifacts")
    with pytest.raises(OSError):
        stage(task_dir, evidence_dir)
    assert snapshot(real / "artifacts") == before
    assert contents(evidence_dir) == RUNNER_FILES


@pytest.mark.parametrize("name", ["task", "task/artifacts"])
def test_a_file_in_place_of_a_folder_is_refused(task_dir, evidence_dir, name):
    path = task_dir.parent / name
    path.rename(task_dir.parent / "moved")
    path.write_bytes(b"not a folder")
    with pytest.raises(NotADirectoryError):
        stage(task_dir, evidence_dir)
    assert path.read_bytes() == b"not a folder"
    assert contents(evidence_dir) == RUNNER_FILES


def plant_link(path: Path) -> None:
    path.symlink_to(path.parents[2] / "outside/review.md")


def plant_dangling_link(path: Path) -> None:
    path.symlink_to("nowhere")


def plant_locked_fifo(path: Path) -> None:
    os.mkfifo(path)
    path.chmod(0)


def plant_socket(path: Path) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(path))


@pytest.mark.parametrize(
    "plant",
    [plant_link, plant_dangling_link, os.mkfifo, plant_locked_fifo, os.mkdir, plant_socket],
)
def test_an_unsafe_class_output_is_reported_and_not_copied(
    task_dir, evidence_dir, outside, no_hang, plant
):
    (task_dir / "artifacts/review.md").unlink()
    plant(task_dir / "artifacts/review.md")
    # The unsafe one comes first, so the safe one shows that staging went on.
    assert stage(task_dir, evidence_dir, ["review.md", "review.json"]).unsafe == ("review.md",)
    assert contents(evidence_dir) == RUNNER_FILES | {"review.json": CLASS_OUTPUTS["review.json"]}
    for name, data in RUNNER_FILES.items():
        assert (task_dir / "artifacts" / name).read_bytes() == data


def test_every_unsafe_class_output_is_reported(task_dir, evidence_dir):
    (task_dir / "artifacts/a").mkdir()
    (task_dir / "artifacts/b").symlink_to("review.md")
    assert stage(task_dir, evidence_dir, ["b", "review.md", "a"]).unsafe == ("b", "a")


def test_an_error_that_says_nothing_about_the_files_type_is_raised(task_dir, evidence_dir):
    with pytest.raises(OSError):
        stage(task_dir, evidence_dir, ["x" * 300])  # ENAMETOOLONG


def test_a_missing_class_output_is_left_out(task_dir, evidence_dir):
    (task_dir / "artifacts/review.md").unlink()
    assert stage(task_dir, evidence_dir).unsafe == ()
    assert contents(evidence_dir) == RUNNER_FILES | {"review.json": CLASS_OUTPUTS["review.json"]}


def test_staging_replaces_a_planted_link(task_dir, evidence_dir, outside):
    planted = task_dir / "artifacts/scores.json"
    planted.symlink_to(outside / "scores.json")
    before = snapshot(outside)
    stage(task_dir, evidence_dir)
    assert not planted.is_symlink()
    assert planted.read_bytes() == RUNNER_FILES["scores.json"]
    assert snapshot(outside) == before


def test_staging_replaces_a_hard_link_and_not_the_file_it_shares(task_dir, evidence_dir, outside):
    planted = task_dir / "artifacts/scores.json"
    planted.hardlink_to(outside / "scores.json")
    stage(task_dir, evidence_dir)
    assert planted.read_bytes() == RUNNER_FILES["scores.json"]
    assert (outside / "scores.json").read_bytes() == OUTSIDE


def test_a_folder_with_a_runner_files_name_is_an_error_and_not_deleted(task_dir, evidence_dir):
    planted = task_dir / "artifacts/scores.json"
    planted.mkdir()
    with pytest.raises(OSError):
        stage(task_dir, evidence_dir)
    assert planted.is_dir()
    assert contents(evidence_dir) == RUNNER_FILES | CLASS_OUTPUTS


@pytest.mark.parametrize("name", ["", ".", "..", "../review.md", "sub/review.md", "/review.md"])
def test_a_name_that_is_no_plain_file_name_is_refused(task_dir, evidence_dir, name):
    with pytest.raises(ValueError, match="plain file name"):
        stage_evidence(task_dir, evidence_dir, RUNNER_FILES, [name])
    with pytest.raises(ValueError, match="plain file name"):
        stage_evidence(task_dir, evidence_dir, {name: b""}, [])
    assert not evidence_dir.exists()
    evidence_dir.mkdir()
    with pytest.raises(ValueError, match="plain file name"):
        add_runner_file(task_dir, evidence_dir, name, GRADES)


@pytest.mark.parametrize("outputs", [["scores.json"], ["review.md", "review.md"]])
def test_a_name_used_twice_is_refused(task_dir, evidence_dir, outputs):
    with pytest.raises(ValueError, match="named twice"):
        stage(task_dir, evidence_dir, outputs)
    assert not evidence_dir.exists()


def test_a_later_runner_file_is_in_both_folders_and_sealed(task_dir, evidence_dir):
    stage(task_dir, evidence_dir)
    add_runner_file(task_dir, evidence_dir, "grades.json", GRADES)
    assert (evidence_dir / "grades.json").read_bytes() == GRADES
    assert (task_dir / "artifacts/grades.json").read_bytes() == GRADES
    assert "grades.json" in [entry.path for entry in seal_evidence(evidence_dir)]


def test_a_later_runner_file_replaces_a_planted_link(task_dir, evidence_dir, outside):
    stage(task_dir, evidence_dir)
    planted = task_dir / "artifacts/grades.json"
    planted.symlink_to(outside / "grades.json")
    before = snapshot(outside)
    add_runner_file(task_dir, evidence_dir, "grades.json", GRADES)
    assert not planted.is_symlink()
    assert planted.read_bytes() == GRADES
    assert snapshot(outside) == before


def test_a_later_runner_file_never_overwrites_evidence(task_dir, evidence_dir):
    stage(task_dir, evidence_dir)
    with pytest.raises(FileExistsError):
        add_runner_file(task_dir, evidence_dir, "scores.json", b"changed")
    assert contents(evidence_dir) == RUNNER_FILES | CLASS_OUTPUTS
    assert contents(task_dir / "artifacts") == RUNNER_FILES | CLASS_OUTPUTS


def test_an_artifacts_folder_swapped_after_staging_is_refused(task_dir, evidence_dir, outside):
    stage(task_dir, evidence_dir)
    (task_dir / "artifacts").rename(task_dir / "moved")
    (task_dir / "artifacts").symlink_to(outside)
    before = snapshot(outside)
    with pytest.raises(OSError):
        add_runner_file(task_dir, evidence_dir, "grades.json", GRADES)
    assert snapshot(outside) == before


def test_sealing_lists_every_regular_file_once(task_dir, evidence_dir, outside):
    stage(task_dir, evidence_dir)
    late = {"late.txt": b"written by a grader", "sub/empty": b""}
    (evidence_dir / "sub").mkdir()
    for name, data in late.items():
        (evidence_dir / name).write_bytes(data)
    (evidence_dir / "link").symlink_to(outside / "run.json")
    expected = RUNNER_FILES | CLASS_OUTPUTS | late
    assert seal_evidence(evidence_dir) == [
        EvidenceEntry(path=name, sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
        for name, data in sorted(expected.items())
    ]


def test_sealing_syncs_every_file_and_then_the_folders(task_dir, evidence_dir, monkeypatch):
    stage(task_dir, evidence_dir)
    (evidence_dir / "sub").mkdir()
    (evidence_dir / "sub/late.txt").write_bytes(b"late")
    synced = []
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(os.fstat(fd).st_ino))
    seal_evidence(evidence_dir)
    files = [evidence_dir / name for name in [*RUNNER_FILES, *CLASS_OUTPUTS, "sub/late.txt"]]
    assert sorted(synced[:-2]) == sorted(path.stat().st_ino for path in files)
    assert synced[-2:] == [(evidence_dir / "sub").stat().st_ino, evidence_dir.stat().st_ino]


def test_sealing_a_missing_folder_is_an_error(evidence_dir):
    with pytest.raises(FileNotFoundError):
        seal_evidence(evidence_dir)


def test_without_a_task_folder_the_evidence_is_the_runners_files(evidence_dir):
    staged = stage_evidence(None, evidence_dir, RUNNER_FILES, tuple(CLASS_OUTPUTS))
    assert staged == StagedEvidence(unsafe=())
    add_runner_file(None, evidence_dir, "grades.json", GRADES)
    assert contents(evidence_dir) == RUNNER_FILES | {"grades.json": GRADES}


@pytest.fixture
def used_task(task_dir: Path, outside: Path) -> Path:
    """A task folder after an attempt: files in ``run/`` and ``work/``, more in ``artifacts/``."""
    artifacts = task_dir / "artifacts"
    (artifacts / "drafts/old").mkdir(parents=True)
    (artifacts / "drafts/old/review.md").write_bytes(b"old")
    (artifacts / "drafts/linked.md").symlink_to(outside / "review.md")
    (artifacts / "linked").symlink_to(outside)
    (task_dir / "work/files").mkdir(parents=True)
    (task_dir / "work/files/app.py").write_bytes(b"x = 1\n")
    (task_dir / "work/meta.json").write_bytes(b"[]")
    (task_dir / "run").mkdir()
    for name in ["harness.pgid", "hooks.jsonl", "prompt.md"]:
        (task_dir / "run" / name).write_bytes(b"old")
    return task_dir


def assert_ready(task_dir: Path) -> None:
    """``artifacts/`` is empty and private, and only ``tmp`` was added to ``work/``."""
    artifacts, work = task_dir / "artifacts", task_dir / "work"
    assert artifacts.is_dir(follow_symlinks=False)
    assert artifacts.stat().st_mode & 0o777 == 0o700
    assert list(artifacts.iterdir()) == []
    assert (work / "tmp").is_dir(follow_symlinks=False)
    assert sorted(path.name for path in work.iterdir()) == ["files", "meta.json", "tmp"]
    assert contents(work / "files") == {"app.py": b"x = 1\n"}
    assert (work / "meta.json").read_bytes() == b"[]"


def leave_as_is(artifacts: Path, outside: Path) -> None:
    artifacts.chmod(0o755)


def leave_missing(artifacts: Path, outside: Path) -> None:
    artifacts.rename(outside.with_name("moved"))


def leave_a_link(artifacts: Path, outside: Path) -> None:
    artifacts.rename(outside.with_name("moved"))
    artifacts.symlink_to(outside)


def leave_a_dangling_link(artifacts: Path, outside: Path) -> None:
    artifacts.rename(outside.with_name("moved"))
    artifacts.symlink_to("nowhere")


def leave_a_file(artifacts: Path, outside: Path) -> None:
    artifacts.rename(outside.with_name("moved"))
    artifacts.write_bytes(b"not a folder")


def leave_read_only(artifacts: Path, outside: Path) -> None:
    (artifacts / "drafts/old").chmod(0o500)
    (artifacts / "drafts").chmod(0o500)
    artifacts.chmod(0o500)


def leave_locked(artifacts: Path, outside: Path) -> None:
    (artifacts / "drafts").chmod(0)
    artifacts.chmod(0)


@pytest.mark.parametrize(
    "leave",
    [
        leave_as_is,
        leave_missing,
        leave_a_link,
        leave_a_dangling_link,
        leave_a_file,
        leave_read_only,
        leave_locked,
    ],
)
def test_the_harness_gets_an_empty_artifacts_folder(used_task, outside, leave):
    leave(used_task / "artifacts", outside)
    before, mode = snapshot(outside), outside.stat().st_mode
    prepare_harness_folders(used_task)
    assert_ready(used_task)
    assert snapshot(outside) == before
    assert outside.stat().st_mode == mode


@pytest.mark.parametrize("leave", [leave_as_is, leave_missing, leave_read_only, leave_locked])
def test_the_work_folder_is_emptied_or_made(used_task, outside, leave):
    (used_task / "work").rename(used_task / "old-work")
    (used_task / "artifacts").rename(used_task / "work")  # it has nested folders and symlinks
    leave(used_task / "work", outside)
    before, mode = snapshot(outside), outside.stat().st_mode
    run = snapshot(used_task / "run")
    empty_work_folder(used_task)
    assert (used_task / "work").is_dir(follow_symlinks=False)
    assert (used_task / "work").stat().st_mode & 0o777 == 0o700
    assert list((used_task / "work").iterdir()) == []
    assert snapshot(outside) == before
    assert outside.stat().st_mode == mode
    assert snapshot(used_task / "run") == run


@pytest.mark.parametrize("leave", [leave_a_link, leave_a_dangling_link, leave_a_file])
def test_a_work_that_is_no_real_folder_is_not_emptied(used_task, outside, leave):
    leave(used_task / "work", outside)
    before, mode = snapshot(outside), outside.stat().st_mode
    left = (used_task / "work").lstat()
    with pytest.raises(OSError):
        empty_work_folder(used_task)
    assert os.path.samestat((used_task / "work").lstat(), left)
    assert snapshot(outside) == before
    assert outside.stat().st_mode == mode


def make_source_folder(path: Path) -> None:
    """A repository as git leaves it, with a read-only file, and a read-only folder too."""
    objects = path / "commits/objects/ab"
    objects.mkdir(parents=True)
    (objects / "cd").write_bytes(b"object")
    (objects / "cd").chmod(0o400)
    objects.chmod(0o500)


def test_only_source_folders_are_removed(used_task, outside):
    make_source_folder(used_task / "source.git")
    make_source_folder(used_task / "source-1.git")
    (used_task / "source-link.git").symlink_to(outside)
    (used_task / "source-file.git").write_bytes(b"")
    for name in ["spec.md", "source.txt", "resource.git", "source.git.txt"]:
        (used_task / name).write_bytes(b"kept")
    before, mode = snapshot(outside), outside.stat().st_mode
    remove_source_folders(used_task)
    assert sorted(path.name for path in used_task.iterdir()) == [
        *("artifacts", "resource.git", "run", "source.git.txt", "source.txt", "spec.md", "work")
    ]
    assert (used_task / "work/files/app.py").read_bytes() == b"x = 1\n"
    assert len(contents(used_task / "run")) == 3
    assert snapshot(outside) == before
    assert outside.stat().st_mode == mode
    remove_source_folders(used_task)  # there is nothing left to remove


def test_a_link_called_source_git_is_removed_as_itself(used_task, outside):
    (used_task / "source.git").symlink_to(outside)
    before = snapshot(outside)
    remove_source_folders(used_task)
    assert not (used_task / "source.git").is_symlink()
    assert snapshot(outside) == before


@pytest.fixture
def removals(monkeypatch):
    """Lets the first few removals of a folder fail, and notes the names at each."""

    def fail_first(count: int, task_dir: Path) -> list[list[str]]:
        tries: list[list[str]] = []
        real = os.rmdir

        def rmdir(path, *, dir_fd=None):
            tries.append(sorted(entry.name for entry in task_dir.glob("source*")))
            if len(tries) <= count:
                raise OSError(errno.ENOTEMPTY, "a writer was faster")
            real(path, dir_fd=dir_fd)

        monkeypatch.setattr(os, "rmdir", rmdir)
        return tries

    return fail_first


def test_a_source_folder_gets_the_first_free_name_before_it_is_removed(used_task, removals):
    for name in ["source.git", "source-1.git", "source-3.git"]:
        (used_task / name).mkdir()
    tries = removals(0, used_task)
    remove_source_folders(used_task)
    assert tries[0] == ["source-1.git", "source-2.git", "source-3.git"]
    assert list(used_task.glob("source*")) == []


def test_a_failed_removal_is_tried_once_more(used_task, removals):
    (used_task / "source.git").mkdir()
    tries = removals(1, used_task)
    remove_source_folders(used_task)
    assert tries == [["source-1.git"]] * 2
    assert list(used_task.glob("source*")) == []


def test_a_removal_that_fails_twice_raises(used_task, removals):
    (used_task / "source.git").mkdir()
    tries = removals(2, used_task)
    with pytest.raises(OSError, match="a writer was faster"):
        remove_source_folders(used_task)
    assert len(tries) == 2


def test_source_folders_of_a_linked_task_folder_are_not_removed(used_task):
    real = used_task.rename(used_task.with_name("moved"))
    used_task.symlink_to(real)
    (real / "source.git").mkdir()
    with pytest.raises(OSError):
        remove_source_folders(used_task)
    assert (real / "source.git").is_dir()


def test_a_real_tmp_folder_keeps_what_it_holds(used_task):
    (used_task / "work/tmp").mkdir()
    (used_task / "work/tmp/kept").write_bytes(b"kept")
    prepare_harness_folders(used_task)
    assert (used_task / "work/tmp/kept").read_bytes() == b"kept"


@pytest.mark.parametrize("kind", ["link", "file"])
def test_a_tmp_that_is_no_real_folder_is_replaced(used_task, outside, kind):
    if kind == "link":
        (used_task / "work/tmp").symlink_to(outside)
    else:
        (used_task / "work/tmp").write_bytes(b"not a folder")
    before = snapshot(outside)
    prepare_harness_folders(used_task)
    assert_ready(used_task)
    assert snapshot(outside) == before


def test_a_linked_work_folder_is_refused(used_task, outside):
    (used_task / "work").rename(used_task / "moved")
    (used_task / "work").symlink_to(outside)
    before = snapshot(outside)
    with pytest.raises(OSError):
        prepare_harness_folders(used_task)
    assert snapshot(outside) == before


def test_only_the_named_run_files_are_deleted(used_task):
    remove_run_files(used_task, ["harness.pgid", "harness.jsonl", "hooks.jsonl"])
    assert [path.name for path in (used_task / "run").iterdir()] == ["prompt.md"]


def test_a_run_file_that_cannot_be_deleted_is_an_error(used_task):
    (used_task / "run/harness.jsonl").mkdir()
    with pytest.raises(OSError):
        remove_run_files(used_task, ["harness.jsonl"])


def test_a_run_file_is_private_and_replaces_a_planted_link(used_task, outside):
    path = used_task / "run/mcp.json"
    path.symlink_to(outside / "run.json")
    before = snapshot(outside)
    write_run_file(used_task, "mcp.json", b"new")
    assert not path.is_symlink()
    assert path.read_bytes() == b"new"
    assert path.stat().st_mode & 0o777 == 0o600
    assert snapshot(outside) == before


def test_a_missing_run_folder_is_made(task_dir):
    remove_run_files(task_dir, ["harness.pgid"])
    assert (task_dir / "run").stat().st_mode & 0o777 == 0o700


def test_a_linked_run_folder_is_refused(used_task, outside):
    (used_task / "run").rename(used_task / "moved")
    (used_task / "run").symlink_to(outside)
    before = snapshot(outside)
    with pytest.raises(OSError):
        remove_run_files(used_task, ["run.json"])
    with pytest.raises(OSError):
        write_run_file(used_task, "run.json", b"new")
    assert snapshot(outside) == before


def test_the_snapshot_has_every_ordinary_file_and_follows_no_link(used_task, outside, no_hang):
    files = used_task / "work/files"
    (files / "src/.hidden").mkdir(parents=True)
    for name in ["src/market.py", "src/.hidden/Fox", "src/two\nlines", "src/fähre.py"]:
        (files / name).write_bytes(b"")
    (files / "empty").mkdir()
    os.mkfifo(files / "pipe")
    (files / "linked.md").symlink_to(outside / "review.md")
    (files / "src/linked").symlink_to(outside)
    (files / "src/inside.py").symlink_to(files / "app.py")
    (files / "src/loop").symlink_to(files)
    assert list_snapshot(used_task) == {
        "app.py",
        "src/market.py",
        "src/.hidden/Fox",
        "src/two\nlines",
        "src/fähre.py",
    }


def test_a_snapshot_that_was_replaced_with_a_link_or_is_missing_has_no_files(used_task, outside):
    (used_task / "work/files").rename(outside / "moved")
    assert list_snapshot(used_task) == frozenset()
    (used_task / "work/files").symlink_to(outside / "moved")
    assert list_snapshot(used_task) == frozenset()


def test_a_locked_folder_of_the_snapshot_hides_only_its_own_files(used_task):
    locked = used_task / "work/files/locked"
    locked.mkdir()
    (locked / "fox.py").write_bytes(b"")
    locked.chmod(0)
    try:
        assert list_snapshot(used_task) == {"app.py"}
    finally:
        locked.chmod(0o700)


def file_entry(data: bytes) -> str:
    return f"file:{hashlib.sha256(data).hexdigest()}"


def test_the_scope_has_every_entry_outside_run_and_follows_no_link(used_task, outside, no_hang):
    (used_task / "spec.md").write_bytes(b"# Spec\n")
    (used_task / "work/run").mkdir()
    (used_task / "work/run/log").write_bytes(b"")
    os.mkfifo(used_task / "work/pipe")
    expected = [
        ("artifacts", "dir"),
        ("artifacts/drafts", "dir"),
        ("artifacts/drafts/linked.md", f"symlink:{outside}/review.md"),
        ("artifacts/drafts/old", "dir"),
        ("artifacts/drafts/old/review.md", file_entry(b"old")),
        ("artifacts/linked", f"symlink:{outside}"),
        ("artifacts/review.json", file_entry(CLASS_OUTPUTS["review.json"])),
        ("artifacts/review.md", file_entry(CLASS_OUTPUTS["review.md"])),
        ("spec.md", file_entry(b"# Spec\n")),
        ("work", "dir"),
        ("work/files", "dir"),
        ("work/files/app.py", file_entry(b"x = 1\n")),
        ("work/meta.json", file_entry(b"[]")),
        ("work/pipe", "other"),
        ("work/run", "dir"),
        ("work/run/log", file_entry(b"")),
    ]
    assert list(snapshot_scope(used_task).items()) == expected


def test_the_scope_shows_a_run_folder_that_was_replaced(used_task, outside):
    (used_task / "run").rename(outside / "moved")
    (used_task / "run").symlink_to(outside)
    assert snapshot_scope(used_task)["run"] == f"symlink:{outside}"


def test_the_scope_of_a_locked_file_or_folder_is_no_error(used_task):
    (used_task / "work/meta.json").chmod(0)
    (used_task / "work/files").chmod(0)
    try:
        entries = snapshot_scope(used_task)
    finally:
        (used_task / "work/files").chmod(0o700)
    assert [(path, entry) for path, entry in entries.items() if path.startswith("work")] == [
        ("work", "dir"),
        ("work/files", "dir"),
        ("work/meta.json", "other"),
    ]


def hashes(files: dict[str, bytes]) -> dict[str, str]:
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


def test_only_the_named_artifacts_that_exist_are_hashed(task_dir):
    (task_dir / "artifacts/extra.txt").write_bytes(b"extra")
    (task_dir / "artifacts/linked").symlink_to("review.md")
    names = iter(["review.md", "missing.md", "review.json", "review.md"])
    assert hash_artifacts(task_dir, names) == hashes(CLASS_OUTPUTS)


@pytest.mark.parametrize("name", ["task", "task/artifacts"])
def test_without_the_folder_there_are_no_hashes(task_dir, name):
    (task_dir.parent / name).rename(task_dir.parent / "moved")
    assert hash_artifacts(task_dir, CLASS_OUTPUTS) == {}


def plant_locked_file(path: Path) -> None:
    path.write_bytes(CLASS_OUTPUTS["review.md"])
    path.chmod(0)


@pytest.mark.parametrize(
    "plant",
    [
        plant_link,
        plant_dangling_link,
        os.mkfifo,
        plant_locked_fifo,
        os.mkdir,
        plant_socket,
        plant_locked_file,
    ],
)
def test_hashing_an_unsafe_artifact_is_an_error(task_dir, outside, no_hang, plant):
    (task_dir / "artifacts/review.md").unlink()
    plant(task_dir / "artifacts/review.md")
    with pytest.raises(OSError):
        hash_artifacts(task_dir, CLASS_OUTPUTS)
    # Only a named file has to be safe.
    safe = {"review.json": CLASS_OUTPUTS["review.json"]}
    assert hash_artifacts(task_dir, safe) == hashes(safe)


@pytest.mark.parametrize("kind", ["link", "dangling link", "file"])
@pytest.mark.parametrize("name", ["task", "task/artifacts"])
def test_hashing_in_what_is_no_real_folder_is_an_error(task_dir, name, kind):
    path = task_dir.parent / name
    moved = path.rename(task_dir.parent / "moved")
    if kind == "file":
        path.write_bytes(b"not a folder")
    else:
        path.symlink_to(moved if kind == "link" else "nowhere")
    with pytest.raises(OSError):
        hash_artifacts(task_dir, CLASS_OUTPUTS)


@pytest.mark.parametrize("name", ["", ".", "..", "../run/prompt.md", "/etc/hostname"])
def test_a_name_that_is_no_plain_file_name_is_refused_before_hashing(task_dir, name):
    # Opening this one would be an OSError.
    (task_dir / "artifacts/folder").mkdir()
    with pytest.raises(ValueError, match="plain file name"):
        hash_artifacts(task_dir, ["folder", name])


KIB, MIB, TIB = 1 << 10, 1 << 20, 1 << 40


@pytest.fixture
def reads(monkeypatch) -> list[int]:
    """The number of bytes that each ``os.read`` returned."""
    sizes = []
    read = os.read

    def counted(fd: int, length: int) -> bytes:
        data = read(fd, length)
        sizes.append(len(data))
        return data

    monkeypatch.setattr(os, "read", counted)
    return sizes


def grow_during_read(monkeypatch, path: Path, size: int) -> None:
    """Make the file this long, sparsely, right after the first read from it."""
    read, inode = os.read, path.stat().st_ino

    def growing(fd: int, length: int) -> bytes:
        data = read(fd, length)
        if os.fstat(fd).st_ino == inode:
            os.truncate(path, size)
        return data

    monkeypatch.setattr(os, "read", growing)


def assert_stopped_at_the_limit(reads: list[int]) -> None:
    assert max(reads) < MAX_OUTPUT_BYTES
    assert MAX_OUTPUT_BYTES < sum(reads) <= MAX_OUTPUT_BYTES + max(reads)


@pytest.mark.parametrize(
    ("sizes", "unsafe"),
    [
        ([MIB], []),
        ([MIB + 1], [0]),
        ([MIB] * 4, []),
        ([MIB] * 4 + [1], [4]),
        ([MIB] * 4 + [0], []),
        ([MIB] * 3 + [600 * KIB, 600 * KIB, 100 * KIB], [4]),
        ([MIB + 1] + [MIB] * 4, [0]),
    ],
)
def test_outputs_over_a_size_limit_are_unsafe(task_dir, evidence_dir, sizes, unsafe):
    outputs = {f"{n}.md": bytes([n]) * size for n, size in enumerate(sizes)}
    for name, data in outputs.items():
        (task_dir / "artifacts" / name).write_bytes(data)
    refused = tuple(f"{n}.md" for n in unsafe)
    assert stage(task_dir, evidence_dir, list(outputs)).unsafe == refused
    kept = {name: data for name, data in outputs.items() if name not in refused}
    assert contents(evidence_dir) == RUNNER_FILES | kept


def test_a_huge_sparse_output_is_refused_unread(task_dir, evidence_dir, reads):
    os.truncate(task_dir / "artifacts/review.md", TIB)
    assert stage(task_dir, evidence_dir, ["review.md"]).unsafe == ("review.md",)
    assert contents(evidence_dir) == RUNNER_FILES
    with pytest.raises(UnsafeOutputError):
        read_class_output(task_dir, "review.md")
    assert reads == []


def test_an_output_that_grows_while_it_is_copied_is_cut_off_and_removed(
    task_dir, evidence_dir, reads, monkeypatch
):
    grow_during_read(monkeypatch, task_dir / "artifacts/review.md", TIB)
    assert stage(task_dir, evidence_dir, ["review.md"]).unsafe == ("review.md",)
    assert_stopped_at_the_limit(reads)
    assert contents(evidence_dir) == RUNNER_FILES


def test_an_output_that_grows_over_the_total_is_removed_and_not_counted(
    task_dir, evidence_dir, monkeypatch
):
    sizes = [MIB, MIB, MIB, MIB - 1, 1, 1]  # 1 byte is left for the last two
    outputs = {f"{n}.md": b"x" * size for n, size in enumerate(sizes)}
    for name, data in outputs.items():
        (task_dir / "artifacts" / name).write_bytes(data)
    grow_during_read(monkeypatch, task_dir / "artifacts/4.md", 2)
    assert stage(task_dir, evidence_dir, list(outputs)).unsafe == ("4.md",)
    del outputs["4.md"]
    assert contents(evidence_dir) == RUNNER_FILES | outputs


def test_at_most_eight_outputs_are_staged(task_dir, evidence_dir):
    names = [f"{n}.md" for n in range(9)]
    for folder in [task_dir, None]:
        with pytest.raises(ValueError, match="more than 8"):
            stage(folder, evidence_dir, names)
        assert not evidence_dir.exists()
    assert stage(task_dir, evidence_dir, names[:8]).unsafe == ()


def test_a_runner_file_has_no_size_limit(task_dir, evidence_dir):
    files = {"trajectory.jsonl": b"x" * (5 * MIB)}
    (task_dir / "artifacts/review.md").write_bytes(b"x" * MIB)
    assert stage_evidence(task_dir, evidence_dir, files, ["review.md"]).unsafe == ()
    assert contents(evidence_dir) == files | {"review.md": b"x" * MIB}


@pytest.mark.parametrize("data", [b"", CLASS_OUTPUTS["review.json"], b"x" * MIB])
def test_a_class_output_is_read_whole(task_dir, data):
    (task_dir / "artifacts/review.md").write_bytes(data)
    assert read_class_output(task_dir, "review.md") == data


def test_reading_an_output_that_does_not_exist_gives_none(task_dir):
    assert read_class_output(task_dir, "missing.md") is None
    (task_dir / "artifacts").rename(task_dir / "moved")
    assert read_class_output(task_dir, "review.md") is None


def plant_a_file_over_the_limit(path: Path) -> None:
    path.write_bytes(b"x" * (MIB + 1))


@pytest.mark.parametrize(
    "plant",
    [
        plant_link,
        plant_dangling_link,
        os.mkfifo,
        os.mkdir,
        plant_socket,
        plant_locked_file,
        plant_a_file_over_the_limit,
    ],
)
def test_reading_an_unsafe_output_is_an_error_with_only_its_name(
    task_dir, outside, no_hang, reads, plant
):
    (task_dir / "artifacts/review.md").unlink()
    plant(task_dir / "artifacts/review.md")
    with pytest.raises(UnsafeOutputError) as caught:
        read_class_output(task_dir, "review.md")
    assert str(caught.value) == "review.md"
    assert reads == []


@pytest.mark.parametrize("leave", [leave_a_link, leave_a_dangling_link, leave_a_file])
def test_reading_from_an_artifacts_that_is_no_real_folder_is_an_error(
    task_dir, outside, reads, leave
):
    leave(task_dir / "artifacts", outside)
    with pytest.raises(UnsafeOutputError) as caught:
        read_class_output(task_dir, "review.md")
    assert str(caught.value) == "review.md"
    assert reads == []


def test_reading_an_output_that_grows_stops_at_the_limit(task_dir, reads, monkeypatch):
    grow_during_read(monkeypatch, task_dir / "artifacts/review.md", TIB)
    with pytest.raises(UnsafeOutputError):
        read_class_output(task_dir, "review.md")
    assert_stopped_at_the_limit(reads)


def test_reading_raises_other_errors_and_refuses_a_linked_task_folder(task_dir):
    with pytest.raises(OSError):
        read_class_output(task_dir, "x" * 300)  # ENAMETOOLONG
    real = task_dir.rename(task_dir.with_name("moved"))
    task_dir.symlink_to(real)
    with pytest.raises(OSError):
        read_class_output(task_dir, "review.md")


@pytest.mark.parametrize("name", ["", ".", "..", "../spec.md", "/etc/hostname"])
def test_reading_a_name_that_is_no_plain_file_name_is_refused(task_dir, name):
    with pytest.raises(ValueError, match="plain file name"):
        read_class_output(task_dir, name)
    with pytest.raises(ValueError, match="plain file name"):
        read_work_file(task_dir, name)


@pytest.mark.parametrize("data", [b"", b"[]\x00\xff", b"x" * (5 * MIB)])
def test_a_work_file_is_read_whole_whatever_its_size(used_task, data):
    (used_task / "work/meta.json").write_bytes(data)
    assert read_work_file(used_task, "meta.json") == data


@pytest.mark.parametrize(
    "plant",
    [
        Path.exists,  # nothing is planted, so the file is missing
        plant_link,
        plant_dangling_link,
        os.mkfifo,
        os.mkdir,
        plant_socket,
        plant_locked_file,
    ],
)
def test_reading_a_missing_or_unsafe_work_file_is_an_error(used_task, no_hang, plant):
    (used_task / "work/meta.json").unlink()
    plant(used_task / "work/meta.json")
    with pytest.raises(OSError):
        read_work_file(used_task, "meta.json")


@pytest.mark.parametrize("name", ["task", "task/work"])
def test_reading_a_work_file_through_a_linked_folder_is_an_error(used_task, name):
    path = used_task.parent / name
    path.symlink_to(path.rename(used_task.parent / "moved"))
    assert (used_task / "work/meta.json").read_bytes() == b"[]"
    with pytest.raises(OSError):
        read_work_file(used_task, "meta.json")
