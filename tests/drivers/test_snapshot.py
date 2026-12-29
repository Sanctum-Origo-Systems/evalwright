"""``write_snapshot`` with real git and repositories that a careful git wouldn't make."""

import contextlib
import errno
import gc
import io
import os
import stat
import subprocess
import traceback
from collections.abc import Callable
from pathlib import Path

import pytest

from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.drivers import snapshot
from evalwright.drivers.commands import Budget, CommandError, Commands
from evalwright.drivers.snapshot import write_snapshot
from evalwright.worker.folders import empty_work_folder

MARKER = "the-lazy-dog-said-this"
SECONDS = 30
FILE, EXECUTABLE, LINK, SUBMODULE, TREE = "100644", "100755", "120000", "160000", "40000"
SUBMODULE_COMMIT = "ab" * 20
HINTS = {
    "snapshot_too_large": "the repository has over 50,000 files or 1 GiB",
    "snapshot_unsafe": "a file name in the repository can't be used here",
}
GIT_FOLDER_HINT = "the change holds a git repository made of ordinary files"

type Entry = tuple[str, str | bytes, str]  # mode, name, ID


class Repository:
    """A bare repository whose objects are written as they are given."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self._git("init", "--quiet", "--bare", "--template=")

    def blob(self, content: bytes) -> str:
        return self._write("blob", content)

    def tree(self, *entries: Entry) -> str:
        """A tree with these entries, in this order, whatever their names are."""
        return self._write(
            "tree",
            b"".join(
                b"%s %s\0%s" % (mode.encode(), os.fsencode(name), bytes.fromhex(sha))
                for mode, name, sha in entries
            ),
        )

    def commit(self, *entries: Entry) -> str:
        person = "Quick Fox <fox@example.test> 1700000000 +0000"
        text = f"tree {self.tree(*entries)}\nauthor {person}\ncommitter {person}\n\nChange files\n"
        return self._write("commit", text.encode())

    def files(self, *names: str | bytes) -> str:
        """A commit of files in the top folder, all with the text ``x``."""
        return self.commit(*((FILE, name, self.blob(b"x")) for name in names))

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
    """Notes which git commands are started, and can change what they print."""

    def __init__(self) -> None:
        super().__init__({"PATH": os.environ.get("PATH", os.defpath)}, poll_s=0.01)
        self.started: list[list[str]] = []
        self.change: dict[str, Callable[[bytes], bytes]] = {}

    @contextlib.contextmanager
    def git_stream(self, args, budget, **options):
        self.started.append(list(args))
        with super().git_stream(args, budget, **options) as stream:
            change = self.change.get(args[0])
            yield stream if change is None else io.BufferedReader(io.BytesIO(change(stream.read())))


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
def dest(tmp_path) -> Path:
    return tmp_path / "files"


@pytest.fixture
def write(repo, commands, clock, dest):
    def write(commit: str, **limits: int) -> None:
        write_snapshot(commands, repo.path, commit, dest, Budget(clock, SECONDS), **limits)

    return write


@pytest.fixture(autouse=True)
def _nothing_stays_open():
    """No test leaves a file or folder open, whichever way it ends."""
    gc.collect()  # so that nothing an earlier test left in memory is closed while this one runs
    before = os.listdir("/dev/fd")
    yield
    assert len(os.listdir("/dev/fd")) == len(before)


def _found(dest: Path) -> dict[str, bytes | None]:
    """Every file under ``dest`` with its bytes, and every folder with None. Checks the modes."""
    assert stat.S_IMODE(dest.lstat().st_mode) == 0o700
    found: dict[str, bytes | None] = {}
    for path in sorted(dest.rglob("*")):
        mode = path.lstat().st_mode
        name = str(path.relative_to(dest))
        if stat.S_ISDIR(mode):
            assert stat.S_IMODE(mode) == 0o700
            found[name] = None
        else:
            assert stat.S_ISREG(mode)
            assert stat.S_IMODE(mode) == 0o600
            found[name] = path.read_bytes()
    return found


def _refuses(check: str, hint: str | None = None):
    def matches(error: EvalwrightError) -> bool:
        return error.code == ErrorCode.PREFLIGHT_FAILED and error.data == {
            "check": check,
            "hint": hint or HINTS[check],
        }

    return pytest.raises(EvalwrightError, check=matches)


def _assert_only_listed(commands: WatchedCommands, commit: str, dest: Path) -> None:
    assert commands.started == [["ls-tree", "-r", "-z", "-l", commit]]
    assert not dest.exists()


# What is written


def test_files_hold_exactly_the_bytes_that_git_stores(repo, write, commands, dest):
    attributes = b"* text eol=crlf ident filter=shout\n"
    main = b"# $Id$\nprint('fox')\n"
    noise = bytes(range(256)) * 1000  # more than one chunk
    commit = repo.commit(
        (FILE, ".gitattributes", repo.blob(attributes)),
        (FILE, "crlf.txt", repo.blob(b"one\r\ntwo\r\n")),
        (FILE, "empty", repo.blob(b"")),
        (EXECUTABLE, "run.sh", repo.blob(b"#!/bin/sh\n")),
        (
            TREE,
            "src",
            repo.tree(
                (TREE, "deep", repo.tree((FILE, "noise.bin", repo.blob(noise)))),
                (FILE, "main.py", repo.blob(main)),
            ),
        ),
        (FILE, "z\nü", repo.blob(b"no newline at the end")),
    )
    write(commit)
    assert _found(dest) == {
        ".gitattributes": attributes,
        "crlf.txt": b"one\r\ntwo\r\n",
        "empty": b"",
        "run.sh": b"#!/bin/sh\n",
        "src": None,
        "src/deep": None,
        "src/deep/noise.bin": noise,
        "src/main.py": main,
        "z\nü": b"no newline at the end",
    }
    assert commands.started == [["ls-tree", "-r", "-z", "-l", commit], ["cat-file", "--batch"]]
    # The list of IDs is gone too.
    assert {path.name for path in repo.path.iterdir()} <= {"HEAD", "config", "objects", "refs"}


def test_a_symlink_becomes_a_file_with_its_target(repo, write, dest):
    commit = repo.commit(
        (LINK, "absolute", repo.blob(b"/etc/hostname")),
        (TREE, "folder", repo.tree((LINK, "relative", repo.blob(b"../../x")))),
    )
    write(commit)
    assert _found(dest) == {
        "absolute": b"/etc/hostname",
        "folder": None,
        "folder/relative": b"../../x",
    }


def test_a_submodule_becomes_an_empty_folder(repo, write, dest):
    commit = repo.commit(
        (FILE, "a.txt", repo.blob(b"one\n")),
        (SUBMODULE, "library", SUBMODULE_COMMIT),
        (TREE, "vendor", repo.tree((SUBMODULE, "other", SUBMODULE_COMMIT))),
        (FILE, "z.txt", repo.blob(b"two\n")),
    )
    write(commit)
    assert _found(dest) == {
        "a.txt": b"one\n",
        "library": None,
        "vendor": None,
        "vendor/other": None,
        "z.txt": b"two\n",
    }


def test_an_lfs_file_stays_a_pointer(repo, write, dest):
    pointer = (
        b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"ab" * 32 + b"\nsize 12345\n"
    )
    attributes = b"*.bin filter=lfs diff=lfs merge=lfs -text\n"
    write(
        repo.commit(
            (FILE, ".gitattributes", repo.blob(attributes)), (FILE, "a.bin", repo.blob(pointer))
        )
    )
    assert _found(dest) == {".gitattributes": attributes, "a.bin": pointer}


def test_an_empty_tree_is_an_empty_folder(repo, write, dest):
    write(repo.commit())
    assert _found(dest) == {}


# What the listing refuses


@pytest.mark.parametrize(
    "name",
    [
        b"not-utf8-\xff",
        "/etc/fox",
        "a//b",
        "a/",
        ".",
        "a/./b",
        "..",
        "../fox",
        "a/../../fox",
        ".git",
        ".GIT",
        "a/.Git/config",
        ".g\u200cit",
        "a/\ufeff.GIT/config",
    ],
)
def test_an_unsafe_path_is_refused(repo, write, commands, dest, name):
    commit = repo.files("a-good-one", name)
    with _refuses("snapshot_unsafe"):
        write(commit)
    _assert_only_listed(commands, commit, dest)


@pytest.mark.parametrize("name", ["..", ".git"])
@pytest.mark.parametrize("mode", [TREE, SUBMODULE])
def test_an_unsafe_folder_is_refused(repo, write, commands, dest, mode, name):
    tree = repo.tree((FILE, "config", repo.blob(b"x")))
    commit = repo.commit((mode, name, tree if mode == TREE else SUBMODULE_COMMIT))
    with _refuses("snapshot_unsafe"):
        write(commit)
    _assert_only_listed(commands, commit, dest)


def test_names_that_only_look_like_unsafe_ones_pass(repo, write, dest):
    names = ["...", "..a", ".github", ".gitignore", "a.git", "back\\slash", "git"]
    write(repo.files(*names))
    assert list(_found(dest)) == sorted(names)


def _nested(repo: Repository, *paths: str) -> str:
    """A commit of files with these paths, each in the folders that its path names."""

    def tree(paths: list[str]) -> list[Entry]:
        folders: dict[str, list[str]] = {}
        entries: list[Entry] = []
        for path in paths:
            name, slash, rest = path.partition("/")
            if slash:
                folders.setdefault(name, []).append(rest)
            else:
                entries.append((FILE, name, repo.blob(b"x")))
        entries += [(TREE, name, repo.tree(*tree(rest))) for name, rest in folders.items()]
        return sorted(entries, key=lambda entry: entry[1])

    return repo.commit(*tree(list(paths)))


@pytest.mark.parametrize("folder", ["", "a/", f"a/{MARKER}/"])
@pytest.mark.parametrize(
    "names",
    [
        ["HEAD", "objects/x", "refs/heads/x"],
        ["HEAD", "commondir"],
        ["HEAD/x", "objects", "refs"],
        ["HEAD/x", "commondir/x"],
        ["HEAD", "objects/x", "other/deep/x", "refs/x"],  # other folders come in between
        ["head", "Objects/x", "REFS/x"],
        ["Head", "CommonDir"],
        ["HE\u200cAD", "objects/x", "refs/x"],
        ["HEAD", "obj\u200cects/x", "refs/x"],
        ["HEAD", "objects/x", "refs\u200c/x"],
        ["HEAD", "\u200ccommondir"],
    ],
)
def test_a_repository_of_ordinary_files_is_refused(repo, write, commands, dest, folder, names):
    commit = _nested(repo, *(folder + name for name in names))
    with _refuses("snapshot_unsafe", GIT_FOLDER_HINT) as raised:
        write(commit)
    _assert_only_listed(commands, commit, dest)
    _assert_no_marker(raised.value)


@pytest.mark.parametrize("mode", [LINK, SUBMODULE])
def test_a_link_or_submodule_is_a_part_of_a_repository(repo, write, commands, dest, mode):
    x = repo.blob(b"x")
    objects = (mode, "objects", x if mode == LINK else SUBMODULE_COMMIT)
    commit = repo.commit((FILE, "HEAD", x), objects, (FILE, "refs", x))
    with _refuses("snapshot_unsafe", GIT_FOLDER_HINT):
        write(commit)
    _assert_only_listed(commands, commit, dest)


@pytest.mark.parametrize(
    ("one", "other"), [("A", "a"), ("caf\u00e9", "cafe\u0301"), ("CAF\u00c9", "cafe\u0301")]
)
@pytest.mark.parametrize("rest", [["objects/x", "refs/x"], ["commondir"]])
def test_a_repository_in_two_spellings_of_a_folder_is_refused(
    repo, write, commands, dest, one, other, rest
):
    """A disk that ignores letter case and Unicode form, as on a Mac, makes one folder of them."""
    commit = _nested(repo, f"{one}/HEAD", *(f"{other}/{name}" for name in rest))
    with _refuses("snapshot_unsafe", GIT_FOLDER_HINT):
        write(commit)
    _assert_only_listed(commands, commit, dest)


@pytest.mark.parametrize(
    "names",
    [
        ["HEAD"],
        ["objects/x", "refs/x"],
        ["commondir"],
        ["commondir", "objects/x", "refs/x"],
        ["HEAD", "objects/x"],
        ["HEAD", "refs/x"],
        ["HEAD", "sub/objects/x", "sub/refs/x"],
        ["HEAD", "objects/refs/x"],
        ["HEAD", "sub/commondir"],
        ["objects/x", "refs/x", "sub/HEAD"],
        ["one/HEAD", "two/objects/x", "two/refs/x"],
        ["\u200c/HEAD", "commondir"],
    ],
)
def test_a_part_of_a_repository_is_written(repo, write, dest, names):
    write(_nested(repo, *names))
    assert {name for name, content in _found(dest).items() if content is not None} == set(names)


@pytest.mark.parametrize("mode", [b"100664", b"040000", b"010644", b"000000"])
def test_any_other_mode_is_refused(repo, write, commands, dest, mode):
    """git itself turns every mode it reads into one that it knows, so its output is changed."""
    commit = repo.files("a.txt", "b.txt")
    # The last of the two entries.
    commands.change["ls-tree"] = lambda listing: mode.join(listing.rsplit(b"100644", 1))
    with _refuses("snapshot_unsafe"):
        write(commit)
    _assert_only_listed(commands, commit, dest)


def test_too_many_files_are_refused(repo, write, commands, dest):
    commit = repo.commit(
        (FILE, "a", repo.blob(b"x")),
        (SUBMODULE, "b", SUBMODULE_COMMIT),
        (LINK, "c", repo.blob(b"a")),
    )
    with _refuses("snapshot_too_large"):
        write(commit, max_files=2)
    _assert_only_listed(commands, commit, dest)
    write(commit, max_files=3)
    assert list(_found(dest)) == ["a", "b", "c"]


def test_too_many_bytes_are_refused_by_the_listing(repo, write, commands, dest):
    commit = repo.commit((FILE, "zeros", repo.blob(bytes(1_000_000))))
    stored = sum(path.stat().st_size for path in repo.path.rglob("*") if path.is_file())
    assert stored < 100_000
    with _refuses("snapshot_too_large"):
        write(commit, max_bytes=999_999)
    _assert_only_listed(commands, commit, dest)
    write(commit, max_bytes=1_000_000)
    assert _found(dest) == {"zeros": bytes(1_000_000)}


def test_the_bytes_of_all_files_and_links_count(repo, write, commands, dest):
    commit = repo.commit((FILE, "a", repo.blob(b"12345")), (LINK, "b", repo.blob(b"12345")))
    with _refuses("snapshot_too_large"):
        write(commit, max_bytes=9)
    _assert_only_listed(commands, commit, dest)
    write(commit, max_bytes=10)


def test_the_limits_without_arguments(repo, write, commands, dest):
    blob = b"100644 blob " + b"ab" * 20
    commit = repo.files("a")
    commands.change["ls-tree"] = lambda _: b"".join(
        b"%s 1\t%d\0" % (blob, n) for n in range(50_001)
    )
    with _refuses("snapshot_too_large"):
        write(commit)
    commands.change["ls-tree"] = lambda _: b"%s %d\ta\0" % (blob, (1 << 30) + 1)
    with _refuses("snapshot_too_large"):
        write(commit)
    assert not dest.exists()


def test_the_listing_is_left_at_the_limit(repo, commands, clock, dest, monkeypatch):
    class Endless(io.RawIOBase):
        """One entry for each read, and an error after the third."""

        reads = 0

        def readable(self):
            return True

        def readinto(self, buffer):
            self.reads += 1
            assert self.reads <= 3
            record = b"100644 blob %s 1\t%d\0" % (b"ab" * 20, self.reads)
            buffer[: len(record)] = record
            return len(record)

    listing = Endless()
    monkeypatch.setattr(
        commands, "git_stream", lambda *_, **__: contextlib.nullcontext(io.BufferedReader(listing))
    )
    with _refuses("snapshot_too_large"):
        write_snapshot(commands, repo.path, "ab" * 20, dest, Budget(clock, SECONDS), max_files=2)
    assert listing.reads == 3


@pytest.mark.parametrize("length", [4097, 200_000])
def test_a_path_that_no_disk_takes_is_not_kept(repo, write, commands, dest, length):
    commit = repo.files("a", "b" * length)
    with pytest.raises(OSError, check=lambda error: error.errno == errno.ENAMETOOLONG):
        write(commit)
    _assert_only_listed(commands, commit, dest)


def test_a_file_that_the_repository_lacks_raises(repo, write, commands, dest):
    commit = repo.commit((FILE, MARKER, "ab" * 20))
    with pytest.raises((ValueError, CommandError)) as raised:
        write(commit)
    assert MARKER not in str(raised.value)
    _assert_only_listed(commands, commit, dest)


def test_a_listing_that_was_cut_short_raises(repo, write, commands, dest):
    commit = repo.files("a", "b")
    commands.change["ls-tree"] = lambda listing: listing[:-1]
    with pytest.raises(ValueError, match="cut short"):
        write(commit)
    _assert_only_listed(commands, commit, dest)


# Names that are taken


def test_a_name_that_exists_already_is_refused(repo, write, dest, monkeypatch):
    """As on a disk that ignores letter case."""
    real, taken = snapshot._create, set()

    def create(folder, name):
        if name.lower() in taken:
            raise FileExistsError(errno.EEXIST, "File exists", name)
        taken.add(name.lower())
        return real(folder, name)

    monkeypatch.setattr(snapshot, "_create", create)
    with _refuses("snapshot_unsafe"):
        write(repo.files("README", "readme"))
    assert _found(dest) == {"README": b"x"}


def test_the_same_path_twice_is_refused(repo, write, dest):
    commit = repo.commit((FILE, "a", repo.blob(b"one")), (FILE, "a", repo.blob(b"two")))
    with _refuses("snapshot_unsafe"):
        write(commit)
    assert _found(dest) == {"a": b"one"}


@pytest.mark.parametrize("kind", ["folder", "submodule"])
@pytest.mark.parametrize("file_first", [True, False])
@pytest.mark.parametrize("mode", [FILE, LINK])
def test_a_file_and_a_folder_of_one_name_are_refused(repo, write, dest, kind, file_first, mode):
    inner = repo.tree((FILE, "b", repo.blob(b"x")))
    folder = (TREE, "a", inner) if kind == "folder" else (SUBMODULE, "a", SUBMODULE_COMMIT)
    entries = [(mode, "a", repo.blob(b"/etc")), folder]
    with _refuses("snapshot_unsafe"):
        write(repo.commit(*(entries if file_first else reversed(entries))))
    assert dest.is_dir()


def test_a_folder_may_come_twice(repo, write, dest):
    """As two spellings of a folder do on a disk that ignores letter case."""
    one, two = (repo.tree((FILE, name, repo.blob(b"x"))) for name in ("one", "two"))
    write(repo.commit((TREE, "a", one), (FILE, "b", repo.blob(b"x")), (TREE, "a", two)))
    assert _found(dest) == {"a": None, "a/one": b"x", "a/two": b"x", "b": b"x"}


def test_a_planted_link_is_not_followed(repo, write, commands, dest, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    dest.symlink_to(outside)
    commit = repo.files("a")
    with pytest.raises(FileExistsError):
        write(commit)
    assert list(outside.iterdir()) == []
    assert dest.is_symlink()
    assert len(commands.started) == 1


def test_a_file_that_is_a_planted_link_is_not_followed(tmp_path):
    (tmp_path / "link").symlink_to(tmp_path / "outside")
    folder = os.open(tmp_path, os.O_RDONLY)
    try:
        with pytest.raises(FileExistsError):
            snapshot._create(folder, b"link")
    finally:
        os.close(folder)
    assert not (tmp_path / "outside").exists()


# What git answers


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b" blob 3\ntwo\n", b" blob 4\ntwo!\n"),  # another size
        (b" blob 3\ntwo\n", b" blob 2\ntw\n"),
        (b" blob 3\ntwo\n", b" tree 3\ntwo\n"),
        (b" blob 3\ntwo\n", b" missing\n"),
    ],
)
def test_another_answer_than_listed_raises(repo, write, commands, dest, old, new):
    commit = repo.commit(
        *((FILE, name, repo.blob(name.encode())) for name in ("one", "two", "six"))
    )
    commands.change["cat-file"] = lambda output: output.replace(old, new)
    with pytest.raises(ValueError, match="doesn't match"):
        write(commit)
    assert _found(dest) == {"one": b"one"}


def test_an_answer_with_another_id_raises(repo, write, commands, dest):
    one, two, six = (repo.blob(content) for content in (b"one", b"two", b"six"))
    commit = repo.commit((FILE, "one", one), (FILE, "two", two), (FILE, "six", six))
    commands.change["cat-file"] = lambda output: output.replace(two.encode(), six.encode())
    with pytest.raises(ValueError, match="doesn't match"):
        write(commit)
    assert _found(dest) == {"one": b"one"}


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (lambda output: output[:-2], "cut short"),
        (lambda output: output[:-1], "doesn't match"),
        (lambda output: output[:-1] + b"!", "doesn't match"),
        (lambda output: output + b"more", "doesn't match"),
    ],
)
def test_answers_that_end_elsewhere_raise(repo, write, commands, change, match):
    commands.change["cat-file"] = change
    with pytest.raises(ValueError, match=match):
        write(repo.files("a"))


# Errors that pass through


def test_a_failure_of_git_passes_through(write, dest):
    with pytest.raises(CommandError, check=lambda error: error.kind == "exit"):
        write("ab" * 20)
    assert not dest.exists()


def test_the_time_also_ends_the_writing(repo, write, clock, dest, monkeypatch):
    """Submodules need nothing from git, so its end at the limit wouldn't stop them."""
    real = snapshot._make_folder

    def make_folder(parent, name):
        clock.advance(SECONDS)
        return real(parent, name)

    monkeypatch.setattr(snapshot, "_make_folder", make_folder)
    inner = repo.tree((SUBMODULE, "library", SUBMODULE_COMMIT))
    with pytest.raises(CommandError, check=lambda error: error.kind == "timeout"):
        write(repo.commit((TREE, "a", inner), (TREE, "b", inner)))
    assert _found(dest) == {"a": None, "a/library": None}


