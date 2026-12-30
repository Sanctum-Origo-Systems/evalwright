"""``GitLabDriver`` with git itself, the stand-in for ``ssh`` and local bare repositories."""

import subprocess

import pytest
from drivers.git_host import GIT_HOST, HOST, GitHost

from evalwright.core.clock import FakeClock
from evalwright.core.types import Check
from evalwright.drivers.commands import Budget, Commands
from evalwright.drivers.gitlab import GitLabDriver, MissingRef, Revisions, read_revisions
from evalwright.drivers.gitlab_url import MergeRequestRef

PROJECT = "fox-team/brown-fox"
URL = f"https://{HOST}/{PROJECT}/-/merge_requests/7"
HEAD_REF = "refs/merge-requests/7/head"
REF = MergeRequestRef(HOST, PROJECT, 7, None)
TO_MAIN = MergeRequestRef(HOST, PROJECT, 7, "main")
MARKER = "the-lazy-dog-said-this"

LOGIN_OK = Check(True, "source_login", "")
PROBE_OK = Check(True, "source_probe", "")
SIGN_IN = Check(
    False, "source_login", f"sign in to {HOST} again, then check with: ssh -T git@{HOST}"
)
NOT_LISTED = Check(False, "source_login", "add the host to drivers.gitlab.hosts")
NOT_HANDLED = Check(
    False, "source_probe", "use the URL of a merge request on a host in drivers.gitlab.hosts"
)
UNREADABLE = Check(
    False, "source_probe", "the project can't be read: check the URL, and your access with git"
)
NO_ANSWER = Check(False, "source_probe", "the host didn't answer in 30 s")
NO_HEAD = Check(
    False, "source_probe", "no such merge request, or it was closed or merged over 14 days ago"
)
NO_TARGET = Check(
    False, "source_probe", "no such target branch: name it with ?target=<branch> in the URL"
)

SHA = "ab" * 20
OTHER_SHA = "cd" * 20


@pytest.fixture
def host(tmp_path) -> GitHost:
    return GitHost(tmp_path / "host")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(1000)


@pytest.fixture
def budget(clock) -> Budget:
    return Budget(clock, 30)


@pytest.fixture
def commands(host) -> Commands:
    return Commands(host.environ, poll_s=0.01)


@pytest.fixture
def driver(commands, clock) -> GitLabDriver:
    return GitLabDriver(["other.example.test", "GitLab.Example.Test"], commands, clock)


@pytest.fixture
def started(monkeypatch) -> list[list[str]]:
    """The arguments of every process that ``Commands`` starts."""
    arguments: list[list[str]] = []
    real_popen = subprocess.Popen

    class Popen(real_popen):
        def __init__(self, argv, **options):
            if options.get("process_group") == 0:  # the helper's own git has no group
                arguments.append(argv)
            super().__init__(argv, **options)

    monkeypatch.setattr(subprocess, "Popen", Popen)
    return arguments


def _merge_request(host: GitHost) -> tuple[str, str]:
    """A merge request whose head is on no branch, as with a fork. Returns head and target."""
    target = host.commit(PROJECT, {"a.txt": b"one\n"})
    head = host.commit(PROJECT, {"a.txt": b"two\n"}, parents=(target,), ref=HEAD_REF)
    return head, target


def _set_default(host: GitHost, name: bytes) -> None:
    (host.repository(PROJECT) / "HEAD").write_bytes(b"ref: " + name + b"\n")


# The stand-in itself


@pytest.mark.parametrize(("served", "other"), [(HOST, GIT_HOST), (GIT_HOST, HOST)])
def test_the_stand_in_answers_for_one_host_only(host, served, other):
    if served != HOST:
        host.serve_as(served)
    done = [
        subprocess.run(
            [host.bin / "ssh", "-T", f"git@{name}"], env=host.environ, stderr=subprocess.PIPE
        )
        for name in (served, other)
    ]
    timed_out = f"ssh: connect to host {other} port 22: Connection timed out\n"
    assert [(ssh.returncode, ssh.stderr) for ssh in done] == [(0, b""), (255, timed_out.encode())]
    assert [call.host for call in host.calls] == [served, other]


# Without a command


def test_what_needs_no_command_starts_none(host, driver, started):
    assert driver.handles(f"{URL}/diffs") is True
    assert driver.handles(URL.replace(HOST, "unlisted.example.test")) is False
    assert driver.canonical(f"{URL}/diffs?tab=notes&target=main#note_1") == f"{URL}?target=main"
    assert driver.canonical(URL.replace(HOST, HOST.upper())) == URL
    assert driver.visibility(URL) == "unknown"
    assert driver.visibility("https://unlisted.example.test/") == "unknown"
    assert started == []


