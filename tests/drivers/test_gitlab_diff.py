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
FOLDER = "40000"
OPTIONS = ["--no-ext-diff", "--no-textconv", "--no-color", "--find-renames"]
EMPTY = (
    "diff_empty",
    "the merge request changes nothing against its target branch: name another one with --target",
)
TOO_MANY_FILES = ("diff_too_large", "over 1,000 changed files: is the target branch right?")
TOO_MANY_BYTES = ("diff_too_large", "over 5 MiB of changes: is the target branch right?")
TOO_LARGE_FILES = ("diff_too_large", "over 64 MiB of changed files: is the target branch right?")
UNSAFE = ("snapshot_unsafe", "a file name can't be used here")

type Files = dict[str | bytes, bytes | tuple[str, bytes]]  # content, or mode and content


class Repository:
    """A bare repository without a ref. Nothing checks the names and the order of its files."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self._git("init", "--quiet", "--bare", "--template=")

    def commit(self, files: Files, *, message: str = "Change files") -> str:
        """A commit of exactly ``files`` in the top folder."""
        person = "Quick Fox <fox@example.test> 1700000000 +0000"
        tree = self.tree(files)
        text = f"tree {tree}\nauthor {person}\ncommitter {person}\n\n{message}\n"
        return self._write("commit", text.encode())

    def tree(self, files: Files) -> str:
        """A tree of exactly ``files``. The content of a submodule or a folder is its ID."""
        blobs: dict[bytes, str] = {}
        entries = []
        for name, file in files.items():
            mode, content = file if isinstance(file, tuple) else (FILE, file)
            if mode in (SUBMODULE, FOLDER):
                sha = content.decode()
            else:
                sha = blobs.get(content) or self._write("blob", content)
                blobs[content] = sha
            entries.append(b"%s %s\0%s" % (mode.encode(), os.fsencode(name), bytes.fromhex(sha)))
        return self._write("tree", b"".join(entries))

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
        ["diff", "--name-status", "-z", *OPTIONS, base, head],
        ["diff", *OPTIONS, base, head],
    ]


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


# What is refused before git compares


def test_a_tree_with_too_many_files_is_refused_before_git_compares(read, commands):
    """git keeps every changed file in memory before it prints the first."""
    names = [f"{n:05}" for n in range(51_001)]
    old = dict.fromkeys(names, b"x\n")
    with _refuses(TOO_MANY_FILES):
        read(old, old | {"00000": b"y\n"})
    with _refuses(TOO_MANY_FILES):
        read({}, old)
    assert commands.started == []


def test_too_many_bytes_of_changed_files_are_refused_before_git_compares(read, commands):
    big = b"\0" * (32 * 1024 * 1024)
    same = {"same.bin": b"\1" * (65 * 1024 * 1024)}  # what doesn't change doesn't count
    assert read(same | {"a.bin": big}, same | {"a.bin": big[1:] + b"x"}).changed == ("a.bin",)
    commands.started.clear()
    with _refuses(TOO_LARGE_FILES):
        read({"a.bin": big}, {"a.bin": big + b"x"})
    assert commands.started == []


def test_the_limit_on_entries_holds_for_each_commit(read, commands, monkeypatch):
    monkeypatch.setattr(gitlab_diff, "_MAX_ENTRIES", 2)
    two, three = dict.fromkeys("ab", b"x\n"), dict.fromkeys(["a", "b", MARKER], b"x\n")
    assert read({"c": b"y\n", "d": b"z\n"}, two).changed == ("a", "b")
    commands.started.clear()
    for old, new in ((three, two), (two, three)):
        with _refuses(TOO_MANY_FILES) as raised:
            read(old, new)
        _assert_no_marker(raised.value)
    assert commands.started == []


def test_the_limit_on_bytes_holds_for_both_sides_together(read, commands, monkeypatch):
    monkeypatch.setattr(gitlab_diff, "_MAX_CHANGED", 10)
    same = {"same": b"x" * 11}
    old = same | {MARKER: b"1234\n"}
    assert read(old, same | {MARKER: b"5678\n"}).changed == (MARKER,)
    commands.started.clear()
    for new in (same | {MARKER: b"56789\n"}, same | {MARKER: b"5678\n", "b": b"\n"}):
        with _refuses(TOO_LARGE_FILES) as raised:
            read(old, new)
        _assert_no_marker(raised.value)
    assert commands.started == []


@pytest.mark.parametrize(
    "new", [{"a": (EXECUTABLE, b"1234\n")}, {"b": b"1234\n"}], ids=["mode", "path"]
)
def test_a_file_with_another_mode_or_path_counts_as_changed(read, monkeypatch, new):
    monkeypatch.setattr(gitlab_diff, "_MAX_CHANGED", 9)
    with _refuses(TOO_LARGE_FILES):
        read({"a": b"1234\n"}, new)


@pytest.mark.parametrize(
    "turned", [False, True], ids=["in the new tree", "in both, in another order"]
)
def test_a_name_that_a_tree_has_twice_is_refused_before_git_compares(read, commands, turned):
    """git compares such entries by their order, so equal ones can still be loaded."""
    twice: Files = {"a": b"1234\n", b"a": b"5678\n"}
    old = dict(reversed(twice.items())) if turned else {"a": b"1234\n"}
    with _refuses(UNSAFE):
        read(old, twice)
    assert commands.started == []


@pytest.mark.parametrize("beside", ["folder", "file"])
def test_a_folder_that_repeats_a_path_is_refused_in_either_commit(repo, read, commands, beside):
    """Either the folder is there twice, or a file has the path of a file in it as its name."""
    one, two = ((FOLDER, repo.tree({MARKER: text}).encode()) for text in (b"1234\n", b"5678\n"))
    other: Files = {b"d": two} if beside == "folder" else {f"d/{MARKER}": b"5678\n"}
    once: Files = {"d": one}
    assert read({}, once).changed == (f"d/{MARKER}",)
    commands.started.clear()
    for old, new in ((once, once | other), (once | other, once)):
        with _refuses(UNSAFE) as raised:
            read(old, new)
        _assert_no_marker(raised.value)
    assert commands.started == []


def test_a_repeated_path_is_found_across_chunks(read, commands, monkeypatch):
    monkeypatch.setattr(gitlab_diff, "_CHUNK", 1)
    with _refuses(UNSAFE):
        read({}, {"a": b"1234\n", "b": b"x\n", b"a": b"1234\n"})
    assert commands.started == []


def test_files_that_git_compares_though_both_commits_have_them_count(
    repo, commands, clock, monkeypatch
):
    """In trees that aren't sorted, git takes such files for deleted and added, and loads them."""
    big, small = b"\n" * 100 + b"1234\n", b"x\n"
    folder = (FOLDER, repo.tree({"a.b": big}).encode())
    other = (FOLDER, repo.tree({"c": small}).encode())
    base = repo.commit({"a": folder, "a.b": big})
    head = repo.commit({"a.b": big, "b": other, "a": folder})
    monkeypatch.setattr(gitlab_diff, "_MAX_CHANGED", 4 * len(big) + len(small) - 1)
    with _refuses(TOO_LARGE_FILES):
        read_diff(commands, repo.path, base, head, Budget(clock, SECONDS))
    assert commands.started == []