@pytest.mark.parametrize("mode", [FILE, SUBMODULE])
def test_a_name_too_long_for_the_disk_passes_through(repo, write, mode):
    name = MARKER * 20
    sha = repo.blob(b"x") if mode == FILE else SUBMODULE_COMMIT
    with pytest.raises(OSError, check=lambda error: error.errno == errno.ENAMETOOLONG) as raised:
        write(repo.commit((mode, name, sha)))
    _assert_no_marker(raised.value)


def _assert_no_marker(error: BaseException) -> None:
    for text in (str(error), repr(error), *traceback.format_exception(error)):
        assert MARKER not in text


@pytest.mark.parametrize(
    "names",
    [
        [MARKER.encode() + b"\xff"],
        [f"{MARKER}/.git"],
        [f"../{MARKER}"],
        [MARKER, MARKER],
        [MARKER, f"{MARKER}/a"],
        [MARKER, "b", "c", "d"],
    ],
)
def test_no_refusal_names_a_path(repo, write, names):
    with pytest.raises(EvalwrightError) as raised:
        write(repo.files(*names), max_files=3)
    _assert_no_marker(raised.value)
    assert MARKER not in str(raised.value.data)


def test_no_wrong_answer_names_a_path(repo, write, commands):
    commands.change["cat-file"] = lambda output: b"nonsense"
    with pytest.raises(ValueError, match="doesn't match") as raised:
        write(repo.files(MARKER))
    _assert_no_marker(raised.value)


