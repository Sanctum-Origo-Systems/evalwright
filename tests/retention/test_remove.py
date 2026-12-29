"""Removing one entry of a folder: all of it goes, and nothing outside it changes."""

import errno
import os
import signal
import socket
import subprocess
import sys
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from evalwright.retention.remove import remove_entry, size_of

NAME = "entry"
DEPTH = 2000
OUTSIDE = b"outside the entry\n"
BAD_NAMES = ["", ".", "..", "a/b", "/", "/etc", "entry/"]

# Every child ends itself if it hangs, so that a test fails and doesn't wait for ever.
CHILD = """
import os, signal, sys
from pathlib import Path
from evalwright.retention.remove import remove_entry, size_of
signal.alarm(60)
parent = Path(sys.argv[1])
"""
FEW_OPEN_FILES = """
import resource
resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
"""


def child(code: str, parent: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", CHILD + code, str(parent)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )


def run_child(code: str, parent: Path) -> str:
    with child(code, parent) as process:
        output, _ = process.communicate()
    assert process.returncode == 0
    return output


def make_tree(folder: Path, width: int, depth: int) -> None:
    """``width`` files, and ``width`` folders that hold the same, ``depth`` levels deep."""
    folder.mkdir()
    for i in range(width):
        (folder / f"file-{i}").write_bytes(b"x")
        if depth > 1:
            make_tree(folder / f"folder-{i}", width, depth - 1)


def on_disk(path: Path) -> int:
    status = path.lstat()
    return max(status.st_size, status.st_blocks * 512)


def write_synced(path: Path, data: bytes) -> None:
    """Write a file whose blocks are all counted by now."""
    with open(path, "wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def open_files() -> int:
    return len(os.listdir("/dev/fd"))


@pytest.fixture
def outside(short_tmp: Path) -> Callable[[], None]:
    """A file and a folder next to the entry. The value checks that they haven't changed."""
    (short_tmp / "folder").mkdir()
    paths = [short_tmp / "file", short_tmp / "folder/file"]
    for path in paths:
        path.write_bytes(OUTSIDE)
        path.chmod(0o640)
    (short_tmp / "folder").chmod(0o750)

    def check() -> None:
        assert [path.read_bytes() for path in paths] == [OUTSIDE] * 2
        assert [path.stat().st_mode & 0o777 for path in paths] == [0o640] * 2
        assert (short_tmp / "folder").stat().st_mode & 0o777 == 0o750
        assert os.listdir(short_tmp / "folder") == ["file"]

    return check


@pytest.fixture
def deep(tmp_path: Path) -> Iterator[int]:
    """An entry of ``DEPTH`` folders inside each other, with a file in each. Gives its bytes."""
    total = 0
    folder = os.open(tmp_path, os.O_RDONLY)
    try:
        for name in [NAME, *["d"] * (DEPTH - 1)]:
            os.mkdir(name, dir_fd=folder)
            inner = os.open(name, os.O_RDONLY, dir_fd=folder)
            os.close(folder)
            folder = inner
            os.close(os.open("file", os.O_WRONLY | os.O_CREAT, dir_fd=folder))
        # Upwards, so that every folder is measured after it got its last entry.
        for _ in range(DEPTH):
            for name in (".", "file"):
                status = os.stat(name, dir_fd=folder)
                total += max(status.st_size, status.st_blocks * 512)
            upper = os.open("..", os.O_RDONLY, dir_fd=folder)
            os.close(folder)
            folder = upper
        yield total
    finally:
        os.close(folder)
        flatten_and_remove(tmp_path)


def flatten_and_remove(parent: Path) -> None:
    """Remove what a test left of the deep entry, without recursion: pytest's own way has some."""
    folders = [parent / NAME] if (parent / NAME).exists() else []
    count = 0
    while folders:
        folder = folders.pop()
        for path in list(folder.iterdir()):
            if path.is_dir(follow_symlinks=False):
                count += 1
                folders.append(path.rename(parent / f"left-{count}"))
            else:
                path.unlink()
        folder.rmdir()


def test_everything_in_a_folder_goes_and_the_targets_of_links_stay(short_tmp, outside, no_hang):
    entry = short_tmp / NAME
    for folder in (entry, entry / "inner", entry / "inner/deeper"):
        folder.mkdir()
        (folder / "file").write_bytes(b"data")
        (folder / "empty").mkdir()
        (folder / "to-file").symlink_to(short_tmp / "file")
        (folder / "to-folder").symlink_to(short_tmp / "folder")
        (folder / "dangling").symlink_to("nowhere")
        os.mkfifo(folder / "fifo")
        with socket.socket(socket.AF_UNIX) as unix:
            unix.bind(str(folder / "socket"))
    remove_entry(short_tmp, NAME)
    assert sorted(os.listdir(short_tmp)) == ["file", "folder"]
    outside()


@pytest.mark.parametrize("target", ["file", "folder", "nowhere"])
def test_an_entry_that_is_a_symlink_is_unlinked_as_itself(short_tmp, outside, target):
    (short_tmp / NAME).symlink_to(target)
    remove_entry(short_tmp, NAME)
    assert sorted(os.listdir(short_tmp)) == ["file", "folder"]
    outside()


def test_an_entry_that_is_a_file_is_removed(tmp_path):
    (tmp_path / NAME).write_bytes(b"data")
    remove_entry(tmp_path, NAME)
    assert os.listdir(tmp_path) == []


def test_a_missing_entry_is_fine(tmp_path):
    remove_entry(tmp_path, NAME)
    assert size_of(tmp_path, NAME) == 0


@pytest.mark.parametrize("function", [remove_entry, size_of])
def test_a_parent_that_is_a_symlink_is_refused(tmp_path, function):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / NAME).write_bytes(b"data")
    (tmp_path / "link").symlink_to("real")
    with pytest.raises(OSError):
        function(tmp_path / "link", NAME)
    assert (tmp_path / "real" / NAME).read_bytes() == b"data"


def test_a_parent_can_be_an_open_folder_whatever_its_path_is_now(tmp_path):
    (tmp_path / "before").mkdir()
    make_tree(tmp_path / "before" / NAME, width=2, depth=3)
    size = size_of(tmp_path / "before", NAME)
    folder = os.open(tmp_path / "before", os.O_RDONLY)
    try:
        (tmp_path / "before").rename(tmp_path / "after")
        before = open_files()
        assert size_of(folder, NAME) == size > 0
        remove_entry(folder, NAME)
        assert os.listdir(folder) == []
        assert open_files() == before
    finally:
        os.close(folder)


@pytest.mark.parametrize("function", [remove_entry, size_of])
@pytest.mark.parametrize("name", BAD_NAMES)
def test_a_name_that_is_not_plain_is_refused_before_anything_is_opened(tmp_path, function, name):
    with pytest.raises(ValueError, match="not a plain file name"):
        function(tmp_path / "missing", name)  # opening it would be another error


def test_a_deep_tree_is_removed_with_few_open_files(tmp_path, deep):
    run_child(FEW_OPEN_FILES + f"remove_entry(parent, {NAME!r})", tmp_path)
    assert os.listdir(tmp_path) == []


def test_a_deep_tree_is_measured_with_few_open_files(tmp_path, deep):
    output = run_child(FEW_OPEN_FILES + f"print(size_of(parent, {NAME!r}))", tmp_path)
    assert int(output) == deep


@pytest.mark.parametrize("mode", [0o500, 0o000])
def test_missing_permissions_stop_nothing(tmp_path, mode):
    entry = tmp_path / NAME
    folders = [entry, entry / "a", entry / "a/b", entry / "a/b/c"]
    for folder in folders:
        folder.mkdir()
        (folder / "file").write_bytes(b"data")
        (folder / "file").chmod(0o400)
    for folder in reversed(folders):
        folder.chmod(mode)
    remove_entry(tmp_path, NAME)
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("path", ["a", "b/c"])
def test_a_folder_that_becomes_a_symlink_before_its_chmod_stops_nothing(
    tmp_path, monkeypatch, path
):
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o750)
    (outside / "file").write_bytes(b"data")
    entry = tmp_path / NAME
    for name in ("a", "b/c", "d/e"):
        (entry / name).mkdir(parents=True)
        (entry / name).parent.joinpath("file").write_bytes(b"data")
    (entry / path).chmod(0o500)
    swapped = (entry / path).stat().st_ino
    real = os.chmod

    def chmod(name, mode, *, dir_fd, follow_symlinks):
        if os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_ino == swapped:
            os.rmdir(name, dir_fd=dir_fd)
            os.symlink(outside, name, dir_fd=dir_fd)
        real(name, mode, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "chmod", chmod)
    remove_entry(tmp_path, NAME)
    assert os.listdir(tmp_path) == ["outside"]
    assert (outside / "file").read_bytes() == b"data"
    assert outside.stat().st_mode & 0o777 == 0o750


