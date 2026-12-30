"""``GitHubDriver`` with git itself, the stand-in for github.com and local bare repositories."""

import json
import random
from pathlib import Path

import pytest
from drivers.git_host import HttpsHost

from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Check, FetchResult
from evalwright.drivers.commands import CommandError, Commands
from evalwright.drivers.github import GitHubDriver, PullRequestRef, parse
from evalwright.drivers.gitlab_url import read_target

PROJECT = "fox-team/brown-fox"
URL = f"https://github.com/{PROJECT}/pull/7"
REF = PullRequestRef("fox-team", "brown-fox", 7, None)
MAIN = "refs/heads/main"
HEAD_REF = "refs/pull/7/head"

LOGIN_OK = Check(True, "source_login", "")
PROBE_OK = Check(True, "source_probe", "")
NOT_HANDLED = "use the URL of a pull request on github.com"
UNREADABLE = (
    "no public repository there: it may be private or misspelled, or github.com can't be reached"
)
NO_HEAD = "no such pull request"
NO_TARGET = "no such target branch: name it with ?target=<branch> in the URL"
NO_ANSWER = "github.com didn't answer in 20 s"
BAD_BRANCH = "the name of the target branch can't be used here"


@pytest.fixture
def host(tmp_path) -> HttpsHost:
    return HttpsHost(tmp_path / "host")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(1000)


@pytest.fixture
def commands(host) -> Commands:
    return Commands(host.environ, poll_s=0.01, transport="https")


@pytest.fixture
def driver(commands, clock) -> GitHubDriver:
    return GitHubDriver(commands, clock)


@pytest.fixture
def work(tmp_path) -> Path:
    path = tmp_path / "task/work"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def fetch(driver, work):
    """Fetch into ``work``. However it ends, no repository may be left."""

    def fetch(url: str = URL) -> FetchResult:
        try:
            return driver.fetch(url, work)
        finally:
            assert [entry.name for entry in work.parent.iterdir()] == ["work"]

    return fetch


@pytest.fixture
def refused(fetch, work):
    """Check that a fetch fails with exactly this check and hint, and leaves nothing."""

    def refused(check: str, hint: str, url: str = URL) -> None:
        with pytest.raises(EvalwrightError) as caught:
            fetch(url)
        assert caught.value.code == ErrorCode.PREFLIGHT_FAILED
        assert caught.value.data == {"check": check, "hint": hint}
        assert list(work.iterdir()) == []

    return refused


# The URL


def of(owner: str = "fox-team", repo: str = "brown-fox", number: str = "7") -> str:
    return f"https://github.com/{owner}/{repo}/pull/{number}"


def test_the_parts_of_a_ref():
    assert parse(URL) == REF
    assert REF.canonical == URL
    assert REF.remote == "https://github.com/fox-team/brown-fox.git"
    assert REF.head_ref == HEAD_REF


@pytest.mark.parametrize(
    "url",
    [
        f"{URL}/",
        f"{URL}/files",
        f"{URL}/files#diff-1",
        f"{URL}?",
        f"{URL}?diff=split#issuecomment-1",
        f"{URL}#?target=main",
        "https://GitHub.COM/Fox-Team/Brown-FOX/pull/7/files",
    ],
)
def test_every_spelling_has_one_canonical_url(url):
    assert parse(url) == REF
    assert parse(url).canonical == URL


def test_the_target_keeps_its_letter_case():
    ref = parse("https://GitHub.com/Fox-Team/brown-fox/pull/7/files?target=Release/1.2#x")
    assert ref == PullRequestRef("fox-team", "brown-fox", 7, "Release/1.2")
    assert ref.canonical == f"{URL}?target=Release/1.2"
    assert parse(ref.canonical) == ref


@pytest.mark.parametrize(
    "url",
    [
        *(of(owner=owner) for owner in ("a", "0", "a-", "a--b", "a" * 39)),
        *(of(repo=repo) for repo in ("a", "-", "_", "...", ".github", "x.git.", "xgit", "a" * 100)),
        *(of(number=number) for number in ("1", "10", "9" * 10)),
    ],
)
def test_what_the_grammar_allows_is_accepted(url):
    assert parse(url).canonical == url


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://github.com",
        "https://github.com/fox-team/brown-fox",
        URL.replace("https://", "http://"),
        URL.replace("https://", "HTTPS://"),
        URL.replace("https://", ""),
        *(
            URL.replace("github.com", host)
            for host in (
                *("github.com:443", "github.com:", "fox@github.com", "@github.com"),
                *("www.github.com", "github.com.", "githubxcom", "github.example.test"),
                *("g\u0131thub.com", "g\u0130thub.com"),  # without a dot, and a capital with one
            )
        ),
        *(
            of(owner=owner)
            for owner in ("", "a" * 40, "-fox", "fox_team", "fox.team", "fox/team", "f\u00f6x")
        ),
        *(
            of(repo=repo)
            for repo in (
                *("", ".", "..", ".git", "x.git", "x.GIT", "a" * 101, "a/b", "brown fox"),
                *("brown%2Dfox", "brown\\fox", "brown\nfox", "br\u00f6wn", "brown?fox"),
            )
        ),
        *(of(number=number) for number in ("", "0", "07", "-1", "7x", "1" * 11, "\u0667")),
        URL.replace("/pull/", "/issues/"),
        URL.replace("/pull/", "/pulls/"),
        URL.replace("/pull/", "/PULL/"),
        f" {URL}",
        f"{URL}\n",
        f"{URL}/files\n",
        f"{URL}/files ",
        f"{URL}?target=main\n",
        f"{URL}?target=",
        f"{URL}?target=a+b",
        f"{URL}?target={'a' * 201}",
        f"{URL}?target=main&target=main",
        f"{URL}?target=main&x=1&target=release/1.2",
    ],
    ids=ascii,
)
def test_any_other_url_is_refused(url):
    assert parse(url) is None


