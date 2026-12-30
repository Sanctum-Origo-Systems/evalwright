"""``read_diff`` with real git and bare repositories that have no branch, as in a fetch."""

import os
import subprocess
import traceback
from pathlib import Path

import pytest

from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.patch import parse_patch
from evalwright.drivers import gitlab_diff
from evalwright.drivers.commands import Budget, CommandError, Commands
from evalwright.drivers.gitlab_diff import Diff, read_diff

MARKER = "the-lazy-dog-said-this"
SECONDS = 30
MAX_PATCH = 5 * 1024 * 1024
FILE, EXECUTABLE, LINK, SUBMODULE = "100644", "100755", "120000", "160000"
BIG_FILE = ["-c", "core.bigFileThreshold=1024g"]
OPTIONS = ["--no-ext-diff", "--no-textconv", "--no-color", "--find-renames"]
EMPTY = (
    "diff_empty",
    "nothing changes against the target branch: name another one with ?target=<branch> in the URL",
)
TOO_MANY_FILES = ("diff_too_large", "over 1,000 changed files: is the target branch right?")
TOO_MANY_BYTES = ("diff_too_large", "over 5 MiB of changes: is the target branch right?")
UNSAFE = ("snapshot_unsafe", "a file name can't be used here")

type Files = dict[str | bytes, bytes | tuple[str, bytes]]  # content, or mode and content


