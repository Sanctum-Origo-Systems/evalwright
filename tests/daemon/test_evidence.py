"""Evidence verification: only an exact list passes, and only the folder itself is read."""

import hashlib
import inspect
import os
import signal
import socket
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from evalwright.daemon.evidence import EvidenceCheck, verify_evidence
from evalwright.worker.folders import EvidenceEntry, seal_evidence

FILES = {
    "review.md": b"# Review\n",
    "run.json": b'{"exit_code": 0}\n',
    "sub/empty": b"",
    "sub/notes.bin": b"\x00\xff notes\n",
}
OUTSIDE = b"outside the folder\n"


def entry(path: str, data: bytes) -> EvidenceEntry:
    return EvidenceEntry(path=path, sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))


def entries(files: dict[str, bytes]) -> tuple[EvidenceEntry, ...]:
    return tuple(entry(path, data) for path, data in sorted(files.items()))


LISTED = entries(FILES)


@pytest.fixture
def folder(short_tmp: Path) -> Path:
    """An evidence folder that holds ``FILES``."""
    root = short_tmp / "evidence"
    (root / "sub").mkdir(parents=True)
    for path, data in FILES.items():
        (root / path).write_bytes(data)
    return root


@pytest.fixture
def outside(short_tmp: Path) -> Path:
    """A folder next to the evidence, with one file in it."""
    root = short_tmp / "outside"
    root.mkdir()
    (root / "secret.txt").write_bytes(OUTSIDE)
    return root


@pytest.fixture(autouse=True)
def _no_hang() -> Iterator[None]:
    """Fail a test that blocks, instead of hanging the whole run."""

    def fail(signum, frame):
        raise AssertionError("the call blocked")

    previous = signal.signal(signal.SIGALRM, fail)
    signal.alarm(20)  # far longer than anything here takes, also on a busy machine
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)


def snapshot(root: Path) -> dict[str, tuple[object, ...]]:
    """Every entry's type, inode, times and content or link target."""
    found = {}
    for path in [root, *root.rglob("*")]:
        info = path.lstat()
        content = None
        if path.is_symlink():
            content = os.readlink(path)
        elif path.is_file():
            content = path.read_bytes()
        found[str(path)] = (info.st_mode, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, content)
    return found


def verify(folder: Path, listed: tuple[EvidenceEntry, ...]) -> EvidenceCheck:
    """Call ``verify_evidence`` and check that it changed nothing in or next to the folder."""
    before = snapshot(folder.parent)
    result = verify_evidence(folder, listed)
    assert snapshot(folder.parent) == before
    return result


def failed(files: dict[str, bytes]) -> EvidenceCheck:
    return EvidenceCheck(passed=False, observed=entries(files))


def test_an_exact_list_passes(folder):
    assert verify(folder, LISTED) == EvidenceCheck(passed=True, observed=LISTED)


def test_the_order_of_the_list_does_not_matter(folder):
    assert verify(folder, LISTED[::-1]) == EvidenceCheck(passed=True, observed=LISTED)


def test_what_the_runner_seals_passes(folder):
    assert verify(folder, tuple(seal_evidence(folder))).passed


def test_an_empty_subfolder_holds_no_file_to_list(folder):
    (folder / "none").mkdir()
    assert verify(folder, LISTED) == EvidenceCheck(passed=True, observed=LISTED)


@pytest.mark.parametrize("path", ["review.md", "sub/notes.bin"])
@pytest.mark.parametrize("change", [lambda data: data + b"more", lambda data: data[::-1]])
def test_a_file_changed_after_it_was_listed_fails(folder, path, change):
    data = change(FILES[path])
    (folder / path).write_bytes(data)
    assert verify(folder, LISTED) == failed(FILES | {path: data})


@pytest.mark.parametrize("change", [{"sha256": "0" * 64}, {"bytes": 10}])
def test_a_wrong_listed_value_fails(folder, change):
    wrong = replace(LISTED[0], **change)
    assert wrong != LISTED[0]
    assert verify(folder, (wrong, *LISTED[1:])) == failed(FILES)


@pytest.mark.parametrize("path", ["review.md", "sub/notes.bin"])
def test_a_missing_file_fails_and_the_others_are_observed(folder, path):
    (folder / path).unlink()
    assert verify(folder, LISTED) == failed({k: v for k, v in FILES.items() if k != path})


@pytest.mark.parametrize("path", ["extra.txt", "sub/extra.txt", ".hidden"])
def test_an_unlisted_file_fails_and_is_observed(folder, path):
    (folder / path).write_bytes(b"extra")
    assert verify(folder, LISTED) == failed(FILES | {path: b"extra"})


def test_a_path_listed_twice_fails(folder):
    assert verify(folder, (*LISTED, LISTED[0])) == failed(FILES)


def test_a_listed_symlink_fails_even_if_its_target_matches(folder, outside):
    (folder / "link").symlink_to(outside / "secret.txt")
    assert verify(folder, (*LISTED, entry("link", OUTSIDE))) == failed(FILES)


def test_a_listed_symlink_to_another_evidence_file_fails(folder):
    (folder / "link").symlink_to("review.md")
    assert verify(folder, (*LISTED, entry("link", FILES["review.md"]))) == failed(FILES)