@pytest.mark.parametrize("path", ["a", "b/c"])
def test_a_folder_that_becomes_a_hard_link_leaves_the_mode_of_the_file(tmp_path, monkeypatch, path):
    outside = tmp_path / "outside"
    outside.write_bytes(b"data")
    outside.chmod(0o640)
    entry = tmp_path / NAME
    for name in ("a", "b/c"):
        (entry / name).mkdir(parents=True)
    (entry / "file").write_bytes(b"data")
    swapped = (entry / path).stat().st_ino
    real = os.stat

    def stat(name, **options):
        status = real(name, **options)
        if status.st_ino == swapped and "dir_fd" in options:
            os.rmdir(name, dir_fd=options["dir_fd"])
            os.link(outside, name, dst_dir_fd=options["dir_fd"])
        return status

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", stat)
        remove_entry(tmp_path, NAME)
    assert os.listdir(tmp_path) == ["outside"]
    assert outside.stat().st_mode & 0o777 == 0o640


def test_a_folder_whose_owner_has_all_rights_keeps_its_mode(tmp_path, monkeypatch):
    """No chmod by name, so none that could hit what has just taken the folder's place."""
    entry = tmp_path / NAME
    modes = {"all": 0o755, "no-read": 0o300, "no-write": 0o500, "no-search": 0o600}
    for name, mode in modes.items():
        (entry / name).mkdir(parents=True)
        (entry / name).chmod(mode)
    real, changed = os.chmod, []

    def chmod(name, mode, **options):
        changed.append(name)
        real(name, mode, **options)

    monkeypatch.setattr(os, "chmod", chmod)
    remove_entry(tmp_path, NAME)
    assert os.listdir(tmp_path) == []
    assert sorted(changed) == ["no-read", "no-search", "no-write"]


