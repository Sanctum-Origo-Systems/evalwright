"""The scratch repositories with git itself, the stand-in for ``ssh`` and local repositories."""

import io
import os
import threading
from pathlib import Path

import pytest
from drivers.git_host import GitHost

from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.drivers import gitlab_repos
from evalwright.drivers.commands import Budget, CommandError, Commands
from evalwright.drivers.gitlab import Revisions, read_revisions
from evalwright.drivers.gitlab_repos import (
    History,
    Scratch,
    _join,
    fetch_files,
    read_history,
    scratch,
)
from evalwright.drivers.gitlab_url import MergeRequestRef

PROJECT = "fox-team/brown-fox"
MAIN = "refs/heads/main"
HEAD_REF = "refs/merge-requests/7/head"
REF = MergeRequestRef("gitlab.example.test", PROJECT, 7, None)
SECONDS = 300
NO_MERGE_BASE = {
    "check": "no_merge_base",
    "hint": "no shared commit with the target branch: "
    "name the right one with ?target=<branch> in the URL",
}


class WatchedCommands(Commands):
    """Notes what git is asked, and in which folder."""

    def __init__(self, environ) -> None:
        super().__init__(environ, poll_s=0.01)
        self.started: list[tuple[list[str], Path | None]] = []

    def git(self, args, budget, *, repo=None, max_output):
        self.started.append((list(args), repo))
        return super().git(args, budget, repo=repo, max_output=max_output)

    def git_stream(self, args, budget, *, repo=None, stdin=None):
        self.started.append((list(args), repo))
        return super().git_stream(args, budget, repo=repo, stdin=stdin)


@pytest.fixture
def host(tmp_path) -> GitHost:
    host = GitHost(tmp_path / "host")
    with open(host.repository(PROJECT) / "config", "a", encoding="ascii") as config:
        config.write("[uploadpack]\n\tallowFilter = true\n\tallowAnySHA1InWant = true\n")
    return host


@pytest.fixture
def remote(host) -> str:
    return host.url(PROJECT)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(1000)


@pytest.fixture
def budget(clock) -> Budget:
    return Budget(clock, SECONDS)


@pytest.fixture
def commands(host) -> WatchedCommands:
    return WatchedCommands(host.environ)


@pytest.fixture
def task_dir(tmp_path) -> Path:
    path = tmp_path / "task"
    path.mkdir()
    return path


@pytest.fixture
def repos(task_dir, commands, budget):
    with scratch(task_dir, commands, budget) as repos:
        yield repos


@pytest.fixture
def read(repos, commands, remote, budget):
    """Read the history of a target and a head."""

    def read(target: str, head: str) -> History:
        return read_history(
            commands, remote, Revisions(head, target, "main"), repos.commits, budget
        )

    return read


@pytest.fixture
def commit(host):
    """Commit one file that no other commit has. Its name is the message too, if there is none."""

    def commit(name: str, *parents: str, ref: str = HEAD_REF, message: str | None = None) -> str:
        files = {f"{name}.txt": f"{name}\n".encode()}
        text = name if message is None else message
        return host.commit(PROJECT, files, parents=parents, ref=ref, message=text)

    return commit


def _objects(commands, repo: Path, budget) -> dict[str, set[str]]:
    """The IDs of all objects in the repository, by type."""
    listed = commands.git(
        ["cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)"],
        budget,
        repo=repo,
        max_output=100_000,
    )
    objects: dict[str, set[str]] = {}
    for line in listed.decode().splitlines():
        kind, sha = line.split()
        objects.setdefault(kind, set()).add(sha)
    return objects


def _found(folder: Path) -> dict[str, bytes | None]:
    """Every file under the folder with its content, and every folder."""
    return {
        str(path.relative_to(folder)): None if path.is_dir() else path.read_bytes()
        for path in folder.rglob("*")
    }


# The two repositories


def test_both_are_new_private_and_bare(task_dir, commands, budget):
    previous = os.umask(0)
    try:
        with scratch(task_dir, commands, budget) as repos:
            folder = task_dir / "source.git"
            assert repos == Scratch(folder / "commits", folder / "files")
            assert sorted(folder.iterdir()) == [repos.commits, repos.files]
            assert folder.stat().st_mode & 0o777 == 0o700
            # The folder is only the one git works in, never in an argument.
            init = ["init", "--quiet", "--bare", "--template="]
            assert commands.started == [(init, repos.commits), (init, repos.files)]
            for repo in (repos.commits, repos.files):
                args = ["rev-parse", "--is-bare-repository"]
                assert commands.git(args, budget, repo=repo, max_output=100) == b"true\n"
                assert not (repo / "hooks").exists()
                assert _objects(commands, repo, budget) == {}
    finally:
        os.umask(previous)
    assert list(task_dir.iterdir()) == []


