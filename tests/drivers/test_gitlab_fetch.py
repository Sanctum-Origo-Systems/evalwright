"""``GitLabDriver.fetch`` with git itself, the stand-in for ``ssh`` and local bare repositories."""

import json
import os
import random
import shutil
import subprocess
import traceback
from collections.abc import Callable
from pathlib import Path

import pytest
from drivers.git_host import GIT_HOST, HOST, GitHost

from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.patch import parse_patch
from evalwright.core.types import FetchResult
from evalwright.drivers.commands import Budget, Commands
from evalwright.drivers.gitlab import GitLabDriver

PROJECT = "fox-team/brown-fox"
URL = f"https://{HOST}/{PROJECT}/-/merge_requests/7"
MAIN = "refs/heads/main"
HEAD_REF = "refs/merge-requests/7/head"
MARKER = "the-lazy-dog-said-this"
FILE, LINK, SUBMODULE = "100644", "120000", "160000"

UNREADABLE = (
    "fetch_source",
    f"git couldn't read the merge request: check your login with: ssh -T git@{HOST}"
    "; if git uses another host name there, set it in ~/.ssh/config",
)
TIMEOUT = ("fetch_timeout", "the fetch took over 300 s: try again")
TOO_LARGE = ("fetch_too_large", "the repository is over 1 GiB")
TOO_MUCH_MEMORY = ("fetch_too_large", "git needs too much memory for this repository")
NO_HEAD = (
    "fetch_source",
    "no such merge request, or it was closed or merged over 14 days ago",
)
NO_TARGET = ("fetch_source", "no such target branch: name it with ?target=<branch> in the URL")
BAD_BRANCH = ("fetch_source", "the name of the target branch can't be used here")
NOT_HANDLED = (
    "fetch_source",
    "use the URL of a merge request on a host in drivers.gitlab.hosts",
)
EMPTY = (
    "diff_empty",
    "nothing changes against the target branch: name another one with ?target=<branch> in the URL",
)
NO_MERGE_BASE = (
    "no_merge_base",
    "no shared commit with the target branch: name the right one with ?target=<branch> in the URL",
)

type Files = dict[str, bytes | tuple[str, bytes]]  # content, or mode and content


class WatchedCommands(Commands):
    """Notes what git is asked, and calls ``before_fetch`` once, before the first fetch."""

    def __init__(self, environ) -> None:
        super().__init__(environ, poll_s=0.01)
        self.started: list[str] = []
        self.budgets: list[Budget] = []
        self.before_fetch: Callable[[], object] = lambda: None
        self.listing: bytes | None = None  # what ls-remote answers instead of asking the host

    def git(self, args, budget, *, repo=None, max_output):
        if args[0] == "fetch" and "fetch" not in self.started:
            self.before_fetch()
        self.started.append(args[0])
        self.budgets.append(budget)
        if args[0] == "ls-remote" and self.listing is not None:
            return self.listing
        return super().git(args, budget, repo=repo, max_output=max_output)

    def git_stream(self, args, budget, *, repo=None, stdin=None):
        self.started.append(args[0])
        self.budgets.append(budget)
        return super().git_stream(args, budget, repo=repo, stdin=stdin)


@pytest.fixture
def host(tmp_path) -> GitHost:
    host = GitHost(tmp_path / "host")
    _open_project(host, PROJECT)
    return host


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(1000)


@pytest.fixture
def commands(host) -> WatchedCommands:
    return WatchedCommands(host.environ)


@pytest.fixture
def driver(commands, clock) -> GitLabDriver:
    return GitLabDriver([HOST], commands, clock)


@pytest.fixture
def work(tmp_path) -> Path:
    path = tmp_path / "task/work"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def processes(monkeypatch) -> list[subprocess.Popen]:
    """Every process that ``Commands`` starts."""
    started: list[subprocess.Popen] = []
    real_popen = subprocess.Popen

    class Popen(real_popen):
        def __init__(self, argv, **options):
            super().__init__(argv, **options)
            if options.get("process_group") == 0:  # the helper's own git has no group
                started.append(self)

    monkeypatch.setattr(subprocess, "Popen", Popen)
    return started