def test_names_like_those_of_moved_folders_may_be_taken(tmp_path):
    entry = tmp_path / NAME
    (entry / ".moved-1/inner/.moved-1").mkdir(parents=True)
    (entry / ".moved-1/file").write_bytes(b"data")
    (entry / ".moved-2").write_bytes(b"data")
    make_tree(entry / "tree", width=2, depth=3)
    remove_entry(tmp_path, NAME)
    assert os.listdir(tmp_path) == []


def test_moved_folders_are_numbered_from_one(tmp_path, monkeypatch):
    (tmp_path / NAME / "a/b/c/d").mkdir(parents=True)
    real, names = os.rename, []

    def rename(source, target, **options):
        names.append(target)
        real(source, target, **options)

    monkeypatch.setattr(os, "rename", rename)
    remove_entry(tmp_path, NAME)
    assert names == [".moved-1", ".moved-2", ".moved-3"]


@pytest.mark.parametrize("function", [remove_entry, size_of])
def test_no_folder_stays_open(tmp_path, function):
    make_tree(tmp_path / NAME, width=2, depth=4)
    before = open_files()
    function(tmp_path, NAME)
    assert open_files() == before


def test_what_cannot_be_removed_stops_nothing_else(tmp_path, monkeypatch, no_hang):
    make_tree(tmp_path / NAME, width=3, depth=3)
    kept = tmp_path / NAME / "folder-1/folder-1"
    (kept / "private-name").write_bytes(b"data")
    real, failed = os.unlink, []

    def unlink(path, **options):
        if path == "private-name":
            failed.append(path)
            raise PermissionError(errno.EACCES, "Permission denied", path, None, "private-name")
        real(path, **options)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", unlink)
        with pytest.raises(PermissionError) as raised:
            remove_entry(tmp_path, NAME)

    assert failed
    assert (raised.value.filename, raised.value.filename2) == (None, None)
    assert str(raised.value) == f"[Errno {errno.EACCES}] Permission denied"
    assert raised.value.__cause__ is raised.value.__context__ is None
    text = "".join(traceback.format_exception(raised.value))
    assert "private-name" not in text and "folder-1" not in text
    left = [path for path in (tmp_path / NAME).rglob("*") if not path.is_dir()]
    assert [path.name for path in left] == ["private-name"]
    # Only the file and the folder that holds it are left.
    assert list((tmp_path / NAME).iterdir()) == [left[0].parent]

    remove_entry(tmp_path, NAME)
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("function", ["unlink", "rmdir"])
def test_an_entry_that_cannot_go_itself_raises(tmp_path, monkeypatch, no_hang, function):
    if function == "unlink":
        (tmp_path / NAME).write_bytes(b"data")
    else:
        (tmp_path / NAME).mkdir()

    def refuse(path, **options):
        raise PermissionError(errno.EACCES, "Permission denied", path)

    with monkeypatch.context() as patch:
        patch.setattr(os, function, refuse)
        with pytest.raises(PermissionError) as raised:
            remove_entry(tmp_path, NAME)
    assert raised.value.filename is None
    assert os.listdir(tmp_path) == [NAME]