def test_canonical_of_another_url_raises_without_the_url(driver):
    with pytest.raises(ValueError) as caught:
        driver.canonical(f"https://unlisted.example.test/{PROJECT}/-/merge_requests/7")
    assert "unlisted" not in str(caught.value)
    assert PROJECT not in str(caught.value)


# Login


@pytest.mark.parametrize("name", [HOST, HOST.upper()])
def test_a_login_passes(host, driver, name):
    assert driver.check_login(name) == LOGIN_OK
    (call,) = host.calls
    assert call.args[-2:] == ["-T", f"git@{HOST}"]


def test_a_refused_shell_is_still_a_login(host, driver):
    host.exit_with(1)
    assert driver.check_login(HOST) == LOGIN_OK


@pytest.mark.parametrize("name", [HOST, HOST.upper()])
def test_a_failed_login_says_how_to_sign_in(host, driver, name):
    host.exit_with(255)
    assert driver.check_login(name) == SIGN_IN
    assert len(host.calls) == 1


def test_a_login_that_takes_too_long_says_how_to_sign_in(host, clock, driver, no_hang):
    host.wait()
    with host.once_up(lambda: clock.advance(30)):
        assert driver.check_login(HOST) == SIGN_IN


@pytest.mark.parametrize("name", ["unlisted.example.test", f"sub.{HOST}", f"{HOST}\n", ""])
def test_a_host_that_is_not_listed_fails_without_a_command(driver, started, name):
    assert driver.check_login(name) == NOT_LISTED
    assert started == []


def test_a_host_is_listed_only_as_a_plain_ascii_name(commands, clock, started):
    kelvin = "\u212aite.example.test"  # lower() makes its first letter a plain "k"
    assert GitLabDriver(["kite.example.test"], commands, clock).check_login(kelvin) == NOT_LISTED
    for entry in [kelvin, f"{HOST}\nfox", f"fox@{HOST}", ""]:
        driver = GitLabDriver([entry], commands, clock)
        assert driver.check_login(entry.lower()) == NOT_LISTED
    assert started == []


# Probe


@pytest.mark.parametrize("query", ["", "?target=main", "?target=release/1.2"])
def test_a_probe_passes_when_head_and_target_exist(host, driver, query):
    _merge_request(host)  # its head is on no branch
    host.commit(PROJECT, {"a.txt": b"old\n"}, ref="refs/heads/release/1.2")
    assert driver.probe(URL + query) == PROBE_OK
    assert len(host.calls) == 1


def test_a_probe_passes_when_the_head_is_on_a_branch(host, driver):
    head, _ = _merge_request(host)
    host.commit(PROJECT, {"a.txt": b"two\n"}, parents=(head,), ref="refs/heads/feature")
    host.commit(PROJECT, {"a.txt": b"two\n"}, parents=(head,), ref=HEAD_REF)
    assert driver.probe(URL) == PROBE_OK


@pytest.mark.parametrize(
    "url", ["", PROJECT, URL.replace(HOST, "unlisted.example.test"), f"{URL}?target=a+b"]
)
def test_a_probe_of_another_url_fails_without_a_command(driver, started, url):
    assert driver.probe(url) == NOT_HANDLED
    assert started == []


def test_a_probe_of_a_project_that_does_not_exist_fails(host, driver):
    assert driver.probe(URL) == UNREADABLE
    assert len(host.calls) == 1


def test_a_probe_without_access_fails(host, driver):
    _merge_request(host)
    host.exit_with(255)
    assert driver.probe(URL) == UNREADABLE
    assert len(host.calls) == 1


def test_a_probe_that_takes_too_long_fails(host, clock, driver, no_hang):
    host.wait()
    with host.once_up(lambda: clock.advance(30)):
        assert driver.probe(URL) == NO_ANSWER


@pytest.mark.parametrize("query", ["", "?target=main"])
def test_a_probe_without_the_head_fails(host, driver, query):
    host.commit(PROJECT, {"a.txt": b"one\n"})
    host.commit(PROJECT, {"a.txt": b"two\n"}, ref="refs/merge-requests/17/head")
    assert driver.probe(URL + query) == NO_HEAD


def test_a_probe_without_the_target_fails(host, driver):
    _merge_request(host)
    assert driver.probe(f"{URL}?target=lazy-dog") == NO_TARGET


@pytest.mark.parametrize("has_head", [False, True])
def test_a_probe_of_a_repository_without_a_branch_fails(host, driver, has_head):
    host.repository(PROJECT)
    if has_head:
        host.commit(PROJECT, {"a.txt": b"two\n"}, ref=HEAD_REF)
    assert driver.probe(URL) == NO_TARGET