def test_a_changed_character_never_raises():
    rng = random.Random(474)
    url = f"{URL}/files?tab=x&target=release/1.2#note_12"
    odd = "\x00\n\r\t %\\+-./:?#&=@09azAZ\u00e9\u0661\u0131\u212a\u2028\ud800"
    accepted = 0
    for _ in range(5000):
        at = rng.randrange(len(url))
        ref = parse(url[:at] + rng.choice(odd) + url[at + 1 :])
        if ref is not None:
            accepted += 1
            assert parse(ref.canonical) == ref
    assert 0 < accepted < 5000


@pytest.mark.parametrize("rest", ["", "/files", "?x=1", "#?target=main", "/target=main"])
def test_without_a_target_there_is_none(rest):
    assert read_target(rest) is None


@pytest.mark.parametrize("rest", ["?target=fox!", "?target", "?target=main&target=fox"])
def test_a_wrong_target_or_two_raise_without_their_text(rest):
    with pytest.raises(ValueError) as caught:
        read_target(rest)
    assert "fox" not in str(caught.value)


# Without a command


def test_what_needs_no_command_starts_none(host, driver):
    assert driver.handles(f"{URL}/files") is True
    assert driver.handles(URL.replace("github.com", "github.example.test")) is False
    assert driver.canonical("https://GitHub.com/Fox-Team/Brown-Fox/pull/7/files") == URL
    assert driver.check_login("github.com") == driver.check_login("GitHub.com") == LOGIN_OK
    for name in ("www.github.com", "g\u0131thub.com", "github.example.test", "github.com\n", ""):
        check = driver.check_login(name)
        assert (check.ok, check.name, check.hint != "") == (False, "source_login", True)
    assert host.calls == []


def test_another_url_starts_nothing(host, driver, refused):
    url = URL.replace("/pull/", "/issues/")
    with pytest.raises(ValueError) as caught:
        driver.canonical(url)
    assert "fox" not in str(caught.value)
    assert driver.probe(url) == Check(False, "source_probe", NOT_HANDLED)
    assert driver.visibility(url) == "unknown"
    refused("fetch_source", NOT_HANDLED, url)
    assert host.calls == []


# Probe


@pytest.mark.parametrize("query", ["", "?target=main"])
def test_a_probe_asks_once_for_both_refs(host, driver, query):
    host.pull_request(PROJECT)
    assert driver.probe(URL + query) == PROBE_OK
    (call,) = host.calls
    target = MAIN if query else "HEAD"
    assert call.args[-5:] == ["ls-remote", "--symref", host.url(PROJECT), HEAD_REF, target]


def test_a_missing_repository_and_a_private_one_have_the_same_hint(host, driver):
    unreadable = Check(False, "source_probe", UNREADABLE)
    assert driver.probe(URL) == unreadable
    host.pull_request(PROJECT)
    host.exit_with(128)
    assert driver.probe(URL) == unreadable
    assert host.asks == ["ls-remote"] * 2  # not retried


def test_a_missing_head_or_target_has_the_same_hint_in_probe_and_fetch(host, driver, refused):
    host.pull_request(PROJECT)
    host.commit(PROJECT, {"a.txt": b"x\n"}, ref=f"refs/heads/{HEAD_REF[:-6]}8/head")  # a decoy
    for url, hint in ((of(number="8"), NO_HEAD), (f"{URL}?target=lazy-dog", NO_TARGET)):
        assert driver.probe(url) == Check(False, "source_probe", hint)
        refused("fetch_source", hint, url)


# Visibility


def test_a_repository_whose_branches_can_be_listed_is_public(host, driver):
    host.pull_request(PROJECT)
    assert driver.visibility(f"{URL}?target=lazy-dog") == "public"
    (call,) = host.calls
    assert call.args[-3:] == ["ls-remote", "--heads", host.url(PROJECT)]


@pytest.mark.parametrize("code", [1, 128])
def test_a_failure_proves_nothing(host, driver, code):
    assert driver.visibility(URL) == "unknown"
    host.pull_request(PROJECT)
    host.exit_with(code)
    assert driver.visibility(URL) == "unknown"
    assert host.asks == ["ls-remote"] * 2


# Limits


def test_a_git_that_waits_is_killed_after_20_s_in_a_probe(host, clock, driver, no_hang):
    host.wait()
    with host.once_up(lambda: clock.advance(20)):  # returns when git is dead
        assert driver.probe(URL) == Check(False, "source_probe", NO_ANSWER)
    assert len(host.calls) == 1