@pytest.mark.parametrize("name", ["link", "sub/link"])
@pytest.mark.parametrize("target", ["outside/secret.txt", "outside", "nowhere", "evidence/sub"])
def test_an_unlisted_symlink_fails_and_is_not_followed(folder, outside, name, target):
    (folder / name).symlink_to(folder.parent / target)
    assert verify(folder, LISTED) == failed(FILES)


def test_a_listed_path_through_a_symlinked_folder_fails(folder, outside):
    (folder / "link").symlink_to(outside)
    assert verify(folder, (*LISTED, entry("link/secret.txt", OUTSIDE))) == failed(FILES)


def test_a_listed_absolute_path_fails(folder, outside):
    listed = entry(str(outside / "secret.txt"), OUTSIDE)
    assert verify(folder, (*LISTED, listed)) == failed(FILES)


def test_a_listed_path_with_a_parent_component_fails(folder, outside):
    assert verify(folder, (*LISTED, entry("../outside/secret.txt", OUTSIDE))) == failed(FILES)


@pytest.mark.parametrize("prefix", ["/", "sub/../", "../evidence/"])
def test_an_unsafe_path_to_an_evidence_file_fails(folder, prefix):
    path = f"{folder}/review.md" if prefix == "/" else f"{prefix}review.md"
    assert (folder / path).read_bytes() == FILES["review.md"]
    assert verify(folder, (replace(LISTED[0], path=path), *LISTED[1:])) == failed(FILES)


def plant_socket(path: Path) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(path))


@pytest.mark.parametrize("plant", [os.mkdir, os.mkfifo, plant_socket])
def test_a_listed_path_that_is_no_regular_file_fails(folder, plant):
    plant(folder / "odd")
    assert verify(folder, (*LISTED, entry("odd", b""))) == failed(FILES)


@pytest.mark.parametrize("plant", [os.mkfifo, plant_socket])
def test_an_unlisted_special_file_fails(folder, plant):
    plant(folder / "odd")
    assert verify(folder, LISTED) == failed(FILES)


def test_an_empty_list_fails(folder):
    assert verify(folder, ()) == failed(FILES)


def test_an_empty_list_for_an_empty_folder_fails(short_tmp):
    (short_tmp / "evidence").mkdir()
    assert verify(short_tmp / "evidence", ()) == failed({})


@pytest.mark.parametrize("listed", [LISTED, ()])
def test_a_folder_that_does_not_exist_fails(short_tmp, listed):
    assert verify(short_tmp / "evidence", listed) == failed({})


def test_a_file_in_place_of_the_folder_fails(short_tmp):
    (short_tmp / "evidence").write_bytes(b"not a folder")
    assert verify(short_tmp / "evidence", LISTED) == failed({})


def test_a_symlinked_evidence_folder_fails(folder):
    link = folder.with_name("link")
    link.symlink_to(folder)
    assert verify(link, LISTED) == failed({})


@pytest.mark.parametrize(
    ("name", "unread"),
    [(".", set(FILES)), ("sub", {"sub/empty", "sub/notes.bin"}), ("review.md", {"review.md"})],
)
def test_an_entry_without_read_permission_fails(folder, name, unread):
    if os.geteuid() == 0:
        return  # root can read it anyway
    path = folder / name
    readable = {k: v for k, v in FILES.items() if k not in unread}
    mode = path.stat().st_mode
    path.chmod(0)
    try:
        # Whether or not the list has what can't be read.
        results = [verify_evidence(folder, listed) for listed in (LISTED, entries(readable))]
    finally:
        path.chmod(mode)
    assert results == [failed(readable)] * 2


def swap_for_folder(path: Path, outside: Path) -> None:
    path.mkdir()


def swap_for_fifo(path: Path, outside: Path) -> None:
    os.mkfifo(path)


def swap_for_link(path: Path, outside: Path) -> None:
    path.symlink_to(outside if path.name == "sub" else outside / "secret.txt")


@pytest.mark.parametrize(
    ("name", "swap"),
    [
        ("review.md", swap_for_link),
        ("review.md", swap_for_fifo),
        ("review.md", swap_for_folder),
        ("sub", swap_for_link),
        ("sub", swap_for_fifo),
    ],
)
def test_an_entry_swapped_during_the_check_is_not_followed(
    folder, outside, monkeypatch, name: str, swap: Callable[[Path, Path], None]
):
    scandir = os.scandir
    moved = folder.parent / "moved"

    class Swapping:
        """Swaps the entry right after the evidence folder has been listed."""

        def __init__(self, fd: int) -> None:
            self._found = scandir(fd)

        def __enter__(self) -> Iterator[os.DirEntry[str]]:
            with self._found as found:
                listing = list(found)
            if not moved.exists():
                (folder / name).rename(moved)
                swap(folder / name, outside)
            return iter(listing)

        def __exit__(self, *exc: object) -> None:
            pass

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", Swapping)
        result = verify_evidence(folder, LISTED)
    assert moved.exists()
    assert result == failed({k: v for k, v in FILES.items() if not k.startswith(name)})


def test_a_folder_nested_too_deeply_fails_without_raising(folder):
    deepest = folder
    for _ in range(80):
        deepest /= "d"
        deepest.mkdir()
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(len(inspect.stack(0)) + 60)
    try:
        result = verify_evidence(folder, LISTED)
    finally:
        sys.setrecursionlimit(limit)
    assert result == failed(FILES)