class Repository:
    """A bare repository without a ref. Nothing checks the names and the order of its files."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self._git("init", "--quiet", "--bare", "--template=")

    def commit(self, files: Files, *, message: str = "Change files") -> str:
        """A commit of exactly ``files``, all in the top folder. A submodule's content is its ID."""
        blobs: dict[bytes, str] = {}
        entries = []
        for name, file in files.items():
            mode, content = file if isinstance(file, tuple) else (FILE, file)
            if mode == SUBMODULE:
                sha = content.decode()
            else:
                sha = blobs.get(content) or self._write("blob", content)
                blobs[content] = sha
            entries.append(b"%s %s\0%s" % (mode.encode(), os.fsencode(name), bytes.fromhex(sha)))
        person = "Quick Fox <fox@example.test> 1700000000 +0000"
        tree = self._write("tree", b"".join(entries))
        text = f"tree {tree}\nauthor {person}\ncommitter {person}\n\n{message}\n"
        return self._write("commit", text.encode())

    def _write(self, kind: str, content: bytes) -> str:
        args = ("hash-object", "-t", kind, "-w", "--literally", "--stdin")
        return self._git(*args, stdin=content)

    def _git(self, *args: str, stdin: bytes = b"") -> str:
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        done = subprocess.run(
            ["git", f"--git-dir={self.path}", *args], env=env, input=stdin, capture_output=True
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.decode().strip()


class WatchedCommands(Commands):
    """Notes what git is asked."""

    def __init__(self) -> None:
        super().__init__({"PATH": os.environ.get("PATH", os.defpath)}, poll_s=0.01)
        self.started: list[list[str]] = []

    def git(self, args, budget, **options):
        self.started.append(list(args))
        return super().git(args, budget, **options)


@pytest.fixture
def repo(tmp_path) -> Repository:
    return Repository(tmp_path / "source.git")


@pytest.fixture
def commands() -> WatchedCommands:
    return WatchedCommands()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(1000)


@pytest.fixture
def read(repo, commands, clock):
    def read(old: Files, new: Files) -> Diff:
        base, head = repo.commit(old), repo.commit(new)
        return read_diff(commands, repo.path, base, head, Budget(clock, SECONDS))

    return read


def _refuses(refusal: tuple[str, str]):
    check, hint = refusal

    def matches(error: EvalwrightError) -> bool:
        return error.code == ErrorCode.PREFLIGHT_FAILED and error.data == {
            "check": check,
            "hint": hint,
        }

    return pytest.raises(EvalwrightError, check=matches)


def _assert_no_marker(error: BaseException) -> None:
    for text in (str(error), repr(error), *traceback.format_exception(error)):
        assert MARKER not in text
    if isinstance(error, EvalwrightError):
        assert MARKER not in str(error.data)


# What is read


def test_every_kind_of_change(read):
    lines = b"".join(b"line %d\n" % n for n in range(20))
    diff = read(
        {
            "altered.txt": b"one\n",
            "binary.bin": b"\0one",
            "gone.txt": b"no longer\n",
            "library": (SUBMODULE, b"ab" * 20),
            "link": (LINK, b"altered.txt"),
            "old-name.txt": lines,
            "run.sh": b"#!/bin/sh\n",
            "same.txt": b"same\n",
            "turned": b"a file\n",
        },
        {
            "added.txt": b"new\n",
            "altered.txt": b"two\n",
            "binary.bin": b"\0two",
            "library": (SUBMODULE, b"cd" * 20),
            "link": (LINK, b"run.sh"),
            "new-name.txt": lines + b"one more\n",
            "new-submodule": (SUBMODULE, b"ab" * 20),
            "run.sh": (EXECUTABLE, b"#!/bin/sh\n"),
            "same.txt": b"same\n",
            "turned": (LINK, b"same.txt"),
        },
    )
    assert diff.changed == (
        "added.txt",
        "altered.txt",
        "binary.bin",
        "library",
        "link",
        "new-name.txt",
        "new-submodule",
        "run.sh",
        "turned",
    )
    for part in (
        b"\nBinary files a/binary.bin and b/binary.bin differ\n",
        b"\nrename from old-name.txt\nrename to new-name.txt\n",
        b"\nold mode 100644\nnew mode 100755\n",
        b"\n--- a/gone.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-no longer\n",
        b"\n-Subproject commit %s\n+Subproject commit %s\n" % (b"ab" * 20, b"cd" * 20),
    ):
        assert part in diff.patch


def test_a_diff_with_only_a_deletion_has_no_changed_file(read):
    diff = read({"a.txt": b"one\n"}, {})
    assert diff.changed == ()
    assert b"\n-one\n" in diff.patch


def test_git_is_asked_twice_with_the_same_options(repo, commands, clock):
    base, head = repo.commit({"a.txt": b"one\n"}), repo.commit({"a.txt": b"two\n"})
    read_diff(commands, repo.path, base, head, Budget(clock, SECONDS))
    assert commands.started == [
        [*BIG_FILE, "diff", "--name-status", "-z", *OPTIONS, base, head],
        [*BIG_FILE, "diff", *OPTIONS, base, head],
    ]


def test_only_a_text_over_the_threshold_is_taken_for_binary(read, monkeypatch):
    text = b"x" * 99 + b"\n"
    binary = b"\nBinary files /dev/null and b/a.txt differ\n"
    patch = read({}, {"a.txt": text}).patch
    assert patch.endswith(b"\n+" + text)
    assert binary not in patch
    monkeypatch.setattr(gitlab_diff, "_BIG_FILE", "10")
    assert read({}, {"a.txt": text}).patch.endswith(binary)


def test_a_large_binary_that_is_replaced_is_one_line(read):
    large = b"\0" * (33 * 1024 * 1024)
    diff = read({"a.bin": large}, {"a.bin": large[1:] + b"x"})
    assert diff.changed == ("a.bin",)
    assert diff.patch.endswith(b"\nBinary files a/a.bin and b/a.bin differ\n")
    assert diff.patch.count(b"\n") == 3  # with the two lines of the header


def test_the_attributes_of_the_project_have_no_effect(read):
    attributes = b"*.lock -diff\n*.txt diff=fox\n"
    diff = read(
        {".gitattributes": attributes, "a.lock": b"one\n", "a.txt": b"three\n"},
        {".gitattributes": attributes, "a.lock": b"two\n", "a.txt": b"four\n"},
    )
    assert diff.changed == ("a.lock", "a.txt")
    assert b"\n--- a/a.lock\n+++ b/a.lock\n@@ -1 +1 @@\n-one\n+two\n" in diff.patch
    assert b"\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-three\n+four\n" in diff.patch


def test_a_submodule_that_the_project_ignores_is_shown(read):
    modules = b'[submodule "library"]\n\tpath = library\n\turl = ../library\n\tignore = all\n'
    diff = read(
        {".gitmodules": modules, "library": (SUBMODULE, b"ab" * 20)},
        {".gitmodules": modules, "library": (SUBMODULE, b"cd" * 20)},
    )
    assert diff.changed == ("library",)


def test_a_line_that_is_not_utf8_stays_as_it_is(read):
    line = b"caf\xe9 \xff\xfe\r"
    diff = read({"a.txt": b"one\n"}, {"a.txt": line + b"\n"})
    assert diff.patch.endswith(b"\n-one\n+" + line + b"\n")


def test_names_that_git_puts_in_quotes_are_read(read):
    names = ['quo"te', "tab\there", "with space", "ünïcode"]
    assert read({}, dict.fromkeys(names, b"x\n")).changed == tuple(names)


def test_the_paths_are_sorted_by_code_point(read):
    """git lists the files of a tree in the order of the tree, and nothing checks that here."""
    names = ["\U0001f98a", "\uff5e", "é", "b", "a", "B"]
    assert read({}, dict.fromkeys(names, b"x\n")).changed == tuple(reversed(names))


# What is refused


def test_equal_commits_are_empty(repo, commands, clock):
    commit = repo.commit({"a.txt": b"one\n"})
    with _refuses(EMPTY):
        read_diff(commands, repo.path, commit, commit, Budget(clock, SECONDS))


def test_commits_with_the_same_tree_are_empty(repo, commands, clock):
    files: Files = {"a.txt": b"one\n"}
    base, head = repo.commit(files), repo.commit(files, message="Change nothing")
    assert base != head
    with _refuses(EMPTY):
        read_diff(commands, repo.path, base, head, Budget(clock, SECONDS))


def test_over_1000_files_are_refused(read, commands):
    names = [f"{n:04}" for n in range(1001)]
    assert read({}, dict.fromkeys(names[:1000], b"x\n")).changed == tuple(names[:1000])
    commands.started.clear()
    with _refuses(TOO_MANY_FILES):
        read({}, dict.fromkeys(names, b"x\n"))
    assert len(commands.started) == 1


def test_a_rename_counts_once(read):
    """The 501 renames have 1,002 paths."""
    old = {f"a{n:03}": b"file %d\n" % n for n in range(501)}
    new = {name.replace("a", "b"): content for name, content in old.items()}
    assert read(old, new).changed == tuple(new)


def test_a_listing_over_its_limit_counts_as_too_many_files(read, monkeypatch):
    monkeypatch.setattr(gitlab_diff, "_MAX_LISTING", 10)
    assert read({}, {"seven77": b"x\n"}).changed == ("seven77",)  # A, NUL, the name, NUL
    with _refuses(TOO_MANY_FILES):
        read({}, {"eight888": b"x\n"})


def test_the_longest_paths_fit_in_the_listing():
    assert 1000 * (len(b"R100\0") + 2 * len(b"x" * 4096 + b"\0")) <= gitlab_diff._MAX_LISTING


def test_over_5_mib_are_refused(read):
    around = len(read({}, {"a.txt": b"x\n"}).patch) - 1  # all but the line's text
    text = b"x" * (MAX_PATCH - around)
    assert len(read({}, {"a.txt": text + b"\n"}).patch) == MAX_PATCH
    with _refuses(TOO_MANY_BYTES):
        read({}, {"a.txt": text + b"x\n"})


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ({}, {b"\xff": b"x\n"}),
        ({b"\xff": b"x\n"}, {}),
        ({b"\xff": b"x\n"}, {"a": b"x\n"}),
        ({"a": b"x\n"}, {b"\xff": b"x\n"}),
    ],
    ids=["added", "deleted", "renamed from", "renamed to"],
)
def test_a_path_that_is_not_utf8_is_refused(read, commands, old, new):
    with _refuses(UNSAFE):
        read(old, new)
    assert len(commands.started) == 1