def test_the_first_error_is_the_one_raised(tmp_path, monkeypatch):
    (tmp_path / NAME).mkdir()
    for name in ("a", "b"):
        (tmp_path / NAME / name).write_bytes(b"data")
    errors = [errno.EPERM, errno.EIO]
    raised_first = errors[0]

    def unlink(path, **options):
        code = errors.pop(0) if errors else errno.EBUSY
        raise OSError(code, os.strerror(code), path)

    monkeypatch.setattr(os, "unlink", unlink)
    with pytest.raises(OSError) as raised:
        remove_entry(tmp_path, NAME)
    assert raised.value.errno == raised_first


@pytest.mark.parametrize("removed_first", ["file", "folder"])
def test_an_error_that_a_later_pass_gets_past_is_not_raised(tmp_path, monkeypatch, removed_first):
    (tmp_path / NAME / "a/b/c").mkdir(parents=True)
    if removed_first == "file":
        (tmp_path / NAME / "file").write_bytes(b"data")
    else:
        (tmp_path / NAME / "folder").mkdir()
    real, full = os.rename, [True]

    def rename(*args, **options):
        if full:
            full.pop()
            raise OSError(errno.ENOSPC, "No space left on device")  # the first pass makes some
        real(*args, **options)

    monkeypatch.setattr(os, "rename", rename)
    remove_entry(tmp_path, NAME)
    assert os.listdir(tmp_path) == []
    assert not full


@pytest.mark.parametrize("function", ["unlink", "rename"])
def test_an_entry_that_keeps_growing_stays_once_it_gives_up(
    tmp_path, monkeypatch, no_hang, function
):
    """A new file for each that is removed needs a new pass. A new subfolder prolongs this one."""
    (tmp_path / NAME / "a/b").mkdir(parents=True)
    (tmp_path / NAME / "file").write_bytes(b"data")
    real, calls, asked = getattr(os, function), [], []

    def grow(path, *args, **options):
        real(path, *args, **options)
        calls.append(path)
        if function == "unlink":
            (tmp_path / NAME / "file").write_bytes(b"data")
        else:
            (tmp_path / NAME / args[0] / "b").mkdir()

    def give_up():
        asked.append(None)
        return len(calls) >= 10

    monkeypatch.setattr(os, function, grow)
    with pytest.raises(OSError) as raised:
        remove_entry(tmp_path, NAME, give_up=give_up)
    assert raised.value.errno in (errno.ENOTEMPTY, errno.EEXIST)
    assert len(calls) == 10
    assert len(asked) >= 10


@pytest.mark.parametrize("name", [".", "a"])
def test_it_gives_up_in_the_middle_of_a_folder(tmp_path, monkeypatch, name):
    """The time that a folder with many files takes must not depend on their number."""
    folder = tmp_path / NAME / name
    folder.mkdir(parents=True)
    for number in range(100):
        (folder / f"{number}.txt").touch()
    real, calls = os.unlink, []

    def unlink(path, *, dir_fd):
        real(path, dir_fd=dir_fd)
        calls.append(path)

    monkeypatch.setattr(os, "unlink", unlink)
    with pytest.raises(OSError):
        remove_entry(tmp_path, NAME, give_up=lambda: len(calls) >= 10)
    assert len(calls) == 10
    assert len(os.listdir(folder)) == 90


@pytest.mark.parametrize("function", ["chmod", "rename"])
def test_a_folder_of_another_user_goes_if_it_can(tmp_path, monkeypatch, function):
    """Its mode can't be changed, and it can't be moved, but it's empty."""
    (tmp_path / NAME / "a/empty").mkdir(parents=True)
    (tmp_path / NAME / "a/empty").chmod(0o500)  # with all rights, no chmod would be tried
    refused = []

    def refuse(*args, **options):
        refused.append(args[0])
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, function, refuse)
    remove_entry(tmp_path, NAME)
    assert os.listdir(tmp_path) == []
    assert "empty" in refused