def test_no_check_holds_what_comes_from_the_source(host, clock, driver, no_hang):
    host.print_to_stderr(MARKER)
    checks = [driver.probe(URL)]  # no project yet
    host.repository(PROJECT)
    checks.append(driver.probe(URL))
    _merge_request(host)
    checks.append(driver.probe(URL))
    checks.append(driver.probe(f"{URL}?target=lazy-dog"))
    checks.append(driver.probe(URL.replace("/7", "/8")))
    checks.append(driver.probe(f"{URL}?target=lazy-dog&target=main"))
    checks.append(driver.check_login(HOST))
    host.exit_with(255)
    checks.append(driver.check_login(HOST))
    host.wait()
    with host.once_up(lambda: clock.advance(30)):
        checks.append(driver.probe(f"{URL}?target=lazy-dog"))
    assert checks == [
        *(UNREADABLE, NO_TARGET, PROBE_OK, NO_TARGET, NO_HEAD, NOT_HANDLED),
        *(LOGIN_OK, SIGN_IN, NO_ANSWER),
    ]
    for check in checks:
        assert "\n" not in check.hint
        for secret in ("fox-team", "brown-fox", "lazy-dog", "main", MARKER):
            assert secret not in repr(check)


# A website that doesn't serve git


def test_only_the_host_of_the_url_is_asked(host, commands, clock, driver):
    _merge_request(host)
    host.serve_as(GIT_HOST)
    assert driver.check_login(HOST) == SIGN_IN
    assert [call.host for call in host.calls] == [HOST]
    assert driver.probe(URL) == UNREADABLE
    assert [call.host for call in host.calls] == [HOST, HOST]

    # Under the name that is served, all of it is there.
    driver = GitLabDriver([GIT_HOST], commands, clock)
    assert driver.check_login(GIT_HOST) == LOGIN_OK
    assert driver.probe(URL.replace(HOST, GIT_HOST)) == PROBE_OK


# The two revisions


def test_the_refs_are_listed_once_by_their_full_names(host, commands, budget, started):
    head, target = _merge_request(host)
    assert read_revisions(commands, REF, budget) == Revisions(head, target, "main")
    assert read_revisions(commands, TO_MAIN, budget) == Revisions(head, target, "main")
    remote = host.url(PROJECT)
    assert [argv[argv.index("ls-remote") :] for argv in started] == [
        ["ls-remote", "--symref", remote, HEAD_REF, "HEAD"],
        ["ls-remote", "--symref", remote, HEAD_REF, "refs/heads/main"],
    ]


def test_refs_that_only_end_in_the_name_do_not_count(host, commands, budget):
    head, target = _merge_request(host)
    decoys = [
        host.commit(PROJECT, {"a.txt": name.encode()}, ref=f"refs/heads/{name}")
        for name in (HEAD_REF, "refs/heads/main", "HEAD")
    ]
    assert len({head, target, *decoys}) == 5
    listing = commands.git(
        ["ls-remote", host.url(PROJECT), HEAD_REF, "refs/heads/main", "HEAD"],
        budget,
        max_output=10_000,
    ).decode()
    assert all(decoy in listing for decoy in decoys)
    assert read_revisions(commands, REF, budget) == Revisions(head, target, "main")
    assert read_revisions(commands, TO_MAIN, budget) == Revisions(head, target, "main")


def test_decoys_do_not_stand_in_for_missing_refs(host, commands, budget):
    host.commit(PROJECT, {"a.txt": b"one\n"})
    host.commit(PROJECT, {"a.txt": b"two\n"}, ref=f"refs/heads/{HEAD_REF}")
    host.commit(PROJECT, {"a.txt": b"two\n"}, ref="refs/heads/refs/heads/lazy-dog")
    with pytest.raises(MissingRef) as caught:
        read_revisions(commands, REF, budget)
    assert caught.value.what == "head"
    with pytest.raises(MissingRef) as caught:
        read_revisions(commands, MergeRequestRef(HOST, PROJECT, 7, "lazy-dog"), budget)
    assert caught.value.what == "target"


def test_the_default_branch_may_have_any_name(host, commands, budget, started):
    head, _ = _merge_request(host)
    trunk = host.commit(PROJECT, {"a.txt": b"three\n"}, ref="refs/heads/trunk+1")
    _set_default(host, b"refs/heads/trunk+1")
    assert read_revisions(commands, REF, budget) == Revisions(head, trunk, "trunk+1")
    assert not any("trunk" in argument for argv in started for argument in argv)