# Folders


def test_folders_count_too(repo, write, commands, dest):
    """A few KB of trees can ask for millions of folders, each of which takes a block on disk."""
    deep = repo.tree((FILE, "f", repo.blob(b"")))
    for _ in range(9):
        deep = repo.tree((TREE, "a", deep))
    commit = repo.commit(*((TREE, f"{n:03}", deep) for n in range(100)))  # 100 files, 1,000 folders
    with _refuses("snapshot_too_large"):
        write(commit, max_files=999)
    _assert_only_listed(commands, commit, dest)
    write(commit, max_files=1000)


def test_a_folder_of_many_files_counts_once(repo, write, dest):
    x = repo.blob(b"x")
    inner = repo.tree((FILE, "one", x), (FILE, "two", x))
    write(repo.commit((TREE, "a", repo.tree((TREE, "b", inner), (FILE, "c", x)))), max_files=3)
    assert _found(dest) == {"a": None, "a/b": None, "a/b/one": b"x", "a/b/two": b"x", "a/c": b"x"}


def test_a_path_too_deep_to_remove_is_refused(repo, commands, clock, tmp_path):
    def nested(parts: int) -> str:
        tree = repo.tree((FILE, "f", repo.blob(b"x")))
        for _ in range(parts - 2):
            tree = repo.tree((TREE, "a", tree))
        return repo.commit((TREE, "a", tree))

    work = tmp_path / "work"
    work.mkdir()
    dest = work / "files"
    budget = Budget(clock, SECONDS)
    commit = nested(201)
    with pytest.raises(OSError, check=lambda error: error.errno == errno.ENAMETOOLONG):
        write_snapshot(commands, repo.path, commit, dest, budget)
    _assert_only_listed(commands, commit, dest)
    write_snapshot(commands, repo.path, nested(200), dest, budget)
    assert dest.joinpath(*["a"] * 199, "f").read_bytes() == b"x"
    empty_work_folder(tmp_path)
    assert list(work.iterdir()) == []


def test_a_folder_that_became_a_link_is_not_followed(tmp_path):
    """Linux says "not a directory" and macOS "too many links". Both are fine."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "link").symlink_to(outside)
    folder = os.open(tmp_path, os.O_RDONLY)
    try:
        with pytest.raises((EvalwrightError, OSError)):
            os.close(snapshot._make_folder(folder, b"link"))
    finally:
        os.close(folder)


def test_a_new_dest_swapped_for_a_link_is_not_followed(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    real = os.mkdir

    def mkdir(name, mode=0o777, *, dir_fd=None):
        real(name, mode, dir_fd=dir_fd)
        os.rmdir(name, dir_fd=dir_fd)
        os.symlink(outside, name, dir_fd=dir_fd)

    monkeypatch.setattr(snapshot.os, "mkdir", mkdir)
    with pytest.raises(OSError), snapshot._new_folder(tmp_path / "files"):
        pass