def test_they_are_gone_after_an_error(task_dir, commands, budget):
    with pytest.raises(ValueError, match="mine"), scratch(task_dir, commands, budget):
        raise ValueError("mine")
    assert list(task_dir.iterdir()) == []


@pytest.mark.parametrize("inside", [False, True])
def test_they_are_gone_after_the_time_is_up(task_dir, commands, clock, budget, remote, inside):
    if not inside:
        clock.advance(SECONDS)
    with pytest.raises(CommandError) as caught, scratch(task_dir, commands, budget) as repos:
        assert inside
        clock.advance(SECONDS)
        fetch_files(commands, remote, "ab" * 20, "cd" * 20, repos.files, budget)
    assert caught.value.kind == "timeout"
    assert list(task_dir.iterdir()) == []


def test_a_leftover_is_removed_first(task_dir, commands, budget):
    for name in ("source.git", "source-1.git"):
        (task_dir / name / "commits").mkdir(parents=True)
        (task_dir / name / "commits/old").write_bytes(b"old")
    (task_dir / "work").mkdir()
    with scratch(task_dir, commands, budget) as repos:
        assert sorted(path.name for path in task_dir.iterdir()) == ["source.git", "work"]
        assert not (repos.commits / "old").exists()
    assert [path.name for path in task_dir.iterdir()] == ["work"]


@pytest.fixture
def stuck(monkeypatch):
    """Call it, and no folder can be removed any more."""

    def refuse(*args, **options):
        raise PermissionError("stuck")

    return lambda: monkeypatch.setattr(os, "rmdir", refuse)


def test_nothing_is_made_while_a_leftover_stays(task_dir, commands, budget, stuck):
    (task_dir / "source.git").mkdir()
    stuck()
    with pytest.raises(PermissionError, match="stuck"), scratch(task_dir, commands, budget):
        raise AssertionError("the block must not run")
    assert commands.started == []
    assert not (task_dir / "source.git").exists()


def test_a_failed_removal_at_the_end_raises(task_dir, commands, budget, stuck):
    with pytest.raises(PermissionError, match="stuck"), scratch(task_dir, commands, budget):
        stuck()


def test_a_failed_removal_hides_no_other_error(task_dir, commands, budget, stuck):
    with pytest.raises(ValueError, match="mine"), scratch(task_dir, commands, budget):
        stuck()
        raise ValueError("mine")


def test_a_fetch_that_was_left_behind_never_reaches_the_new_one(
    host, task_dir, commands, budget, remote, commit, no_hang
):
    base = commit("base", ref=MAIN)
    head = commit("head", base)
    old = task_dir / "source.git/files"
    old.mkdir(parents=True)
    commands.git(["init", "--bare", "--template="], budget, repo=old, max_output=1000)
    ended = []

    def fetch():
        try:
            fetch_files(commands, remote, base, head, old, budget)
        except CommandError as error:
            ended.append(error.kind)
        else:
            ended.append("done")

    fetching = threading.Thread(target=fetch, daemon=True)
    up = threading.Event()
    host.wait()
    with host.once_up(up.set):
        fetching.start()
        assert up.wait(15)  # less than ``no_hang``
        with scratch(task_dir, commands, budget):
            before = _found(task_dir)
            assert "source.git/files/HEAD" in before
            assert ended == []
            host.gate.write_text("go\n")
            fetching.join()
            assert _found(task_dir) == before
    assert ended == ["exit"]  # its own folder is gone
    assert len(host.calls) == 1


# What is fetched


def test_one_gets_the_history_and_the_other_the_files(
    host, repos, commands, remote, budget, commit
):
    first = commit("first", ref=MAIN)
    base = commit("base", first, ref=MAIN)
    target = commit("target", base, ref=MAIN)
    middle = commit("middle", base)
    head = commit("head", middle)

    revisions = Revisions(head, target, "main")
    history = read_history(commands, remote, revisions, repos.commits, budget)
    assert history == History(base, "middle\n\nhead")
    assert _objects(commands, repos.commits, budget) == {
        "commit": {first, base, target, middle, head}
    }

    fetch_files(commands, remote, base, head, repos.files, budget)
    assert len(host.calls) == 2
    for sha, name in ((base, "base"), (head, "head")):
        listing = commands.git(
            ["ls-tree", "-r", "-z", "--name-only", sha], budget, repo=repos.files, max_output=1000
        )
        assert listing == f"{name}.txt\0".encode()
        content = commands.git(
            ["cat-file", "blob", f"{sha}:{name}.txt"], budget, repo=repos.files, max_output=1000
        )
        assert content == f"{name}\n".encode()
    objects = _objects(commands, repos.files, budget)
    assert objects["commit"] == {base, head}
    assert len(objects["blob"]) == 2
    assert len(host.calls) == 2

    for repo in (repos.commits, repos.files):
        assert not (repo / "FETCH_HEAD").exists()
        refs = commands.git(["for-each-ref"], budget, repo=repo, max_output=1000)
        assert refs == b""