@pytest.mark.parametrize("name", [b"refs/heads/tr\xfcnk", b"refs/other/trunk"])
def test_a_default_branch_without_a_usable_name_is_missing(host, commands, budget, name):
    _, target = _merge_request(host)
    # Packed, because not every file system takes a name that isn't UTF-8.
    (host.repository(PROJECT) / "packed-refs").write_bytes(target.encode() + b" " + name + b"\n")
    _set_default(host, name)
    listing = commands.git(["ls-remote", host.url(PROJECT), "HEAD"], budget, max_output=1000)
    assert listing.decode() == f"{target}\tHEAD\n"
    with pytest.raises(MissingRef) as caught:
        read_revisions(commands, REF, budget)
    assert caught.value.what == "target"


def test_a_head_that_names_no_branch_is_missing(host, commands, budget):
    _, target = _merge_request(host)
    (host.repository(PROJECT) / "HEAD").write_text(f"{target}\n")
    with pytest.raises(MissingRef) as caught:
        read_revisions(commands, REF, budget)
    assert caught.value.what == "target"


def test_a_push_changes_only_the_next_result(host, commands, budget):
    head, target = _merge_request(host)
    before = read_revisions(commands, REF, budget)
    pushed = host.commit(PROJECT, {"a.txt": b"three\n"}, parents=(head,), ref=HEAD_REF)
    assert before == Revisions(head, target, "main")
    assert read_revisions(commands, REF, budget) == Revisions(pushed, target, "main")


# Answers that git itself doesn't give, and the limits


class Answer:
    """``Commands`` that answer every ``git`` with one listing, and start nothing."""

    def __init__(self, *lines: str) -> None:
        self._output = "".join(f"{line}\n" for line in lines).encode()
        self.limits: list[int] = []

    def git(self, args, budget, *, repo=None, max_output) -> bytes:
        self.limits.append(max_output)
        return self._output


def test_a_listing_has_at_most_one_mebibyte(budget):
    answer = Answer(f"{SHA}\t{HEAD_REF}", f"{OTHER_SHA}\trefs/heads/main")
    assert read_revisions(answer, TO_MAIN, budget) == Revisions(SHA, OTHER_SHA, "main")
    assert answer.limits == [1024 * 1024]


def test_a_listing_that_is_too_long_fails(host, driver, monkeypatch):
    _merge_request(host)
    monkeypatch.setattr("evalwright.drivers.gitlab._MAX_LISTING", 50)
    assert driver.probe(URL) == UNREADABLE


def test_a_sha_may_have_64_characters(budget):
    head, target = "ab" * 32, "cd" * 32
    answer = Answer(f"{head}\t{HEAD_REF}", "ref: refs/heads/main\tHEAD", f"{target}\tHEAD")
    assert read_revisions(answer, REF, budget) == Revisions(head, target, "main")


BAD_SHAS = ["", SHA[:-1], SHA + "a", "a" * 63, "a" * 65, SHA.upper(), "g" * 40, f" {SHA}"]


@pytest.mark.parametrize("bad", BAD_SHAS)
@pytest.mark.parametrize("what", ["head", "target"])
def test_a_sha_of_any_other_form_is_missing(budget, what, bad):
    shas = {"head": SHA, "target": OTHER_SHA} | {what: bad}
    answer = Answer(f"{shas['head']}\t{HEAD_REF}", f"{shas['target']}\trefs/heads/main")
    with pytest.raises(MissingRef) as caught:
        read_revisions(answer, TO_MAIN, budget)
    assert caught.value.what == what


@pytest.mark.parametrize(
    "line",
    [
        "ref: refs/heads/\tHEAD",
        "ref: refs/heads/tr unk\tHEAD",
        "ref: refs/heads/tr\x1bunk\tHEAD",
        "refs/heads/trunk\tHEAD",
        "ref: refs/heads/trunk\trefs/heads/HEAD",
        "ref: refs/heads/trunk HEAD",
        "ref: refs/heads/trunk\tHEAD\t",
    ],
)
def test_a_line_of_any_other_form_names_no_default_branch(budget, line):
    answer = Answer(f"{SHA}\t{HEAD_REF}", line, f"{OTHER_SHA}\tHEAD")
    with pytest.raises(MissingRef) as caught:
        read_revisions(answer, REF, budget)
    assert caught.value.what == "target"


def test_a_login_and_a_probe_have_30_seconds(clock):
    seen = []

    class Limits:
        """``Commands`` that only look at their budget."""

        def ssh_login(self, host, budget):
            clock.advance(29)
            seen.append(budget.exceeded())
            clock.advance(1)
            seen.append(budget.exceeded())

        def git(self, args, budget, *, repo=None, max_output):
            self.ssh_login(HOST, budget)
            return b""

    driver = GitLabDriver([HOST], Limits(), clock)
    driver.check_login(HOST)
    driver.probe(URL)
    assert seen == [None, "timeout"] * 2