@pytest.mark.parametrize("function", ["unlink", "rmdir"])
def test_what_vanishes_in_the_meantime_is_no_error(tmp_path, monkeypatch, function):
    make_tree(tmp_path / NAME, width=2, depth=3)
    real = getattr(os, function)

    def somebody_was_faster(path, **options):
        real(path, **options)
        real(path, **options)

    monkeypatch.setattr(os, function, somebody_was_faster)
    remove_entry(tmp_path, NAME)
    assert os.listdir(tmp_path) == []


def test_a_second_call_finishes_what_a_killed_one_left(tmp_path):
    make_tree(tmp_path / NAME, width=4, depth=4)
    code = f"""
real, calls = os.unlink, 0
def unlink(*args, **options):
    global calls
    calls += 1
    if calls == 100:
        print("halfway", flush=True)
        signal.pause()
    real(*args, **options)
os.unlink = unlink
remove_entry(parent, {NAME!r})
"""
    with child(code, tmp_path) as process:
        assert process.stdout.readline() == "halfway\n"
        process.kill()
    assert process.returncode == -signal.SIGKILL

    assert os.listdir(tmp_path) == [NAME]
    left = [path for path in (tmp_path / NAME).rglob("*") if path.is_file()]
    assert len(left) == 4 + 4**2 + 4**3 + 4**4 - 99
    remove_entry(tmp_path, NAME)
    assert os.listdir(tmp_path) == []


def test_two_processes_can_remove_the_same_entry_at_once(tmp_path):
    code = f"""
for line in sys.stdin:
    try:
        remove_entry(parent, {NAME!r})
    except OSError:
        pass
    print("done", flush=True)
"""
    with child(code, tmp_path) as one, child(code, tmp_path) as other:
        for _ in range(50):
            make_tree(tmp_path / NAME, width=3, depth=3)
            for process in (one, other):
                process.stdin.write("go\n")
                process.stdin.flush()
            # A child that ends with anything but an OSError prints nothing.
            assert [process.stdout.readline() for process in (one, other)] == ["done\n"] * 2
            remove_entry(tmp_path, NAME)
            assert os.listdir(tmp_path) == []


def test_the_size_is_that_of_the_entry_and_everything_in_it(tmp_path):
    entry = tmp_path / NAME
    (entry / "a/b").mkdir(parents=True)
    (entry / "c/d").mkdir(parents=True)
    (entry / "c/e").mkdir()
    write_synced(entry / "one", b"x" * 10_000)
    write_synced(entry / "a/b/two", b"x")
    write_synced(entry / "c/d/three", b"x" * 5_000)
    write_synced(entry / "c/e/four", b"")
    with open(entry / "c/sparse", "wb") as file:
        file.truncate(1 << 20)
    with open(tmp_path / "large", "wb") as file:
        file.truncate(1 << 30)
    (entry / "a/link").symlink_to(tmp_path / "large")
    (entry / "a/up").symlink_to(tmp_path)

    size = size_of(tmp_path, NAME)
    assert size == (
        on_disk(entry)
        + on_disk(entry / "one")
        + on_disk(entry / "a")
        + on_disk(entry / "a/link")
        + on_disk(entry / "a/up")
        + on_disk(entry / "a/b")
        + on_disk(entry / "a/b/two")
        + on_disk(entry / "c")
        + on_disk(entry / "c/sparse")
        + on_disk(entry / "c/d")
        + on_disk(entry / "c/d/three")
        + on_disk(entry / "c/e")
        + on_disk(entry / "c/e/four")
    )
    assert 1 << 20 < size < 1 << 30


def test_the_size_of_a_symlink_is_its_own(tmp_path):
    with open(tmp_path / "large", "wb") as file:
        file.truncate(1 << 30)
    (tmp_path / NAME).symlink_to("large")
    assert size_of(tmp_path, NAME) == on_disk(tmp_path / NAME)