@pytest.fixture
def fetch(driver, work, processes):
    """Fetch into ``work``. However it ends, no repository and no process may be left."""

    def fetch(url: str = URL) -> FetchResult:
        try:
            return driver.fetch(url, work)
        finally:
            assert [entry.name for entry in work.parent.iterdir()] == ["work"]
            assert all(process.returncode is not None for process in processes)

    return fetch


@pytest.fixture
def refused(fetch):
    """Check that a fetch fails with exactly this check and hint."""

    def refused(refusal: tuple[str, str], url: str = URL) -> None:
        with pytest.raises(EvalwrightError) as caught:
            fetch(url)
        assert caught.value.code == ErrorCode.PREFLIGHT_FAILED
        assert caught.value.data == {"check": refusal[0], "hint": refusal[1]}

    return refused


def _open_project(host: GitHost, project: str) -> None:
    """Let the project serve commits by SHA and without their files, as GitLab does."""
    with open(host.repository(project) / "config", "a", encoding="ascii") as config:
        config.write("[uploadpack]\n\tallowFilter = true\n\tallowAnySHA1InWant = true\n")


def _commit(host: GitHost, files: Files, *parents: str, ref: str = HEAD_REF) -> str:
    """Commit exactly ``files``, by path. A submodule's content is its commit."""
    repo = host.repository(PROJECT)
    lines = []
    for path, file in files.items():
        mode, content = file if isinstance(file, tuple) else (FILE, file)
        if mode == SUBMODULE:
            sha = content.decode()
        else:
            sha = host._git(repo, "hash-object", "-w", "--stdin", stdin=content)
        lines.append(f"{mode} {sha}\t{path}\0")
    host._git(repo, "read-tree", "--empty")
    host._git(repo, "update-index", "--add", "-z", "--index-info", stdin="".join(lines).encode())
    tree = host._git(repo, "write-tree")
    onto = [arg for parent in parents for arg in ("-p", parent)]
    commit = host._git(repo, "commit-tree", tree, *onto, "-m", "Change files")
    host._git(repo, "update-ref", ref, commit)
    return commit


def _merge_request(host: GitHost) -> tuple[str, str]:
    """A merge request whose head is on no branch, as with a fork. Returns head and target."""
    target = host.commit(PROJECT, {"a.txt": b"one\n"})
    head = host.commit(PROJECT, {"a.txt": b"two\n"}, parents=(target,), ref=HEAD_REF)
    return head, target


def _set_default(host: GitHost, name: str, sha: str) -> None:
    """Make ``name`` the default branch. Packed, because no file system has to take the name."""
    repo = host.repository(PROJECT)
    (repo / "packed-refs").write_bytes(f"{sha} refs/heads/{name}\n".encode())
    (repo / "HEAD").write_bytes(f"ref: refs/heads/{name}\n".encode())


def _meta(work: Path) -> dict[str, object]:
    return json.loads((work / "meta.json").read_text(encoding="utf-8"))


def _contents(folder: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }


def _assert_agreement(work: Path) -> None:
    """``diff.patch``, ``changed`` and ``files/`` tell the same."""
    files = _contents(work / "files")
    patch = parse_patch((work / "diff.patch").read_bytes())
    assert patch
    assert _meta(work)["changed"] == sorted(file.new_path for file in patch if file.new_path)
    for file in patch:
        if file.old_path != file.new_path and file.old_path is not None:
            assert file.old_path not in files
        if file.new_path is not None:
            lines = files[file.new_path].split(b"\n")
            assert file.new_lines == {n: lines[n - 1] for n in file.new_lines}


# What is written


