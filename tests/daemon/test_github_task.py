"""A GitHub pull request from ``evalwright add mr`` to its gate (FR-9, FR-12).

As in ``test_gitlab_task.py``, ``evalwright daemon`` runs as a process of its own with a fake
harness. git is the real one, behind the stand-in for github.com of ``git_host.py``.
"""

import os

import pytest
from daemon.test_gitlab_task import READY, DaemonProcess, Home
from drivers.git_host import HttpsHost
from loop_processes import OFF_THE_DIFF, ON_THE_DIFF, TICKED, WORKED

PROJECT = "fox-team/brown-fox"
URL = f"https://github.com/{PROJECT}/pull/7"
SPELLING = "https://GitHub.com/Fox-Team/Brown-Fox/pull/7/files#diff-1"
UNREADABLE = (
    "no public repository there: it may be private or misspelled, or github.com can't be reached"
)
SECRETS = {
    "SSH_AUTH_SOCK": "/nonexistent/" + "ab" * 16,
    "GITHUB_TOKEN": "cd" * 16,
    "https_proxy": "http://proxy.example.test:3128",
    "GIT_SSH_COMMAND": "ssh -i /nonexistent/" + "ef" * 16,
}


@pytest.fixture
def host(tmp_path):
    return HttpsHost(tmp_path / "host")


@pytest.fixture
def home(short_tmp):
    """A home whose one endpoint is for ``public``, with no label rule."""
    return Home(short_tmp, label="public", rules=())


@pytest.fixture
def daemon(home, host):
    """A daemon that has made its first tick. It's killed if it still runs at the end."""
    running = DaemonProcess(home, os.environ | host.environ | SECRETS)
    try:
        running.expect(READY, TICKED)
        yield running
    finally:
        # Without waiting for the end of its output: a worker that it has left may hold that.
        with running.process:
            running.process.kill()


def _assert_no_attempt(home: Home) -> None:
    for table in ("attempts", "identities", "leases", "gates"):
        assert home.rows(f"SELECT * FROM {table}") == []
    assert list((home.path / "evidence").iterdir()) == []


def test_a_pull_request_is_reviewed_up_to_its_gate(home, host, daemon, capsys):
    head, _ = host.pull_request(PROJECT)
    assert daemon.run("add", "mr", SPELLING) == 0
    assert capsys.readouterr() == ("task 1 added, label public\n", "")
    # A tick after the start of its attempt, and one after the end of that.
    daemon.expect(TICKED, WORKED, TICKED)

    task = daemon.call("task.show", task_id=1)
    assert (task["state"], task["gate_status"], task["source"]) == ("waiting_gate", "open", URL)
    assert home.rows("SELECT to_label, rule FROM labels") == [("public", "proof:public")]
    review = (home.path / "tasks/1/artifacts/review.md").read_text(encoding="utf-8")
    for label, value in [("Source", URL), ("Base", "main"), ("Head", head)]:
        assert f"\n{label}:\n\n    {value}\n" in review
    assert review.count(ON_THE_DIFF) == 2  # with the comments, and in the reply to copy
    assert review.count(OFF_THE_DIFF) == 2
    daemon.end()

    # The probe, the proof and the fetch.
    assert host.asks == ["ls-remote"] * 3 + ["fetch"] * 2
    for call in host.calls:
        assert call.env["HOME"] == "/nonexistent"
        assert "http.followRedirects=false" in call.args
        assert SECRETS.keys().isdisjoint(call.env)
        for secret in SECRETS.values():
            assert not any(secret in value for value in call.env.values())


@pytest.mark.parametrize("case", ["missing", "private", "no-pull-request"])
def test_what_cannot_be_read_is_not_added(home, host, daemon, capsys, case):
    hint = UNREADABLE
    if case != "missing":
        host.pull_request(PROJECT)
    if case == "private":
        host.exit_with(128)
    if case == "no-pull-request":
        hint = "no such pull request"
    url = URL.replace("/7", "/8") if case == "no-pull-request" else URL

    assert daemon.run("add", "mr", url) == 2
    line = f"evalwright: the pull request can't be read: {hint}\n"
    assert capsys.readouterr() == ("", line)
    assert home.rows("SELECT * FROM tasks") == []
    assert list((home.path / "tasks").iterdir()) == []
    assert host.asks == ["ls-remote"]
    daemon.end()


def test_without_the_proof_it_is_private_and_never_fetched(home, host, daemon, capsys):
    host.pull_request(PROJECT)
    host.exit_with(128, first=2)
    assert daemon.run("add", "mr", URL) == 0
    assert capsys.readouterr().out == "task 1 added, label private\n"
    daemon.expect(TICKED)

    task = daemon.call("task.show", task_id=1)
    assert (task["state"], task["fail_code"]) == ("failed", "LABEL_BLOCKED")
    assert host.asks == ["ls-remote"] * 2
    _assert_no_attempt(home)
    daemon.end()


def test_a_git_that_fails_from_the_fetch_on_fails_the_task(home, host, daemon):
    host.pull_request(PROJECT)
    host.exit_with(128, first=3)
    assert daemon.run("add", "mr", URL) == 0
    daemon.expect(TICKED)

    task = daemon.call("task.show", task_id=1)
    assert (task["state"], task["fail_code"]) == ("failed", "PREFLIGHT_FAILED")
    assert task["fail_reason"] == f"fetch_source: {UNREADABLE}"
    assert task["attempts"] == []
    assert host.asks == ["ls-remote"] * 3
    _assert_no_attempt(home)
    daemon.end()