@pytest.mark.parametrize("mode", [0o000, 0o400, 0o300])
def test_what_cannot_be_read_counts_as_nothing(tmp_path, mode):
    entry = tmp_path / NAME
    names = ["a", "b", "c"]
    for name in names:
        (entry / name / "inner").mkdir(parents=True)
        write_synced(entry / name / "inner/file", b"x" * 5_000)
    (entry / "b").chmod(mode)
    try:
        size = size_of(tmp_path, NAME)
    finally:
        (entry / "b").chmod(0o700)
    read = [entry / name for name in names]
    read += [entry / name / inner for name in "ac" for inner in ("inner", "inner/file")]
    assert size == on_disk(entry) + sum(map(on_disk, read))


def test_a_folder_whose_names_cannot_be_read_counts_without_them(tmp_path, monkeypatch):
    entry = tmp_path / NAME
    for name in ("a", "b", "c"):
        (entry / name).mkdir(parents=True)
        write_synced(entry / name / "file", b"x" * 5_000)
    unreadable = (entry / "b").stat().st_ino
    real = os.listdir

    def listdir(folder):
        if os.fstat(folder).st_ino == unreadable:
            raise OSError(errno.EIO, "Input/output error")
        return real(folder)

    with monkeypatch.context() as patch:
        patch.setattr(os, "listdir", listdir)
        size = size_of(tmp_path, NAME)
    counted = ["a", "a/file", "b", "c", "c/file"]
    assert size == on_disk(entry) + sum(on_disk(entry / path) for path in counted)


def test_a_way_back_that_is_closed_ends_the_walk_with_what_it_has(tmp_path, monkeypatch):
    entry = tmp_path / NAME
    (entry / "a/b/c").mkdir(parents=True)
    (entry / "a/x").mkdir()
    write_synced(entry / "a/x/file", b"x" * 5_000)
    real = os.listdir

    def listdir(folder):
        names = real(folder)
        if names == ["c"]:
            (entry / "a").chmod(0o000)
        return sorted(names, reverse=True)  # the walk takes the last one first, so ``b``

    with monkeypatch.context() as patch:
        patch.setattr(os, "listdir", listdir)
        try:
            size = size_of(tmp_path, NAME)
        finally:
            (entry / "a").chmod(0o700)
    counted = ["a", "a/b", "a/b/c", "a/x"]  # not the file in ``x``
    assert size == on_disk(entry) + sum(on_disk(entry / path) for path in counted)


def test_what_vanishes_while_it_is_measured_counts_as_nothing(tmp_path, monkeypatch):
    entry = tmp_path / NAME
    entry.mkdir()
    write_synced(entry / "gone", b"x" * 5_000)
    write_synced(entry / "stays", b"x" * 5_000)
    expected = on_disk(entry) + on_disk(entry / "stays")  # a folder can shrink with its entries
    real = os.listdir

    def listdir(folder):
        names = real(folder)
        (entry / "gone").unlink()
        return names

    with monkeypatch.context() as patch:
        patch.setattr(os, "listdir", listdir)
        size = size_of(tmp_path, NAME)
    assert size == expected


def test_a_folder_that_is_moved_away_does_not_lead_the_walk_outside(tmp_path, monkeypatch):
    entry, elsewhere = tmp_path / NAME, tmp_path / "elsewhere"
    (entry / "a/b/c").mkdir(parents=True)
    # Named like the folder that the walk still has to do where it came from.
    for folder in (entry / "a", elsewhere):
        (folder / "x").mkdir(parents=True)
    write_synced(elsewhere / "x/large", b"x" * 1_000_000)
    real = os.listdir

    def listdir(folder):
        names = real(folder)
        if names == ["c"]:
            (entry / "a/b").rename(elsewhere / "b")
        return sorted(names, reverse=True)  # the walk takes the last one first, so ``b``

    monkeypatch.setattr(os, "listdir", listdir)
    assert 0 < size_of(tmp_path, NAME) < 1_000_000
    assert (elsewhere / "b").exists()


def test_a_name_that_is_not_utf8_works(tmp_path):
    name = os.fsdecode(b"caf\xe9")
    try:
        (tmp_path / name).touch()
        (tmp_path / name).unlink()
    except OSError:  # macOS has only UTF-8 names
        name = "caf\N{LATIN SMALL LETTER E WITH ACUTE}"
    (tmp_path / name / "folder" / name).mkdir(parents=True)
    write_synced(tmp_path / name / name, b"x" * 5_000)
    assert size_of(tmp_path, name) == sum(
        map(on_disk, [tmp_path / name, *(tmp_path / name).rglob("*")])
    )
    remove_entry(tmp_path, name)
    assert os.listdir(tmp_path) == []