def test_a_git_that_waits_is_killed_after_5_s_in_visibility(host, clock, driver, no_hang):
    host.pull_request(PROJECT)
    host.wait()
    with host.once_up(lambda: clock.advance(5)):
        assert driver.visibility(URL) == "unknown"
    assert len(host.calls) == 1


def test_the_limits_of_a_probe_and_of_visibility(clock):
    seen = []

    class Limits:
        """``Commands`` that only look at their limits."""

        def git(self, args, budget, *, repo=None, max_output):
            seconds = 0
            while budget.exceeded() is None:
                clock.advance(1)
                seconds += 1
            seen.append((seconds, max_output))
            raise CommandError("output")

    driver = GitHubDriver(Limits(), clock)
    assert driver.probe(URL).hint == UNREADABLE
    assert driver.visibility(URL) == "unknown"
    assert seen == [(20, 1 << 20), (5, 16 << 20)]


# Fetch


@pytest.mark.parametrize("branch", [None, "release/1.2"])
def test_the_diff_is_that_of_git_in_the_source(host, fetch, work, branch):
    files = {"a.txt": b"one\n", "b.txt": b"one\n"}
    main = host.commit(PROJECT, files)
    target_ref = MAIN if branch is None else f"refs/heads/{branch}"
    old = files | {"b.txt": b"two\n"}
    base = host.commit(PROJECT, old, parents=(main,), ref=target_ref)
    new = files | {"b.txt": b"three\n"}
    head = host.commit(PROJECT, new, parents=(base,), ref=HEAD_REF, message="Say three")
    target = host.commit(PROJECT, old | {"later.txt": b"later\n"}, parents=(base,), ref=target_ref)
    repo = host.repository(PROJECT)
    assert head not in host._git(repo, "for-each-ref", "refs/heads")

    url = URL if branch is None else f"{URL}?target={branch}"
    result = fetch(url)
    expected = host._git(repo, "diff", f"{target}...{head}")
    assert result.diff.read_text(encoding="utf-8") == f"{expected}\n"
    assert json.loads(result.meta.read_text(encoding="utf-8")) == {
        "schema": "meta.v1",
        "source": url,
        "title": "",
        "body": "Say three",
        "base": branch or "main",
        "head": head,
        "changed": ["b.txt"],
    }
    assert {path.name: path.read_bytes() for path in (work / "files").iterdir()} == new
    assert host.asks == ["ls-remote", "fetch", "fetch"]


def test_after_a_merge_commit_there_is_no_change(host, fetch, work):
    head, target = host.pull_request(PROJECT)
    host.commit(PROJECT, {"a.txt": b"two\n"}, parents=(target, head))
    with pytest.raises(EvalwrightError) as caught:
        fetch()
    assert caught.value.data == {
        "check": "diff_empty",
        "hint": "nothing changes against the target branch: "
        "name another one with ?target=<branch> in the URL",
    }
    assert list(work.iterdir()) == []


@pytest.mark.parametrize("first", [1, 2, 3])
def test_a_git_that_fails_in_a_fetch_has_the_hint_of_the_probe(host, refused, first):
    host.pull_request(PROJECT)
    host.exit_with(128, first)
    refused("fetch_source", UNREADABLE)
    assert len(host.asks) == first  # not retried


def test_a_fetch_that_takes_too_long_says_so(host, clock, refused, no_hang):
    host.pull_request(PROJECT)
    host.wait(2)
    with host.once_up(lambda: clock.advance(300)):
        refused("fetch_timeout", "the fetch took over 300 s: try again")


def test_a_default_branch_with_an_unusable_name_is_refused(host, refused):
    _, target = host.pull_request(PROJECT)
    name = "trunk\u202eknurt"
    repo = host.repository(PROJECT)
    (repo / "packed-refs").write_bytes(f"{target} refs/heads/{name}\n".encode())
    (repo / "HEAD").write_bytes(f"ref: refs/heads/{name}\n".encode())
    refused("fetch_source", BAD_BRANCH)


def test_over_250_000_files_are_refused(host, refused):
    """500 times the same folder of 500 files, and one file more."""
    repo = host.repository(PROJECT)
    blob = host._git(repo, "hash-object", "-w", "--stdin", stdin=b"x\n")

    def tree(*lines: str) -> str:
        return host._git(repo, "mktree", stdin="".join(f"{line}\n" for line in lines).encode())

    folder = tree(*(f"100644 blob {blob}\t{n:03}" for n in range(500)))
    folders = [f"040000 tree {folder}\t{n:03}" for n in range(500)]
    base = host._git(repo, "commit-tree", tree(*folders), "-m", "Many")
    more = tree(*folders, f"100644 blob {blob}\tmore")
    head = host._git(repo, "commit-tree", more, "-p", base, "-m", "One more")
    host._git(repo, "update-ref", MAIN, base)
    host._git(repo, "update-ref", HEAD_REF, head)
    refused("snapshot_too_large", "the repository has over 250,000 files or 1 GiB")