# What git and the patch must agree on


def test_a_file_that_the_patch_lacks_raises(read, monkeypatch):
    monkeypatch.setattr(gitlab_diff, "parse_patch", lambda patch: parse_patch(patch)[1:])
    with pytest.raises(RuntimeError, match="doesn't have the files") as raised:
        read({}, {MARKER: b"x\n", "z": b"x\n"})
    _assert_no_marker(raised.value)


def test_a_patch_that_cannot_be_read_raises(read, monkeypatch):
    monkeypatch.setattr(
        gitlab_diff, "parse_patch", lambda patch: parse_patch(patch + MARKER.encode())
    )
    with pytest.raises(RuntimeError, match="can't be read") as raised:
        read({}, {MARKER: b"x\n"})
    _assert_no_marker(raised.value)


# Errors


@pytest.mark.parametrize(
    ("old", "new", "refusal"),
    [
        ({MARKER: b"x\n"}, {MARKER: b"x\n"}, EMPTY),
        ({}, {MARKER.encode() + b"\xff": b"x\n"}, UNSAFE),
        ({}, {f"{MARKER}-{n:04}": b"x\n" for n in range(1001)}, TOO_MANY_FILES),
        ({}, {MARKER: MARKER.encode() * 300_000}, TOO_MANY_BYTES),
    ],
    ids=["empty", "unsafe", "files", "bytes"],
)
def test_no_refusal_holds_a_path_or_a_line(read, old, new, refusal):
    with _refuses(refusal) as raised:
        read(old, new)
    _assert_no_marker(raised.value)


def test_a_failure_of_git_passes_through(repo, commands, clock):
    commit = repo.commit({"a.txt": b"one\n"})
    with pytest.raises(CommandError, check=lambda error: error.kind == "exit"):
        read_diff(commands, repo.path, commit, "ab" * 20, Budget(clock, SECONDS))


def test_the_end_of_the_time_passes_through(repo, commands, clock):
    commit = repo.commit({"a.txt": b"one\n"})
    budget = Budget(clock, SECONDS)
    clock.advance(SECONDS)
    with pytest.raises(CommandError, check=lambda error: error.kind == "timeout"):
        read_diff(commands, repo.path, commit, commit, budget)