@pytest.mark.parametrize("binary", [False, True])
def test_patch_list_and_files_agree(host, fetch, work, tmp_path, binary):
    lines = b"".join(b"line %d\n" % n for n in range(20))
    old = {
        "docs/gone.txt": b"no longer\n",
        "same.txt": b"same\n",
        "src/altered.txt": lines,
        "src/old name.txt": lines + b"old\n",
    }
    new = {
        "same.txt": b"same\n",
        "src/altered.txt": lines.replace(b"line 9\n", b"line nine\nand more\n"),
        "src/deep/added.txt": b"new, without a line break",
        "src/new n\u00e4me.txt": lines + b"new\n",
    }
    if binary:
        old["picture.bin"], new["picture.bin"] = b"\0one", b"\0two"
    base = _commit(host, old, ref=MAIN)
    _commit(host, new, base)

    result = fetch()
    assert result == FetchResult(work / "meta.json", work / "diff.patch", work / "files")
    assert _contents(result.files) == new
    assert _meta(work)["changed"] == sorted(new.keys() - {"same.txt"})
    _assert_agreement(work)
    shown = {(file.old_path, file.new_path) for file in parse_patch(result.diff.read_bytes())}
    assert {
        ("docs/gone.txt", None),
        (None, "src/deep/added.txt"),
        ("src/old name.txt", "src/new n\u00e4me.txt"),
    } < shown
    if binary:
        return  # the patch doesn't have its content
    copy = tmp_path / "copy"
    shutil.copytree(result.files, copy)
    for options in (["--check"], []):
        subprocess.run(
            ["git", "apply", "-R", *options, result.diff],
            cwd=copy,
            env={
                "PATH": host.environ["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CEILING_DIRECTORIES": str(tmp_path),
            },
            check=True,
        )
    assert _contents(copy) == old


@pytest.mark.parametrize("moved_on", [False, True])
@pytest.mark.parametrize("branch", [None, "release/1.2"])
def test_the_files_are_those_of_git_diff_in_the_source(host, fetch, work, branch, moved_on):
    first = {"a.txt": b"one\n", "b.txt": b"one\n", "c.txt": b"one\n"}
    main = host.commit(PROJECT, first)
    target_ref = MAIN if branch is None else f"refs/heads/{branch}"
    base = target = host.commit(
        PROJECT, first | {"b.txt": b"two\n"}, parents=(main,), ref=target_ref
    )
    head = host.commit(
        PROJECT, {"b.txt": b"three\n", "c.txt": b"one\n"}, parents=(base,), ref=HEAD_REF
    )
    if moved_on:
        later = first | {"later.txt": b"later\n"}
        target = host.commit(PROJECT, later, parents=(base,), ref=target_ref)
    assert head not in host._git(host.repository(PROJECT), "for-each-ref", "refs/heads")

    url = URL if branch is None else f"{URL}?target={branch}"
    fetch(url)
    meta = _meta(work)
    assert (meta["source"], meta["base"], meta["head"]) == (url, branch or "main", head)
    expected = host._git(host.repository(PROJECT), "diff", "--find-renames", f"{target}...{head}")
    assert (work / "diff.patch").read_text(encoding="utf-8") == f"{expected}\n"
    assert meta["changed"] == ["b.txt"]
    assert _contents(work / "files") == {"b.txt": b"three\n", "c.txt": b"one\n"}
    _assert_agreement(work)


def test_what_meta_json_holds(host, fetch, work):
    base = host.commit(PROJECT, {"a.txt": b"one\n"})
    head = base
    for message in ("Gr\u00fc\u00dfe", "Two\n"):
        files = {"a.txt": message.encode()}
        head = host.commit(PROJECT, files, parents=(head,), ref=HEAD_REF, message=message)
    fetch(f"{URL.replace(HOST, HOST.upper())}/diffs?tab=notes#note_1")
    content = (work / "meta.json").read_bytes()
    assert json.loads(content) == {
        "schema": "meta.v1",
        "source": URL,
        "title": "",
        "body": "Gr\u00fc\u00dfe\n\nTwo",
        "base": "main",
        "head": head,
        "changed": ["a.txt"],
    }
    assert "Gr\u00fc\u00dfe".encode() in content
    assert content.endswith(b"}\n")


def test_a_token_in_a_message_is_written_as_it_is(host, fetch, work):
    token = "glpat-" + "ab" * 10
    base = host.commit(PROJECT, {"a.txt": b"one\n"})
    message = f"Use {token}"
    host.commit(PROJECT, {"a.txt": b"2\n"}, parents=(base,), ref=HEAD_REF, message=message)
    fetch()
    assert _meta(work)["body"] == message


def test_only_the_owner_can_read_the_files(host, fetch):
    _merge_request(host)
    previous = os.umask(0)
    try:
        result = fetch()
    finally:
        os.umask(previous)
    assert [path.stat().st_mode & 0o777 for path in (result.meta, result.diff)] == [0o600] * 2


def test_no_entry_is_a_link_or_a_repository(host, fetch, work):
    base = _commit(host, {"a.txt": b"one\n"}, ref=MAIN)
    files: Files = {
        "a.txt": b"two\n",
        "folder/link": (LINK, b"../a.txt"),
        "library": (SUBMODULE, base.encode()),
    }
    _commit(host, files, base)
    fetch()
    entries = list(work.rglob("*"))
    assert work / "files/library" in entries
    assert not any(entry.is_symlink() or entry.name.lower() == ".git" for entry in entries)
    assert (work / "files/folder/link").read_bytes() == b"../a.txt"


# One revision


def test_a_push_after_the_listing_changes_nothing(host, commands, fetch, work):
    head, target = _merge_request(host)
    pushed = []

    def push():
        for ref in (HEAD_REF, MAIN):
            sha = host.commit(PROJECT, {"a.txt": b"new\n"}, parents=(target,), ref=ref)
            pushed.append(sha)

    commands.before_fetch = push
    fetch()
    assert pushed and head not in pushed
    assert _meta(work)["head"] == head
    assert b"+two\n" in (work / "diff.patch").read_bytes()
    assert _contents(work / "files") == {"a.txt": b"two\n"}
    _assert_agreement(work)


def test_the_host_is_asked_three_times(host, commands, fetch):
    _merge_request(host)
    fetch()
    assert len(host.calls) == 3
    assert [name for name in commands.started if name in ("ls-remote", "fetch")] == [
        *("ls-remote", "fetch", "fetch")
    ]


# What is refused


@pytest.mark.parametrize(
    "url", ["", URL.replace(HOST, "unlisted.example.test"), f"{URL}?target=a+b"]
)
def test_another_url_starts_and_writes_nothing(refused, commands, work, url):
    refused(NOT_HANDLED, url)
    assert commands.started == []
    assert list(work.iterdir()) == []


def test_after_a_merge_commit_there_is_no_change(host, refused):
    head, target = _merge_request(host)
    host.commit(PROJECT, {"a.txt": b"two\n"}, parents=(target, head), ref=MAIN)
    refused(EMPTY)


def test_a_refusal_of_a_part_passes_through(host, refused):
    host.commit(PROJECT, {"a.txt": b"one\n"})
    host.commit(PROJECT, {"a.txt": b"two\n"}, ref=HEAD_REF)
    refused(NO_MERGE_BASE)


def test_the_time_limit_ends_it(host, clock, refused, no_hang):
    _merge_request(host)
    host.start_child()
    host.wait()
    with host.once_up(lambda: clock.advance(300)):  # returns when the child is dead too
        refused(TIMEOUT)
    assert len(host.calls) == 1


def test_the_size_limit_ends_it(host, refused, work, monkeypatch):
    base = host.commit(PROJECT, {"a.txt": b"one\n"})
    noise = random.Random(1).randbytes(1_000_000)  # can't be compressed
    host.commit(PROJECT, {"a.bin": noise}, parents=(base,), ref=HEAD_REF)
    monkeypatch.setattr("evalwright.drivers.gitlab._MAX_SCRATCH", 500_000)
    refused(TOO_LARGE)
    assert len(host.calls) == 3
    assert list(work.iterdir()) == []


def test_the_memory_limit_ends_it(host, refused, monkeypatch, no_hang):
    _merge_request(host)
    host.wait()
    monkeypatch.setattr(
        "evalwright.drivers.commands._group_memory", lambda pgid, env: (3 << 30) + 1
    )
    refused(TOO_MUCH_MEMORY)


def test_all_commands_share_300_seconds_and_one_gibibyte(host, clock, commands, fetch, work):
    _merge_request(host)
    fetch()
    diff = "-c"  # it comes with a setting of its own
    assert set(commands.started) == {
        *("init", "ls-remote", "fetch", "merge-base", "log", diff, "ls-tree", "cat-file")
    }
    (budget,) = set(commands.budgets)
    clock.advance(299)
    assert budget.exceeded() is None
    folder = work.parent / "source.git"
    folder.mkdir()
    with open(folder / "pack", "wb") as pack:  # takes no space on the disk
        pack.truncate(1 << 30)
        assert budget.exceeded() is None
        pack.truncate((1 << 30) + 1)
        assert budget.exceeded() == "folder"
    clock.advance(1)
    assert budget.exceeded() == "timeout"


@pytest.mark.parametrize("code", [1, 255])
def test_a_failure_of_ssh_says_how_to_check_the_login(host, refused, code):
    _merge_request(host)
    host.exit_with(code)
    refused(UNREADABLE)
    assert len(host.calls) == 1  # nothing is retried


def test_a_website_that_does_not_serve_git_can_not_be_read(host, refused, work):
    _merge_request(host)
    host.serve_as(GIT_HOST)
    refused(UNREADABLE)
    assert [call.host for call in host.calls] == [HOST]  # no retry, and no other name
    assert list(work.iterdir()) == []


def test_a_listing_that_is_too_long_can_not_be_read(host, refused, monkeypatch):
    _merge_request(host)
    monkeypatch.setattr("evalwright.drivers.gitlab._MAX_LISTING", 50)
    refused(UNREADABLE)


def test_commands_that_are_closed_read_nothing(refused, commands):
    commands.close()
    refused(UNREADABLE)


def test_without_git_nothing_can_be_read(clock, work):
    driver = GitLabDriver([HOST], Commands({"PATH": "/nonexistent"}), clock)
    with pytest.raises(EvalwrightError) as caught:
        driver.fetch(URL, work)
    assert caught.value.data == dict(zip(("check", "hint"), UNREADABLE, strict=True))
    assert [entry.name for entry in work.parent.iterdir()] == ["work"]


def test_a_missing_head_or_target_has_the_hint_of_the_probe(host, driver, refused):
    _merge_request(host)
    for url, refusal in (
        (URL.replace("/7", "/8"), NO_HEAD),
        (f"{URL}?target=lazy-dog", NO_TARGET),
    ):
        refused(refusal, url)
        assert driver.probe(url).hint == refusal[1]


@pytest.mark.parametrize("name", ["files", "diff.patch", "meta.json"])
def test_what_is_already_there_is_never_written_to(host, fetch, work, tmp_path, name):
    _merge_request(host)
    outside = tmp_path / "outside"
    (work / name).symlink_to(outside)
    with pytest.raises(FileExistsError):
        fetch()
    assert not outside.exists()
    assert name == "meta.json" or not (work / "meta.json").exists()


# The name of the target branch


@pytest.mark.parametrize(
    "name",
    [
        "\u00e9" * 63 + "/" + "\u00e9" * 64,  # 255 bytes
        "a\u00a0\u200d\u2010\u2029\u202f\u2065\u206a",  # the neighbors of what is refused
    ],
)
def test_a_default_branch_may_have_other_letters(host, fetch, work, name):
    _, target = _merge_request(host)
    _set_default(host, name, target)
    fetch()
    assert _meta(work)["base"] == name


@pytest.mark.parametrize(
    "name",
    ["\u00e9" * 63 + "/" + "\u00e9" * 64 + "a", "trunk\u202eknurt", "trunk\u009b2J"],
    ids=["256 bytes", "U+202E", "U+009B"],
)
def test_a_default_branch_with_an_unusable_name_is_refused(host, refused, work, name):
    _, target = _merge_request(host)
    _set_default(host, name, target)
    refused(BAD_BRANCH)
    assert len(host.calls) == 1
    assert list(work.iterdir()) == []


def test_no_name_with_a_hidden_character_is_used(refused, commands, work):
    # git lets a server name no such branch in every case, so the listing is made up.
    controls = [*range(0x20), *range(0x7F, 0xA0)]
    controls.remove(0x0A)  # it ends the line of the listing
    marks = [0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)]
    names = [f"tr{chr(code)}unk".encode() for code in controls + marks]
    for name in [*names, b"tr\xfcnk"]:  # the last isn't UTF-8
        lines = [b"ref: refs/heads/" + name + b"\tHEAD", b"ab" * 20 + b"\tHEAD"]
        lines.append(b"cd" * 20 + b"\t" + HEAD_REF.encode())
        commands.listing = b"\n".join(lines) + b"\n"
        refused(BAD_BRANCH)
    assert "fetch" not in commands.started
    assert list(work.iterdir()) == []