def test_a_single_file_over_its_limit_is_refused_even_if_it_did_not_change(
    read, commands, monkeypatch
):
    monkeypatch.setattr(gitlab_diff, "_MAX_FILE", 5)
    small: Files = {"a": b"1234\n"}
    assert read(small, small | {"b": b"x\n"}).changed == ("b",)
    commands.started.clear()
    large: Files = {"a": b"12345\n"}
    for old, new in ((large, large | {"b": b"x\n"}), (large, {}), ({}, large)):
        with _refuses(TOO_LARGE_FILES):
            read(old, new)
    assert commands.started == []


def test_a_submodule_counts_as_no_bytes(read, monkeypatch):
    monkeypatch.setattr(gitlab_diff, "_MAX_CHANGED", 0)
    assert read({}, {"library": (SUBMODULE, b"ab" * 20)}).changed == ("library",)


def test_a_file_whose_id_a_submodule_has_too_counts(repo, commands, clock, monkeypatch):
    """Such a tree is valid, as nothing checks that the ID of a submodule is one of a commit."""
    monkeypatch.setattr(gitlab_diff, "_MAX_CHANGED", 4)
    large = b"1234\n"
    blob = repo._write("blob", large).encode()
    base = repo.commit({"a": b""})
    for head in ({"a": large, "z": (SUBMODULE, blob)}, {"a": (SUBMODULE, blob), "z": large}):
        for old, new in ((base, repo.commit(head)), (repo.commit(head), base)):
            with _refuses(TOO_LARGE_FILES):
                read_diff(commands, repo.path, old, new, Budget(clock, SECONDS))
    assert commands.started == []


@pytest.mark.parametrize(
    ("limit", "names"),
    [("_MAX_LISTING", [MARKER]), ("_MAX_TREE_LISTING", [MARKER, MARKER + "2"])],
    ids=["one entry", "all entries"],
)
def test_long_names_are_refused_before_git_compares(read, commands, monkeypatch, limit, names):
    """A few packed bytes can hold a name of many megabytes, for thousands of files."""
    # <mode> <type> <ID> <size, padded to 7>\t<path>
    records = [f"{FILE} blob {'0' * 40} {2:>7}\t{name}" for name in names]
    length = len(records[0]) if limit == "_MAX_LISTING" else len("\0".join(records)) + 1
    files = dict.fromkeys(names, b"x\n")
    monkeypatch.setattr(gitlab_diff, "_CHUNK", 1)
    monkeypatch.setattr(gitlab_diff, limit, length)
    assert read({}, files).changed == tuple(names)
    commands.started.clear()
    monkeypatch.setattr(gitlab_diff, limit, length - 1)
    with _refuses(TOO_MANY_FILES) as raised:
        read({}, files)
    _assert_no_marker(raised.value)
    assert commands.started == []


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