def test_what_git_is_asked(repos, commands, remote, budget, commit):
    base = commit("base", ref=MAIN)
    target, head = commit("target", base, ref=MAIN), commit("head", base)
    commands.started.clear()
    read_history(commands, remote, Revisions(head, target, "main"), repos.commits, budget)
    fetch_files(commands, remote, base, head, repos.files, budget)
    fetch = ["fetch", "--quiet", "--no-write-fetch-head", "--no-tags"]
    log = ["log", "-z", "--reverse", "--topo-order", "--format=%B"]
    assert commands.started == [
        ([*fetch, "--filter=tree:0", remote, target, head], repos.commits),
        (["merge-base", target, head], repos.commits),
        ([*log, f"{target}..{head}"], repos.commits),
        ([*fetch, "--depth=1", remote, base, head], repos.files),
    ]


def test_a_tag_is_not_fetched(host, repos, commands, remote, budget, commit):
    base = commit("base", ref=MAIN)
    head = commit("head", base)
    (host.repository(PROJECT) / "refs/tags").mkdir(parents=True, exist_ok=True)
    (host.repository(PROJECT) / "refs/tags/v1").write_text(f"{base}\n")
    read_history(commands, remote, Revisions(head, base, "main"), repos.commits, budget)
    fetch_files(commands, remote, base, head, repos.files, budget)
    for repo in (repos.commits, repos.files):
        assert commands.git(["tag"], budget, repo=repo, max_output=1000) == b""


def test_a_force_push_after_the_refs_were_read_changes_nothing(
    repos, commands, remote, budget, commit
):
    base = commit("base", ref=MAIN)
    target, head = commit("target", base, ref=MAIN), commit("head", base)
    revisions = read_revisions(commands, REF, budget)
    assert revisions == Revisions(head, target, "main")
    pushed = {commit("other", ref=MAIN), commit("pushed", base)}
    history = read_history(commands, remote, revisions, repos.commits, budget)
    assert history == History(base, "head")
    fetch_files(commands, remote, base, head, repos.files, budget)
    for repo in (repos.commits, repos.files):
        assert not _objects(commands, repo, budget)["commit"] & pushed


@pytest.mark.parametrize("code", [1, 255])
def test_a_failed_fetch_passes_through(host, repos, commands, remote, budget, commit, code):
    base = commit("base", ref=MAIN)
    host.exit_with(code)
    with pytest.raises(CommandError) as caught:
        read_history(commands, remote, Revisions(base, base, "main"), repos.commits, budget)
    assert caught.value.kind == "exit"
    with pytest.raises(CommandError) as caught:
        fetch_files(commands, remote, base, base, repos.files, budget)
    assert caught.value.kind == "exit"


# The merge base


def test_the_base_is_where_the_branch_began(commit, read):
    base = commit("base", ref=MAIN)
    head = commit("two", commit("one", base))
    target = commit("later", commit("moved", base, ref=MAIN), ref=MAIN)
    assert read(target, head).base == base


def test_the_base_follows_a_merge_of_the_target(commit, read):
    root = commit("root", ref=MAIN)
    merged = commit("merged", root, ref=MAIN)
    head = commit("last", commit("merge", commit("one", root), merged))
    target = commit("later", merged, ref=MAIN)
    assert read(target, head).base == merged


def test_after_merges_both_ways_the_base_is_the_first_answer_of_git(
    commands, repos, budget, commit, read
):
    root = commit("root", ref=MAIN)
    ours, theirs = commit("ours", root, ref=MAIN), commit("theirs", root)
    target = commit("target", ours, theirs, ref=MAIN)
    head = commit("head", theirs, ours)
    base = read(target, head).base

    def merge_base(*args: str) -> list[str]:
        output = commands.git(["merge-base", *args], budget, repo=repos.commits, max_output=1000)
        return output.decode().splitlines()

    assert sorted(merge_base("--all", target, head)) == sorted([ours, theirs])
    assert merge_base(target, head) == [base]
    assert merge_base(head, target) != [base]  # so the order counts here