# Nothing of the source gets out


def _change_nothing(host, project, base):
    host.commit(project, {f"{MARKER}.txt": b"one\n"}, parents=(base,), ref=HEAD_REF)


def _share_no_commit(host, project, base):
    host.commit(project, {f"{MARKER}.txt": b"two\n"}, ref=HEAD_REF)


def _name_a_file_badly(host, project, base):
    files = {f'"{MARKER}\\377"': b"two\n"}  # as git quotes a name that isn't UTF-8
    host.commit(project, files, parents=(base,), ref=HEAD_REF)


def _name_a_file_at_length(host, project, base):
    host.commit(project, {MARKER * 20: b"two\n"}, parents=(base,), ref=HEAD_REF)


def _hold_a_repository(host, project, base):
    files = {name: MARKER.encode() for name in ("HEAD", "objects", "refs", MARKER)}
    host.commit(project, files, parents=(base,), ref=HEAD_REF)


def _name_the_branch_badly(host, project, base):
    repo = host.repository(project)
    (repo / "packed-refs").write_bytes(f"{base} refs/heads/{MARKER}\u202e\n".encode())
    (repo / "HEAD").write_bytes(f"ref: refs/heads/{MARKER}\u202e\n".encode())


@pytest.mark.parametrize(
    ("arrange", "query", "check"),
    [
        (None, "", None),
        (None, f"?target={MARKER}-2", "fetch_source"),
        (lambda host, project, base: host.exit_with(255), "", "fetch_source"),
        (_name_the_branch_badly, "", "fetch_source"),
        (_change_nothing, "", "diff_empty"),
        (_share_no_commit, "", "no_merge_base"),
        (_name_a_file_badly, "", "snapshot_unsafe"),
        (_hold_a_repository, "", "snapshot_unsafe"),
        (_name_a_file_at_length, "", "OSError"),
    ],
)
def test_no_error_and_no_output_holds_what_comes_from_the_source(
    host, fetch, work, capfd, caplog, arrange, query, check
):
    project = f"fox-team/{MARKER}"
    _open_project(host, project)
    host.print_to_stderr(f"{MARKER}\n")
    base = host.commit(project, {f"{MARKER}.txt": b"one\n"}, ref=f"refs/heads/{MARKER}")
    (host.repository(project) / "HEAD").write_text(f"ref: refs/heads/{MARKER}\n")
    files = {f"{MARKER}.txt": f"{MARKER}\n".encode()}
    host.commit(project, files, parents=(base,), ref=HEAD_REF, message=MARKER)
    if arrange is not None:
        arrange(host, project, base)

    try:
        fetch(URL.replace(PROJECT, project) + query)
    except EvalwrightError as error:
        texts = [str(error), repr(error), str(error.data), *traceback.format_exception(error)]
        assert error.data["check"] == check
    except OSError as error:
        texts = [str(error), repr(error), *traceback.format_exception(error)]
        assert check == "OSError"
    else:
        texts = []
        assert check is None
        assert MARKER in (work / "meta.json").read_text(encoding="utf-8")
    assert MARKER not in "".join([*texts, *capfd.readouterr(), caplog.text])