def test_histories_that_share_no_commit_are_refused(commit, read):
    target, head = commit("target", ref=MAIN), commit("head")
    with pytest.raises(EvalwrightError) as caught:
        read(target, head)
    assert caught.value.code == ErrorCode.PREFLIGHT_FAILED
    assert caught.value.data == NO_MERGE_BASE


def test_another_failure_of_git_is_no_missing_base(repos, commands, budget, commit):
    commit("base", ref=MAIN)
    with pytest.raises(CommandError) as caught:
        gitlab_repos._merge_base(commands, "ab" * 20, "cd" * 20, repos.commits, budget)
    assert (caught.value.kind, caught.value.exit_code) == ("exit", 128)


# The messages


def test_messages_come_oldest_first_and_only_from_the_branch(commit, read):
    root = commit("root", ref=MAIN)
    merged = commit("merged", root, ref=MAIN)
    one = commit("one", root, message="One\n\nWith a body.\n\n\n")
    merge = commit("merge", one, merged, message="Merge main")
    head = commit("last", merge, message="\n  Last\r\n\r\n")
    target = commit("later", merged, ref=MAIN)
    assert read(target, head).messages == "One\n\nWith a body.\n\nMerge main\n\n\n  Last"


def test_a_head_that_the_target_has_brings_no_message(commit, read):
    head = commit("head", ref=MAIN)
    target = commit("target", head, ref=MAIN)
    assert read(target, head) == History(head, "")


def test_a_message_without_text_leaves_no_gap(commit, read):
    base = commit("base", ref=MAIN)
    empty = commit("one", commit("none", base, message=""))
    head = commit("two", commit("none-again", empty, message="\n\n"))
    assert read(base, head).messages == "one\n\ntwo"


def test_only_the_first_20000_characters_are_kept(commit, read):
    base = commit("base", ref=MAIN)
    first, second = "é" * 12_000, "ü" * 13_000
    head = commit("two", commit("one", base, message=first), message=second)
    messages = read(base, head).messages
    assert len(messages) == 20_000
    assert messages == (first + "\n\n" + second)[:20_000]


def test_a_byte_that_is_not_utf8_is_replaced(host, commit, read):
    base = commit("base", ref=MAIN)
    plain = commit("head", base, message="a ? fox")
    # `git commit-tree` would make UTF-8 of it.
    repo = host.repository(PROJECT)
    content = host._git(repo, "cat-file", "commit", plain).encode().replace(b"?", b"\xff")
    head = host._git(repo, "hash-object", "-t", "commit", "-w", "--stdin", stdin=content)
    host._git(repo, "update-ref", HEAD_REF, head)
    assert read(base, head).messages == "a \ufffd fox"


def test_a_failure_while_the_messages_are_read_passes_through(repos, commands, budget):
    with pytest.raises(CommandError) as caught:
        gitlab_repos._messages(commands, "ab" * 20, "cd" * 20, repos.commits, budget)
    assert (caught.value.kind, caught.value.exit_code) == ("exit", 128)


class Chunks(io.BytesIO):
    """A stream that gives at most ``size`` bytes at a time."""

    def __init__(self, data: bytes, size: int) -> None:
        super().__init__(data)
        self._size = size

    def read1(self, size: int = -1) -> bytes:
        return super().read1(self._size)


@pytest.mark.parametrize("size", [1, 2, 3, 5, 1000])
def test_how_the_output_is_cut_into_chunks_changes_nothing(size):
    output = "é\n\nü\r\n\r\n\0\n\0\nfox\n\0€".encode() + b"\xe2\x82\0"
    assert _join(Chunks(output, size)) == "é\n\nü\n\n\nfox\n\n€\ufffd"


def test_the_output_is_left_as_soon_as_there_is_enough():
    stream = Chunks(b"x" * 100_000, 1000)
    assert _join(stream) == "x" * 20_000
    assert stream.tell() == 20_000


@pytest.mark.parametrize("breaks", [19_998, 19_999, 20_000, 50_000])
def test_line_breaks_count_only_when_a_text_follows(breaks):
    message = b"a" + b"\n" * breaks
    assert _join(Chunks(message + b"\0b\0", 1000)) == "a\n\nb"
    expected = ("a" + "\n" * breaks + "b")[:20_000]
    assert _join(Chunks(message + b"b\0", 1000)) == expected
