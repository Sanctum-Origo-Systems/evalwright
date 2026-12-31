"""``evalwright add mr``, ``status``, ``show`` and ``cancel`` (FR-13), and ``pin`` and ``unpin``
(FR-7), mostly on a real daemon.

Every home is ``short_tmp`` or a folder in it. A fake daemon stands in where the answer must be
one that the real daemon doesn't give.
"""

import contextlib
import errno
import json
import os
import socket
import subprocess
import sys
import threading

import pytest
from fake_daemon import fake_daemon, saying, silent
from task_daemon import FIXTURE_URL, NOW, serve

from evalwright.cli import tasks as tasks_module
from evalwright.cli.main import main
from evalwright.config.load import socket_path_ok
from evalwright.core.clock import FakeClock
from evalwright.daemon.identities import issue_tokens
from evalwright.store.repo import transaction

OTHER_URL = "https://example.com/x/y/pull/1"
MR_URL = "https://gitlab.example.com/group/project/-/merge_requests/1"
ADD = ["add", "mr", FIXTURE_URL]
STATUS = ["status"]
SHOW = ["show", "40"]
CANCEL = ["cancel", "40"]
PIN = ["pin", "40"]
UNPIN = ["unpin", "40"]
MARKER = "marker-7d20"
DAY = 86_400
MAX_COLUMNS = 100
ABOUT = 'Refuse empty names\n\nAn error for "" is intended \u2013 see the table below.'

every_command = pytest.mark.parametrize(
    "command",
    [ADD, STATUS, SHOW, CANCEL, PIN, UNPIN],
    ids=["add-mr", "status", "show", "cancel", "pin", "unpin"],
)
by_id = pytest.mark.parametrize(
    "command", [SHOW, CANCEL, PIN, UNPIN], ids=["show", "cancel", "pin", "unpin"]
)
pin_or_unpin = pytest.mark.parametrize("command", [PIN, UNPIN], ids=["pin", "unpin"])
flag_position = pytest.mark.parametrize("after", [False, True], ids=["before", "after"])


@pytest.fixture
def daemon(short_tmp):
    with serve(short_tmp) as running:
        yield running


@pytest.fixture
def run(capsys):
    """Run a command and return its exit code, its output and its error output."""

    def run_main(*argv, now=NOW):
        try:
            code = main([str(arg) for arg in argv], clock=FakeClock(now))
        except SystemExit as exit_:  # how argparse ends a usage error
            code = exit_.code
        return code, *capsys.readouterr()

    return run_main


def _with_flags(command, after, *flags):
    return [*command, *flags] if after else [*flags, *command]


def _response(**fields) -> bytes:
    return json.dumps({"rpc": "2.0", "api": 1, "id": 1} | fields).encode() + b"\n"


def _error(code, message):
    return saying(_response(error={"code": code, "message": message}))


def _assert_one_line(out, err):
    assert out == ""
    assert err.endswith("\n")
    assert len(err.splitlines()) == 1
    assert "Traceback" not in err
    assert "Errno" not in err


def _task(**fields):
    """A task as ``task.list`` gives it, with some fields changed."""
    return {
        "task_id": 1,
        "class": "mr_review",
        "state": "queued",
        "label": "public",
        "created_at": NOW,
        "attempts": 0,
    } | fields


def _run_process(*argv, stdout):
    """Run a command as a process of its own, for what happens at Python's exit."""
    return subprocess.run(
        # -I ignores PYTHONUNBUFFERED, which would hide output left in the buffer.
        [sys.executable, "-I", "-m", "evalwright.cli.main", *map(str, argv)],
        stdout=stdout,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )


def _insert_task(daemon, task_id, *, state, label, class_="mr_review", attempts=0, created_at=NOW):
    with transaction(daemon.conn):
        daemon.conn.execute(
            "INSERT INTO tasks (id, owner, class, template, spec_path, spec_sha256, label, state, "
            "created_at) VALUES (?, 'user', ?, 'mr', 'spec.md', ?, ?, ?, ?)",
            (task_id, class_, "a" * 64, label, state, created_at),
        )
        for n in range(1, attempts + 1):
            daemon.conn.execute(
                "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
                "started_at, evidence_dir) "
                "VALUES (?, ?, ?, 'fake', 'fake', '1.0.0', 'error', 7, 'evidence-dir')",
                (f"uid-{task_id}-{n}", task_id, n),
            )


def _shown_task(**fields):
    """A task as ``task.show`` gives it, with some fields changed."""
    absent = ("finished_at", "purged_at", "fail_code", "fail_reason", "status_line", "gate_status")
    absent += ("decision", "decided_at")
    return (
        _task(attempts=[], files=[], template="mr", source=FIXTURE_URL, pinned=False, not_before=0)
        | dict.fromkeys(absent)
        | fields
    )


def _older_shown_task():
    """A task as ``task.show`` gave it before it had the decision."""
    newer = ("decision", "decided_at")
    return {name: value for name, value in _shown_task().items() if name not in newer}


def _write(daemon, sql, *values):
    with transaction(daemon.conn):
        return daemon.conn.execute(sql, values).lastrowid


def _start_attempt(daemon, task_id):
    """Give an inserted task a live attempt. Returns the attempt's ID and its bridge token."""
    attempt_id = _write(
        daemon,
        "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
        "started_at, evidence_dir) "
        "VALUES (?, ?, 1, 'fake', 'fake', '1.0.0', 'running', 7, 'evidence-dir')",
        f"uid-{task_id}",
        task_id,
    )
    return attempt_id, issue_tokens(daemon.store, task_id, attempt_id, daemon.clock)[1]


def _report_status(daemon, attempt_id, bridge, text):
    response = daemon.call("worker.report_status", bridge, attempt_id=attempt_id, text=text)
    assert response["result"] == {"ok": True}


def _insert_ended_task(daemon, task_id, *, state, gate):
    """A task whose attempt ended well, with a gate of the status ``gate``."""
    _insert_task(daemon, task_id, state=state, label="public")
    attempt_id, _ = _start_attempt(daemon, task_id)
    _write(
        daemon,
        "UPDATE attempts SET state = 'ok', terminal_reason = 'ok', ended_at = 8 WHERE id = ?",
        attempt_id,
    )
    _write(
        daemon,
        "INSERT INTO gates (task_id, attempt_id, status, opened_at) VALUES (?, ?, ?, 8)",
        *(task_id, attempt_id, gate),
    )


def _insert_artifact(daemon, task_id, path, size):
    _write(
        daemon,
        "INSERT INTO artifacts (task_id, path, bytes, sha256) VALUES (?, ?, ?, ?)",
        *(task_id, path, size, "ab" * 32),
    )


def _insert_evidence(daemon, attempt_id, path, size):
    _write(
        daemon,
        "INSERT INTO evidence_files (attempt_id, path, bytes, sha256) VALUES (?, ?, ?, ?)",
        *(attempt_id, path, size, "ab" * 32),
    )


# add mr


def test_a_fixture_url_is_queued(short_tmp, daemon, run):
    code, out, err = run(*ADD, "--home", short_tmp)
    assert (code, err) == (0, "")
    [(task_id,)] = daemon.conn.execute("SELECT id FROM tasks").fetchall()
    assert out == f"task {task_id} added, label public\n"

    code, out, err = run("status", "--json", "--home", short_tmp)
    assert (code, err) == (0, "")
    [task] = json.loads(out)["tasks"]
    assert (task["task_id"], task["class"], task["state"]) == (task_id, "mr_review", "queued")


def test_an_unsupported_url_is_a_usage_error_with_the_daemons_message(short_tmp, daemon, run):
    params = {"class": "mr_review", "template": "mr", "source": OTHER_URL}
    message = daemon.call("task.add", **params)["error"]["message"]

    code, out, err = run("add", "mr", OTHER_URL, "--home", short_tmp)

    assert code == 2
    _assert_one_line(out, err)
    assert err == f"evalwright: {message}\n"
    assert "fixture://<name>" in message
    assert "example.com" not in message
    assert json.loads(run("status", "--json", "--home", short_tmp)[1]) == {"tasks": []}


def test_a_fixture_that_is_not_there_is_a_usage_error(short_tmp, daemon, run):
    code, out, err = run("add", "mr", "fixture://no-such-fixture", "--home", short_tmp)
    assert code == 2
    _assert_one_line(out, err)
    assert "there is no fixture folder named no-such-fixture" in err
    assert len(err.rstrip("\n")) <= MAX_COLUMNS
    assert json.loads(run("status", "--json", "--home", short_tmp)[1]) == {"tasks": []}


def test_the_daemon_alone_decides_which_url_is_supported(short_tmp, run):
    added = saying(_response(result={"task_id": 41, "label": "private"}))
    with fake_daemon(short_tmp / "evalwright.sock", added) as daemon:
        code, out, err = run("add", "mr", OTHER_URL, "--home", short_tmp)
    assert (code, out, err) == (0, "task 41 added, label private\n", "")
    [request] = daemon.requests
    request = json.loads(request)
    assert request["method"] == "task.add"
    assert request["params"] == {"class": "mr_review", "template": "mr", "source": OTHER_URL}


def test_a_refused_url_shows_whatever_the_daemon_says(short_tmp, run):
    with fake_daemon(short_tmp / "evalwright.sock", _error(-32602, "only\nteapots here")):
        code, out, err = run("add", "mr", OTHER_URL, "--home", short_tmp)
    assert code == 2
    _assert_one_line(out, err)
    assert err == "evalwright: only\\nteapots here\n"


@pytest.mark.parametrize("message", ["", "  "], ids=["empty", "spaces"])
def test_a_refused_url_without_a_reason_still_says_what_failed(short_tmp, run, message):
    with fake_daemon(short_tmp / "evalwright.sock", _error(-32602, message)):
        code, out, err = run(*ADD, "--home", short_tmp)
    assert code == 2
    _assert_one_line(out, err)
    assert "the daemon refused the URL" in err
    assert "evalwright add mr --help" in err


@pytest.mark.parametrize(
    "answer",
    [b"", b'{"rpc": "2.0", "api": 1, "id": 1, "result": {', b"not json\n"],
    ids=["closed", "half-a-line", "not-json"],
)
def test_without_an_answer_the_task_may_have_been_added(short_tmp, run, answer):
    with fake_daemon(short_tmp / "evalwright.sock", saying(answer)):
        code, out, err = run(*ADD, "--home", short_tmp)
    assert code == 1
    _assert_one_line(out, err)
    assert "may have been added" in err
    assert "evalwright status" in err
    assert "try again" not in err


def test_after_ctrl_c_the_task_may_have_been_added(short_tmp, monkeypatch, run):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(tasks_module, "call", interrupted)
    code, out, err = run(*ADD, "--home", short_tmp)
    assert code == 1
    _assert_one_line(out, err)
    assert "may have been added" in err
    assert "evalwright status" in err
    assert "start over" not in err
    assert "cancelled" not in err


@pytest.mark.parametrize("code", [-32601, 1012])
def test_any_other_refusal_of_a_new_task_is_exit_1(short_tmp, run, code):
    with fake_daemon(short_tmp / "evalwright.sock", _error(code, "it was refused")):
        exit_code, out, err = run(*ADD, "--home", short_tmp)
    assert exit_code == 1
    _assert_one_line(out, err)
    assert "it was refused" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["add", "mr"],
        ["add"],
        ["add", "poem"],
        ["add", "mr", FIXTURE_URL, "extra"],
        ["status", "extra"],
        ["status", "two\nlines"],
        ["status", "--home", ""],
        ["--home", "", "status"],
        ["status", "--nope"],
        ["show"],
        ["show", "poem"],
        ["show", "1", "2"],
        ["cancel"],
        ["cancel", "two\nlines"],
        ["cancel", "1.5"],
        ["pin"],
        ["pin", "poem"],
        ["pin", "1", "2"],
        ["unpin"],
        ["unpin", "1.5"],
    ],
    ids=ascii,
)
def test_a_usage_error_is_one_line_and_exit_2(run, argv):
    code, out, err = run(*argv)
    assert code == 2
    _assert_one_line(out, err)
    assert err.startswith("evalwright")
    assert "--help" in err


@pytest.mark.parametrize(
    "login",
    ["user:example-login", "user:it's-example-login", "user:\n\u2003example-login"],
    ids=["plain", "with-a-quote", "with-blanks"],
)
@pytest.mark.parametrize(
    ("argv", "wrong"),
    [(["add"], "invalid choice"), (["add", "mr", FIXTURE_URL], "unrecognized arguments")],
    ids=["no-mr", "two-urls"],
)
def test_a_usage_error_keeps_the_secrets_of_a_url_out(run, argv, wrong, login):
    url = f"https://{login}@example.com/x/y/pull/1?private_token=example-token"
    code, out, err = run(*argv, url)
    assert code == 2
    _assert_one_line(out, err)
    assert wrong in err
    assert "https://..." in err
    assert "example-login" not in err
    assert "example-token" not in err


# add mr --about


@pytest.fixture
def about(short_tmp, monkeypatch):
    """Write a file for ``--about``, and return the option's value: its path, or ``-`` for stdin."""
    with contextlib.ExitStack() as stack:

        def write(data, *, stdin=False):
            path = short_tmp / "about.txt"
            path.write_bytes(data)
            if stdin:
                monkeypatch.setattr(sys, "stdin", stack.enter_context(path.open()))
            return "-" if stdin else path

        yield write


from_file_or_stdin = pytest.mark.parametrize("stdin", [False, True], ids=["file", "stdin"])


def _sent_params(short_tmp, run, *argv):
    """The params of the one call that this ``add mr`` makes, and what it prints."""
    added = saying(_response(result={"task_id": 41, "label": "private"}))
    with fake_daemon(short_tmp / "evalwright.sock", added) as daemon:
        code, out, err = run(*argv, "--home", short_tmp)
    assert (code, err) == (0, "")
    [request] = daemon.requests
    return json.loads(request)["params"], out


@from_file_or_stdin
@pytest.mark.parametrize("text", [ABOUT, "\r\n Title\r\rText \n\n"], ids=["text", "line-breaks"])
def test_the_title_and_description_are_sent_as_they_are(short_tmp, run, about, text, stdin):
    value = about(text.encode(), stdin=stdin)
    params, out = _sent_params(short_tmp, run, "add", "mr", OTHER_URL, "--about", value)
    assert params == {"class": "mr_review", "template": "mr", "source": OTHER_URL, "text": text}
    assert out == "task 41 added, label private\n"


@pytest.mark.parametrize("char", ["x", "\U0001f98a"], ids=["1-byte", "4-bytes"])
def test_20000_characters_are_sent(short_tmp, run, about, char):
    value = about((char * 20_000).encode())
    params, _ = _sent_params(short_tmp, run, *ADD, "--about", value)
    assert params["text"] == char * 20_000


@from_file_or_stdin
def test_a_pipe_is_read_to_its_end(short_tmp, monkeypatch, run, stdin):
    # More than a pipe holds at once, so it takes several reads.
    text = "\U0001f98a" * 20_000
    read_end, write_end = os.pipe()

    def write():
        with open(write_end, "wb") as pipe:
            pipe.write(text.encode())

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    with open(read_end) as pipe:
        monkeypatch.setattr(sys, "stdin", pipe)
        value = "-" if stdin else f"/dev/fd/{read_end}"
        params, _ = _sent_params(short_tmp, run, *ADD, "--about", value)
    writer.join()
    assert params["text"] == text


@pytest.mark.parametrize("first", [False, True], ids=["after-the-url", "before-the-url"])
def test_about_works_on_both_sides_of_the_url_and_with_json(short_tmp, run, about, first):
    option = ["--about", about(ABOUT.encode())]
    argv = [*option, OTHER_URL] if first else [OTHER_URL, *option]
    params, out = _sent_params(short_tmp, run, "add", "mr", *argv, "--json")
    assert (params["source"], params["text"]) == (OTHER_URL, ABOUT)
    assert json.loads(out) == {"task_id": 41, "label": "private"}


def _assert_about_is_refused(short_tmp, run, value, reason, *flags):
    """It is a usage error with ``reason``, without a call and with nothing of the file."""
    with fake_daemon(short_tmp / "evalwright.sock", silent) as daemon:
        code, out, err = run(*ADD, "--about", value, *flags, "--home", short_tmp)
    assert code == 2
    assert daemon.requests == []
    assert MARKER not in out + err
    last = err.splitlines()[-1]
    assert last.startswith(f"evalwright: the file for --about {reason}: ")
    assert len(last) <= MAX_COLUMNS
    if "--debug" not in flags:
        _assert_one_line(out, err)


@from_file_or_stdin
@pytest.mark.parametrize("flags", [[], ["--debug"]], ids=["plain", "debug"])
@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (MARKER.encode().ljust(20_001, b"x"), "is over 20,000 characters"),
        (("\U0001f98a" * 20_001).encode(), "is over 20,000 characters"),
        (MARKER.encode() + b"\xff", "is not UTF-8"),
        (b"", "is empty"),
        (b" \r\n\t\n ", "is empty"),
    ],
    ids=["too-long", "too-long-4-bytes", "not-utf-8", "empty", "blank"],
)
def test_a_text_that_cannot_be_used_is_a_usage_error(
    short_tmp, run, about, data, reason, flags, stdin
):
    _assert_about_is_refused(short_tmp, run, about(data, stdin=stdin), reason, *flags)


@pytest.mark.parametrize(
    ("name", "error"),
    [("missing.txt", errno.ENOENT), ("folder", errno.EISDIR), ("", errno.ENOENT)],
    ids=["missing", "folder", "no-name"],
)
def test_a_file_that_cannot_be_read_is_a_usage_error(short_tmp, run, name, error):
    (short_tmp / "folder").mkdir()
    value = short_tmp / name if name else ""
    _assert_about_is_refused(short_tmp, run, value, f"can't be read: {os.strerror(error)}")


def test_a_stdin_closed_before_the_start_is_a_usage_error(short_tmp, monkeypatch, run):
    monkeypatch.setattr(sys, "stdin", None)  # as Python sets it then
    _assert_about_is_refused(short_tmp, run, "-", "can't be read: stdin is closed")


def test_no_more_than_80001_bytes_are_read(short_tmp, run, about):
    value = about(b"x" * 200_000, stdin=True)
    assert run(*ADD, "--about", value, "--home", short_tmp)[0] == 2
    assert os.lseek(sys.stdin.fileno(), 0, os.SEEK_CUR) == 80_001  # and it is still open


# add mr --target


any_url_ending = pytest.mark.parametrize(
    "ending", ["", "?tab=notes", "#note_12", "?tab=notes#note_12", "#a?b", "?target=main"]
)


@any_url_ending
def test_the_target_replaces_the_query_and_the_fragment(short_tmp, run, ending):
    argv = ["add", "mr", MR_URL + ending, "--target", "release/1.2"]
    params, out = _sent_params(short_tmp, run, *argv)
    source = f"{MR_URL}?target=release/1.2"
    assert params == {"class": "mr_review", "template": "mr", "source": source}
    assert out == "task 41 added, label private\n"


@any_url_ending
def test_without_a_target_the_url_is_sent_as_it_was_typed(short_tmp, run, ending):
    params, _ = _sent_params(short_tmp, run, "add", "mr", MR_URL + ending)
    assert params == {"class": "mr_review", "template": "mr", "source": MR_URL + ending}


@pytest.mark.parametrize("branch", ["b" * 200, "-x", "Az09_-./"], ids=["200", "dash", "alphabet"])
def test_an_allowed_target_is_sent(short_tmp, run, branch):
    params, _ = _sent_params(short_tmp, run, "add", "mr", MR_URL, f"--target={branch}")
    assert params["source"] == f"{MR_URL}?target={branch}"


@pytest.mark.parametrize("flags", [[], ["--debug"]], ids=["plain", "debug"])
@pytest.mark.parametrize(
    "branch",
    [
        "",
        MARKER.ljust(201, "b"),
        *(f"{MARKER}{char}b" for char in " #&?%+\n\u00e9"),
        f"{MARKER}\n",
    ],
    ids=ascii,
)
def test_a_target_that_is_not_allowed_is_a_usage_error(short_tmp, run, branch, flags):
    argv = ["add", "mr", MR_URL, "--target", branch, *flags]
    with fake_daemon(short_tmp / "evalwright.sock", silent) as daemon:
        code, out, err = run(*argv, "--home", short_tmp)
    assert code == 2
    assert daemon.requests == []
    assert MARKER not in out + err
    last = err.splitlines()[-1]
    allowed = "a branch is 1 to 200 ASCII letters, digits, _, -, . and /"
    assert last == f"evalwright: --target can't be used: {allowed}"
    assert len(last) <= MAX_COLUMNS
    if not flags:
        _assert_one_line(out, err)


def test_the_daemon_refuses_a_fixture_with_a_target(short_tmp, daemon, run):
    params = {"class": "mr_review", "template": "mr", "source": f"{FIXTURE_URL}?target=main"}
    message = daemon.call("task.add", **params)["error"]["message"]

    code, out, err = run(*ADD, "--target", "main", "--home", short_tmp)

    assert code == 2
    _assert_one_line(out, err)
    assert err == f"evalwright: {message}\n"
    assert json.loads(run("status", "--json", "--home", short_tmp)[1]) == {"tasks": []}


@flag_position
@pytest.mark.parametrize("first", [False, True], ids=["after-the-url", "before-the-url"])
def test_target_works_on_both_sides_of_the_url_and_with_json(short_tmp, run, first, after):
    option = ["--target", "main"]
    command = ["add", "mr", *([*option, MR_URL] if first else [MR_URL, *option])]
    params, out = _sent_params(short_tmp, run, *_with_flags(command, after, "--json"))
    assert params["source"] == f"{MR_URL}?target=main"
    assert json.loads(out) == {"task_id": 41, "label": "private"}


def test_target_and_about_work_together(short_tmp, run, about):
    options = ["--target", "main", "--about", about(ABOUT.encode())]
    params, _ = _sent_params(short_tmp, run, "add", "mr", MR_URL, *options)
    assert (params["source"], params["text"]) == (f"{MR_URL}?target=main", ABOUT)


def test_the_help_says_what_happens_without_a_target(run, monkeypatch):
    monkeypatch.setenv("COLUMNS", "100")
    code, out, err = run("add", "mr", "--help")
    assert (code, err) == (0, "")
    text = " ".join(out.split())
    assert "--target <branch>" in text
    assert "without this option" in text
    assert "or else the project's default branch" in text


# status


def test_status_has_one_line_per_task_that_fits(short_tmp, daemon, run):
    _insert_task(
        daemon,
        1234567,
        state="waiting_gate",
        label="work_confidential",
        attempts=12,
        created_at=NOW - 4000 * DAY,
    )
    _insert_task(daemon, 98, state="queued", label="public", created_at=NOW - 12 * DAY)
    _insert_task(daemon, 7, state="failed", label="private", class_="research", attempts=1)

    code, out, err = run("status", "--home", short_tmp)

    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert [line.split() for line in lines] == [
        ["1234567", "waiting_gate", "work_confidential", "mr_review", "4000d", "attempts", "12"],
        ["98", "queued", "public", "mr_review", "12d", "attempts", "0"],
        ["7", "failed", "private", "research", "0s", "attempts", "1"],
    ]
    assert max(map(len, lines)) <= MAX_COLUMNS
    assert len({line.index("attempts") for line in lines}) == 1  # the columns line up


@pytest.mark.parametrize(
    ("seconds", "age"),
    [
        (-5, "0s"),
        (59, "59s"),
        (60, "1m"),
        (3599, "59m"),
        (3600, "1h"),
        (DAY - 1, "23h"),
        (DAY, "1d"),
        (12 * DAY, "12d"),
        (400 * DAY, "400d"),
    ],
)
def test_the_age_is_measured_with_the_given_clock(short_tmp, daemon, run, seconds, age):
    run(*ADD, "--home", short_tmp)
    _, out, _ = run("status", "--home", short_tmp, now=NOW + seconds)
    assert out.split()[4] == age


def test_status_without_tasks_prints_nothing(short_tmp, daemon, run):
    assert run("status", "--home", short_tmp) == (0, "", "")


def test_status_never_shows_the_content_of_a_file(short_tmp, daemon, run):
    params = {"class": "mr_review", "template": "mr", "source": FIXTURE_URL, "text": MARKER}
    task_id = daemon.call("task.add", **params)["result"]["task_id"]
    artifacts = daemon.task_dir(task_id) / "artifacts"
    artifacts.mkdir()
    (artifacts / "review.md").write_text(MARKER)
    assert (daemon.task_dir(task_id) / "spec.md").read_text() == MARKER

    for flags in ([], ["--json"]):
        code, out, err = run("status", *flags, "--home", short_tmp)
        assert code == 0
        assert str(task_id) in out
        assert MARKER not in out + err


@pytest.mark.parametrize("code", [1002, 1013, -32602, -32601])
def test_an_api_error_without_an_exit_code_of_its_own_is_exit_1(short_tmp, run, code):
    with fake_daemon(short_tmp / "evalwright.sock", _error(code, "it was refused")):
        exit_code, out, err = run("status", "--home", short_tmp)
    assert exit_code == 1
    _assert_one_line(out, err)
    assert "it was refused" in err


# show


def test_show_prints_the_task_and_its_attempts(short_tmp, daemon, run):
    run(*ADD, "--home", short_tmp)
    [(task_id,)] = daemon.conn.execute("SELECT id FROM tasks").fetchall()
    _write(daemon, "UPDATE tasks SET state = 'running' WHERE id = ?", task_id)
    attempt_id, _ = _start_attempt(daemon, task_id)
    _insert_evidence(daemon, attempt_id, "run.json", 500)
    _write(
        daemon,
        "UPDATE attempts SET state = 'error', terminal_reason = 'error', "
        "error_code = 'gate_request', model = 'model-name', ended_at = 67, duration_ms = 60000, "
        "num_turns = 0, "
        "input_tokens = 105, output_tokens = 106, cost_usd = 0.25",
    )

    code, out, err = run("show", task_id, "--home", short_tmp, now=NOW + 3 * 3600)

    assert (code, err) == (0, "")
    assert out.splitlines() == [
        f"task {task_id}",
        "  class: mr_review",
        "  template: mr",
        f"  source: {FIXTURE_URL}",
        "  label: public",
        "  state: running",
        "  pinned: no",
        "  created_at: 3h ago",
        "  attempts: 1",
        "attempt 1",
        "  state: error",
        "  error_code: gate_request",
        "  terminal_reason: error",
        "  endpoint: fake",
        "  harness: fake",
        "  harness_version: 1.0.0",
        "  model: model-name",
        "  started_at: 3h ago",
        "  ended_at: 3h ago",
        "  duration_ms: 60000",
        "  num_turns: 0",
        "  input_tokens: 105",
        "  output_tokens: 106",
        "  cost_usd: 0.25",
        "  file (500 bytes): run.json",
    ]


def test_show_prints_every_attempt_in_order(short_tmp, daemon, run):
    _insert_task(daemon, 40, state="failed", label="private", attempts=3)
    _insert_task(daemon, 41, state="failed", label="private", attempts=1)
    _, out, _ = run(*SHOW, "--home", short_tmp)
    lines = out.splitlines()
    assert "  attempts: 3" in lines
    headings = [line for line in lines if not line.startswith(" ")]
    assert headings == ["task 40", "attempt 1", "attempt 2", "attempt 3"]


def test_show_prints_the_latest_status_line_until_the_attempt_ends(short_tmp, daemon, run):
    _insert_task(daemon, 40, state="running", label="public")
    attempt_id, bridge = _start_attempt(daemon, 40)
    assert "status_line" not in run(*SHOW, "--home", short_tmp)[1]
    _report_status(daemon, attempt_id, bridge, "status-one")
    _report_status(daemon, attempt_id, bridge, "status-two")

    code, out, err = run(*SHOW, "--home", short_tmp)

    assert (code, err) == (0, "")
    assert "  status_line: status-two" in out.splitlines()
    assert "status-one" not in out
    _write(daemon, "UPDATE attempts SET state = 'error', terminal_reason = 'error'")
    assert "status" not in run(*SHOW, "--home", short_tmp)[1]


def test_show_prints_the_gate_status(short_tmp, daemon, run):
    _insert_ended_task(daemon, 40, state="waiting_gate", gate="open")
    code, out, err = run(*SHOW, "--home", short_tmp)
    assert (code, err) == (0, "")
    assert "  gate_status: open" in out.splitlines()


@pytest.mark.parametrize(
    ("gate", "status"),
    [("decided", "unverified"), ("tampered", "tampered")],  # the config has no key
)
def test_show_prints_a_decision_that_is_not_intact_in_capitals(
    short_tmp, daemon, run, gate, status
):
    _insert_ended_task(daemon, 40, state="done", gate=gate)
    code, out, err = run(*SHOW, "--home", short_tmp)
    assert (code, err) == (0, "")
    assert f"  gate_status: {status.upper()}" in out.splitlines()
    assert "made again" not in out

    code, out, err = run(*SHOW, "--json", "--home", short_tmp)
    assert (code, err) == (0, "")
    assert json.loads(out)["gate_status"] == status


@pytest.mark.parametrize("decision", ["accepted", "edited", "rejected"])
def test_show_prints_the_decision_after_the_gate_status(short_tmp, run, decision):
    fields = {"gate_status": "decided", "decision": decision, "decided_at": NOW - 300}
    result = _shown_task(state="done", **fields)
    with fake_daemon(short_tmp / "evalwright.sock", saying(_response(result=result))):
        code, out, err = run(*SHOW, "--home", short_tmp)
    assert (code, err) == (0, "")
    lines = out.splitlines()
    start = lines.index("  gate_status: decided")
    assert lines[start + 1 : start + 3] == [f"  decision: {decision}", "  decided_at: 5m ago"]


@pytest.mark.parametrize(
    ("state", "gate"),
    [
        ("queued", None),
        ("waiting_gate", "open"),
        ("cancelled", "closed"),
        ("waiting_gate", "tampered"),
        ("done", "decided"),  # unverified, because the config has no key
    ],
)
def test_show_prints_no_decision_for_any_other_task(short_tmp, daemon, run, state, gate):
    if gate is None:
        _insert_task(daemon, 40, state=state, label="public")
    else:
        _insert_ended_task(daemon, 40, state=state, gate=gate)
    code, out, err = run(*SHOW, "--home", short_tmp)
    assert (code, err) == (0, "")
    assert f"  state: {state}" in out.splitlines()
    assert "decision:" not in out
    assert "decided_at" not in out


@pytest.mark.parametrize(
    ("gate", "decide"),
    [
        ("open", "then accept or reject this review draft"),
        ("tampered", "the decision has to be made again"),
    ],
)
def test_show_ends_with_how_to_decide_on_a_waiting_task(short_tmp, daemon, run, gate, decide):
    _insert_ended_task(daemon, 40, state="waiting_gate", gate=gate)
    code, out, err = run(*SHOW, "--home", short_tmp)
    assert (code, err) == (0, "")
    assert out.splitlines()[-2:] == [
        f"read the files in {short_tmp}/tasks/40/artifacts/",
        f"{decide}: evalwright accept 40 or evalwright reject 40",
    ]


def test_show_of_a_merge_request_ends_with_a_decision_on_the_draft(short_tmp, run):
    url = "https://gitlab.example.com/group/project/-/merge_requests/1"
    result = _shown_task(source=url, state="waiting_gate", gate_status="open")
    with fake_daemon(short_tmp / "evalwright.sock", saying(_response(result=result))):
        code, out, err = run("show", "1", "--home", short_tmp)
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert f"  source: {url}" in lines
    assert lines[-1] == (
        "then accept or reject this review draft: evalwright accept 1 or evalwright reject 1"
    )


@pytest.mark.parametrize(
    ("state", "gate"),
    [
        ("queued", None),
        ("running", None),
        ("done", "decided"),
        ("done", "tampered"),  # it was purged, so it takes no new decision
        ("done", "unverified"),  # it needs none if the right key comes back
        ("failed", None),
        ("cancelled", "closed"),
    ],
)
def test_show_of_any_other_task_does_not_say_how_to_decide(short_tmp, run, state, gate):
    result = _shown_task(state=state, gate_status=gate)
    with fake_daemon(short_tmp / "evalwright.sock", saying(_response(result=result))):
        code, out, err = run(*SHOW, "--home", short_tmp)
    assert (code, err) == (0, "")
    assert f"  state: {state}" in out.splitlines()
    for text in ("artifacts/", "evalwright accept", "evalwright reject"):
        assert text not in out


def test_the_folder_that_show_names_is_escaped_and_fits(short_tmp, run):
    name = "h\n" + "h" * 150
    home = short_tmp / name
    home.mkdir()
    socket_path = short_tmp / "evalwright.sock"
    (home / "config.yaml").write_text(f"socket: {socket_path}\n")
    result = _shown_task(task_id=40, state="waiting_gate", gate_status="open")
    with fake_daemon(socket_path, saying(_response(result=result))):
        code, out, err = run(*SHOW, "--home", home)
    assert (code, err) == (0, "")
    assert max(map(len, out.splitlines())) <= MAX_COLUMNS
    escaped = name.replace("\n", r"\n")
    assert f"{short_tmp}/{escaped}/tasks/40/artifacts/" in "".join(out.split())


def test_show_prints_why_a_task_failed(short_tmp, daemon, run):
    _insert_task(daemon, 40, state="failed", label="public")
    reason = "diff_empty: check that the change isn't merged"
    _write(
        daemon,
        "UPDATE tasks SET fail_code = 'PREFLIGHT_FAILED', fail_reason = ?, pinned = 1",
        reason,
    )
    code, out, err = run(*SHOW, "--home", short_tmp)
    assert (code, err) == (0, "")
    assert "  fail_code: PREFLIGHT_FAILED" in out.splitlines()
    assert f"  fail_reason: {reason}" in out.splitlines()
    assert "  pinned: yes" in out.splitlines()


@pytest.mark.parametrize(
    ("state", "seconds", "shown"),
    [("queued", 300, True), ("queued", 0, False), ("cancelled", 300, False)],
    ids=["waits", "due", "cancelled"],
)
def test_show_says_when_a_queued_task_may_start(short_tmp, daemon, run, state, seconds, shown):
    _insert_task(daemon, 40, state=state, label="public")
    _write(daemon, "UPDATE tasks SET not_before = ?", NOW + seconds)
    _, out, _ = run(*SHOW, "--home", short_tmp)
    assert ("  not_before: in 5m" in out.splitlines()) == shown
    assert ("not_before" in out) == shown


def test_show_prints_a_file_with_a_hostile_name_on_one_line(short_tmp, daemon, run):
    _insert_task(daemon, 40, state="running", label="public")
    attempt_id, _ = _start_attempt(daemon, 40)
    _insert_artifact(daemon, 40, "artifacts/a\nb\x1b[2J.md", 12)
    _insert_evidence(daemon, attempt_id, "c\r\nd\x1b[31m.json", 34)

    code, out, err = run(*SHOW, "--home", short_tmp)

    assert (code, err) == (0, "")
    lines = out.split("\n")
    assert r"  file (12 bytes): artifacts/a\nb\x1b[2J.md" in lines
    assert r"  file (34 bytes): c\r\nd\x1b[31m.json" in lines
    assert all(line.isprintable() for line in lines)


@pytest.mark.parametrize(
    "unit", ["x", "word ", "\x1b", "語"], ids=["one-word", "words", "escapes", "wide"]
)
def test_every_line_of_show_fits(short_tmp, daemon, run, unit):
    def long(name, length=400):
        return name + (unit * length)[: length - len(name)]

    _insert_task(daemon, 40, state="running", label="public", class_=long("class"))
    _write(
        daemon,
        "UPDATE tasks SET source = ?, fail_code = 'code', fail_reason = ?",
        *(long("source"), long("reason")),
    )
    attempt_id, bridge = _start_attempt(daemon, 40)
    _write(daemon, "UPDATE attempts SET model = ?, endpoint = ?", long("model"), long("endpoint"))
    _insert_artifact(daemon, 40, long("artifact"), 12)
    _insert_evidence(daemon, attempt_id, long("evidence"), 34)
    _report_status(daemon, attempt_id, bridge, long("status", 200))

    code, out, err = run(*SHOW, "--home", short_tmp)

    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert max(map(len, lines)) <= MAX_COLUMNS
    assert max(len(line) + line.count("語") for line in lines) <= MAX_COLUMNS
    # Only spaces are lost, at the start and the end of a line.
    joined = "".join(out.split())
    names = ["class", "source", "reason", "model", "endpoint", "artifact", "evidence"]
    for name in names:
        value = long(name).replace("\x1b", r"\x1b")
        assert "".join(value.split()) in joined
    if unit != "\x1b":  # the daemon drops it from a status
        assert "".join(long("status", 200).split()) in joined


def test_show_breaks_a_long_line_at_a_space(short_tmp, daemon, run):
    _insert_task(daemon, 40, state="failed", label="public")
    _write(daemon, "UPDATE tasks SET fail_reason = ?", "nine char " * 20 + "end")
    _, out, _ = run(*SHOW, "--home", short_tmp)
    lines = out.splitlines()
    start = next(n for n, line in enumerate(lines) if line.startswith("  fail_reason: "))
    assert lines[start : start + 3] == [
        "  fail_reason: " + "nine char " * 8 + "nine",
        "      char " + "nine char " * 8 + "nine char",
        "      nine char nine char end",
    ]
    assert len(lines[start + 1]) == MAX_COLUMNS  # a line may be exactly that long


def test_show_never_prints_the_content_of_a_file(short_tmp, daemon, run):
    params = {"class": "mr_review", "template": "mr", "source": FIXTURE_URL}
    task_id = daemon.call("task.add", **params, text=f"spec-{MARKER}")["result"]["task_id"]
    folder = daemon.task_dir(task_id)
    (folder / "artifacts").mkdir()
    sizes = {}
    for name in ("review.md", "review.json"):
        content = f"{name}-{MARKER}"
        (folder / "artifacts" / name).write_text(content)
        sizes[f"artifacts/{name}"] = len(content)
        _insert_artifact(daemon, task_id, f"artifacts/{name}", len(content))
    assert MARKER in (folder / "spec.md").read_text()

    code, out, err = run("show", task_id, "--home", short_tmp)
    assert (code, err) == (0, "")
    assert MARKER not in out
    for path, size in sizes.items():
        assert f"  file ({size} bytes): {path}" in out.splitlines()

    code, out, err = run("show", task_id, "--json", "--home", short_tmp)
    assert (code, err) == (0, "")
    assert MARKER not in out
    assert {file["path"]: file["bytes"] for file in json.loads(out)["files"]} == sizes


# cancel


@pytest.mark.parametrize("state", ["queued", "waiting_gate", "running"])
def test_cancel_cancels_a_task_that_has_not_ended(short_tmp, daemon, run, state):
    if state == "waiting_gate":
        _insert_ended_task(daemon, 40, state=state, gate="open")
    else:
        _insert_task(daemon, 40, state=state, label="public")
    if state == "running":
        _start_attempt(daemon, 40)
    _insert_task(daemon, 41, state="queued", label="public")

    assert run(*CANCEL, "--home", short_tmp) == (0, "task 40 cancelled\n", "")

    code, out, err = run(*SHOW, "--json", "--home", short_tmp)
    assert (code, err) == (0, "")
    assert json.loads(out)["state"] == "cancelled"
    assert daemon.store.get_task(41).state == "queued"


def test_cancel_of_a_done_task_is_exit_7(short_tmp, daemon, run):
    _insert_ended_task(daemon, 40, state="done", gate="decided")
    code, out, err = run(*CANCEL, "--home", short_tmp)
    assert code == 7
    _assert_one_line(out, err)
    assert "task 40: " in err
    assert "done" in err
    assert "evalwright show 40" in err
    # Not with show: that would find that the gate has no signed decision, and reopen the task.
    assert daemon.store.get_task(40).state == "done"


@pytest.mark.parametrize(
    "answer",
    [b"", b"not json\n", _response(result={})],
    ids=["closed", "not-json", "wrong-shape"],
)
def test_without_an_answer_the_task_may_have_been_cancelled(short_tmp, run, answer):
    with fake_daemon(short_tmp / "evalwright.sock", saying(answer)):
        code, out, err = run(*CANCEL, "--home", short_tmp)
    assert code == 1
    _assert_one_line(out, err)
    assert "may have been cancelled" in err
    assert "evalwright show 40" in err


def test_after_ctrl_c_the_task_may_have_been_cancelled(short_tmp, monkeypatch, run):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(tasks_module, "call", interrupted)
    code, out, err = run(*CANCEL, "--home", short_tmp)
    assert code == 1
    _assert_one_line(out, err)
    assert "may have been cancelled" in err
    assert "start over" not in err


# pin and unpin


def test_pin_and_unpin_say_what_they_did(short_tmp, daemon, run):
    _insert_task(daemon, 40, state="running", label="public")
    _insert_task(daemon, 41, state="queued", label="public")

    assert run(*PIN, "--home", short_tmp) == (0, "task 40 pinned\n", "")
    assert "  pinned: yes" in run(*SHOW, "--home", short_tmp)[1].splitlines()
    assert "  pinned: no" in run("show", "41", "--home", short_tmp)[1].splitlines()

    line = "task 40 unpinned: its files go at the next sweep if their time is over\n"
    assert run(*UNPIN, "--home", short_tmp) == (0, line, "")
    assert "  pinned: no" in run(*SHOW, "--home", short_tmp)[1].splitlines()


def test_pin_of_a_purged_task_is_exit_7(short_tmp, daemon, run):
    _insert_task(daemon, 40, state="failed", label="public")
    _write(daemon, "UPDATE tasks SET finished_at = 7, purged_at = 8")
    code, out, err = run(*PIN, "--home", short_tmp)
    assert code == 7
    _assert_one_line(out, err)
    assert "task 40: its files were deleted" in err
    assert "evalwright show 40" in err
    assert run(*UNPIN, "--home", short_tmp)[0] == 0


@pin_or_unpin
@pytest.mark.parametrize(
    "answer",
    [b"", b"not json\n", _response(result={}), _response(result={"task_id": 40})],
    ids=["closed", "not-json", "wrong-shape", "no-pinned"],
)
def test_without_an_answer_the_task_may_have_been_pinned(short_tmp, run, command, answer):
    with fake_daemon(short_tmp / "evalwright.sock", saying(answer)):
        code, out, err = run(*command, "--home", short_tmp)
    assert code == 1
    _assert_one_line(out, err)
    assert f"the task may have been {command[0]}ned: look with evalwright show 40" in err


@pin_or_unpin
def test_after_ctrl_c_the_task_may_have_been_pinned(short_tmp, monkeypatch, run, command):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(tasks_module, "call", interrupted)
    code, out, err = run(*command, "--home", short_tmp)
    assert code == 1
    _assert_one_line(out, err)
    assert f"the task may have been {command[0]}ned: look with evalwright show 40" in err
    assert "start over" not in err


# Every command that takes an ID


@by_id
@pytest.mark.parametrize("task_id", [99, 0, -1, 2**70])
def test_a_missing_task_is_exit_6(short_tmp, daemon, run, command, task_id):
    _insert_task(daemon, 40, state="queued", label="public")
    code, out, err = run(command[0], task_id, "--home", short_tmp)
    assert code == 6
    _assert_one_line(out, err)
    assert f"task {task_id}: there is no such task" in err
    assert "evalwright status" in err


@by_id
def test_a_hint_of_the_daemon_comes_before_the_commands_own(short_tmp, run, command):
    error = {"code": 1007, "message": "", "data": {"hint": "ask a teapot"}}
    with fake_daemon(short_tmp / "evalwright.sock", saying(_response(error=error))):
        code, out, err = run(*command, "--home", short_tmp)
    assert (code, out, err) == (7, "", "evalwright: task 40: INVALID_STATE: ask a teapot\n")


@by_id
def test_any_other_refusal_is_exit_1(short_tmp, run, command):
    with fake_daemon(short_tmp / "evalwright.sock", _error(1013, "it was refused")):
        assert run(*command, "--home", short_tmp) == (1, "", "evalwright: it was refused\n")


# Answers that the real daemon doesn't give


@every_command
def test_a_daemon_that_never_answers_is_exit_1(short_tmp, monkeypatch, run, command):
    assert tasks_module.CALL_SECONDS == 30
    monkeypatch.setattr(tasks_module, "CALL_SECONDS", 0.2)
    with fake_daemon(short_tmp / "evalwright.sock", silent):
        code, out, err = run(*command, "--home", short_tmp)
    assert code == 1
    _assert_one_line(out, err)
    assert "did not answer in time" in err
    assert ("may have been added" in err) == (command == ADD)
    assert ("may have been cancelled" in err) == (command == CANCEL)
    assert ("may have been pinned" in err) == (command == PIN)
    assert ("may have been unpinned" in err) == (command == UNPIN)


@pytest.mark.parametrize(
    ("command", "result"),
    [
        (ADD, {}),
        (STATUS, {}),
        (STATUS, {"tasks": None}),
        (STATUS, {"tasks": [1]}),
        (STATUS, {"tasks": [_task(created_at="today")]}),
        (STATUS, {"tasks": [_task(state=["queued"])]}),
        (SHOW, {}),
        (SHOW, _shown_task(attempts=1)),
        (SHOW, _shown_task(attempts=[{}])),
        (SHOW, _shown_task(files=None)),
        (SHOW, _shown_task(created_at="today")),
        (SHOW, _older_shown_task()),
        (CANCEL, {}),
        (PIN, {}),
        (UNPIN, {}),
    ],
    ids=[
        "add-mr",
        "no-tasks",
        "null",
        "not-a-task",
        "created-at",
        "state",
        "show",
        "show-attempts",
        "show-attempt",
        "show-files",
        "show-created-at",
        "show-older-daemon",
        "cancel",
        "pin",
        "unpin",
    ],
)
def test_an_answer_of_the_wrong_shape_is_exit_1(short_tmp, run, command, result):
    with fake_daemon(short_tmp / "evalwright.sock", saying(_response(result=result))):
        code, out, err = run(*command, "--home", short_tmp)
        assert code == 1
        _assert_one_line(out, err)
        assert "another version of evalwright" in err
        assert "Error" not in err
        assert ("may have been added" in err) == (command == ADD)

        code, out, err = run(*command, "--json", "--home", short_tmp)
    assert (code, json.loads(out), err) == (0, result, "")


HOSTILE = "mr_review\n9  done\x1b[2J\u202e\ud800"
ESCAPED = r"mr_review\n9  done\x1b[2J\u202e\ud800"


def test_status_escapes_what_the_daemon_sends(short_tmp, run):
    fields = {"class": HOSTILE, "state": HOSTILE, "label": HOSTILE, "task_id": HOSTILE}
    answer = _response(result={"tasks": [_task(**fields), _task(task_id=2)]})
    with fake_daemon(short_tmp / "evalwright.sock", saying(answer)):
        code, out, err = run("status", "--home", short_tmp)
    assert (code, err) == (0, "")
    first, second = out.removesuffix("\n").split("\n")
    assert first.count(ESCAPED) == 4
    assert first.isprintable()
    assert second.split()[0] == "2"


def test_add_mr_escapes_what_the_daemon_sends(short_tmp, run):
    answer = _response(result={"task_id": 41, "label": HOSTILE})
    with fake_daemon(short_tmp / "evalwright.sock", saying(answer)):
        code, out, err = run(*ADD, "--home", short_tmp)
    assert (code, out, err) == (0, f"task 41 added, label {ESCAPED}\n", "")


def test_show_escapes_what_the_daemon_sends(short_tmp, run):
    names = ("class", "template", "source", "label", "state", "gate_status")
    names += ("decision", "fail_code", "fail_reason", "status_line")
    result = _shown_task(**dict.fromkeys(names, HOSTILE))
    with fake_daemon(short_tmp / "evalwright.sock", saying(_response(result=result))):
        code, out, err = run(*SHOW, "--home", short_tmp)
        assert (code, err) == (0, "")
        lines = out.removesuffix("\n").split("\n")
        assert [line for line in lines if ESCAPED in line] == [
            f"  {name}: {ESCAPED}" for name in names
        ]
        assert all(line.isprintable() for line in lines)

        code, out, err = run(*SHOW, "--json", "--home", short_tmp)
    assert (code, json.loads(out), err) == (0, result, "")
    assert out.removesuffix("\n").isprintable()


def test_cancel_escapes_what_the_daemon_sends(short_tmp, run):
    answer = _response(result={"task_id": 40, "state": HOSTILE})
    with fake_daemon(short_tmp / "evalwright.sock", saying(answer)):
        code, out, err = run(*CANCEL, "--home", short_tmp)
    assert (code, out, err) == (0, f"task 40 {ESCAPED}\n", "")


@pytest.mark.parametrize(
    ("command", "pinned", "shown"),
    [(PIN, True, "pinned"), (UNPIN, False, "unpinned: its files go at the next sweep")],
    ids=["pin", "unpin"],
)
def test_pin_and_unpin_escape_what_the_daemon_sends(short_tmp, run, command, pinned, shown):
    answer = _response(result={"task_id": HOSTILE, "pinned": pinned})
    with fake_daemon(short_tmp / "evalwright.sock", saying(answer)):
        code, out, err = run(*command, "--home", short_tmp)
    assert (code, err) == (0, "")
    assert out.startswith(f"task {ESCAPED} {shown}")
    assert out.removesuffix("\n").isprintable()


@every_command
def test_the_stack_trace_escapes_what_the_daemon_sends(short_tmp, run, command):
    with fake_daemon(short_tmp / "evalwright.sock", _error(-32602, "no\x1b[2J \ud800")):
        code, out, err = run(*command, "--debug", "--home", short_tmp)
    assert code == (2 if command == ADD else 1)
    assert out == ""
    assert err.startswith("Traceback")
    assert r"no\x1b[2J \ud800" in err
    assert all(line.isprintable() for line in err.split("\n"))


# Output that can't be written


@every_command
@pytest.mark.parametrize("flags", [[], ["--json"]], ids=["plain", "json"])
def test_output_that_cannot_be_written_is_exit_1(short_tmp, daemon, command, flags):
    _insert_task(daemon, 40, state="queued", label="public")
    path = short_tmp / "stdout"
    path.touch()
    with path.open() as read_only:  # so that writing to it fails, on Linux and on macOS
        done = _run_process(*command, *flags, "--home", short_tmp, stdout=read_only)
    assert done.returncode == 1
    _assert_one_line("", done.stderr)
    assert "Exception ignored" not in done.stderr
    assert os.strerror(errno.EBADF) in done.stderr
    assert ("task 41 was added" in done.stderr) == (command == ADD)
    assert ("task 40 was cancelled" in done.stderr) == (command == CANCEL)
    assert ("task 40 was pinned" in done.stderr) == (command == PIN)
    assert ("task 40 was unpinned" in done.stderr) == (command == UNPIN)
    [(newest,)] = daemon.conn.execute("SELECT max(id) FROM tasks").fetchall()
    assert newest == (41 if command == ADD else 40)


@pytest.mark.parametrize("count", [3, 2000])
def test_a_reader_that_is_gone_is_not_a_failure(short_tmp, count):
    answer = _response(result={"tasks": [_task(task_id=n) for n in range(count)]})
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        with fake_daemon(short_tmp / "evalwright.sock", saying(answer)):
            done = _run_process("status", "--home", short_tmp, stdout=write_end)
    finally:
        os.close(write_end)
    assert (done.returncode, done.stderr) == (0, "")


@every_command
def test_a_stdout_closed_before_the_start_is_not_a_failure(
    short_tmp, daemon, monkeypatch, run, command
):
    _insert_task(daemon, 40, state="queued", label="public")
    monkeypatch.setattr(sys, "stdout", None)  # as Python sets it then
    assert run(*command, "--home", short_tmp) == (0, "", "")


# The global flags


@flag_position
def test_json_is_the_result_of_the_call(short_tmp, daemon, run, after):
    code, out, err = run(*_with_flags(ADD, after, "--json"), "--home", short_tmp)
    assert (code, err) == (0, "")
    [(task_id,)] = daemon.conn.execute("SELECT id FROM tasks").fetchall()
    assert json.loads(out) == {"task_id": task_id, "label": "public"}

    code, out, err = run(*_with_flags(STATUS, after, "--json"), "--home", short_tmp)
    assert (code, err) == (0, "")
    assert json.loads(out) == daemon.call("task.list")["result"]

    _insert_task(daemon, 40, state="running", label="public")
    attempt_id, bridge = _start_attempt(daemon, 40)
    _report_status(daemon, attempt_id, bridge, "reading")
    _insert_artifact(daemon, 40, "artifacts/a\nb\x1b[2J.md", 12)
    code, out, err = run(*_with_flags(SHOW, after, "--json"), "--home", short_tmp)
    assert (code, err) == (0, "")
    assert json.loads(out) == daemon.call("task.show", task_id=40)["result"]

    for command, pinned in ((PIN, True), (UNPIN, False)):
        code, out, err = run(*_with_flags(command, after, "--json"), "--home", short_tmp)
        assert (code, err) == (0, "")
        assert json.loads(out) == {"task_id": 40, "pinned": pinned}

    code, out, err = run(*_with_flags(CANCEL, after, "--json"), "--home", short_tmp)
    assert (code, err) == (0, "")
    assert json.loads(out) == {"task_id": 40, "state": "cancelled"}


@flag_position
def test_home_selects_the_daemon(short_tmp, monkeypatch, run, after):
    monkeypatch.setenv("HOME", str(short_tmp / "user"))  # no daemon runs in the default home
    home = short_tmp / "h"
    home.mkdir()
    with serve(home) as daemon:
        assert run(*_with_flags(ADD, after, "--home", home))[0] == 0
        [(task_id,)] = daemon.conn.execute("SELECT id FROM tasks").fetchall()
        code, out, _ = run(*_with_flags(STATUS, after, "--home", home))
    assert code == 0
    assert out.split()[0] == str(task_id)


def test_flags_between_add_and_mr_work_too(short_tmp, daemon, run):
    code, out, _ = run("add", "--home", short_tmp, "--json", "mr", FIXTURE_URL)
    assert code == 0
    assert json.loads(out)["label"] == "public"


def test_the_default_home_is_in_the_user_home(short_tmp, monkeypatch, run):
    monkeypatch.setenv("HOME", str(short_tmp))
    home = short_tmp / "evalwright"
    home.mkdir()
    with serve(home):
        assert run(*ADD)[0] == 0
        assert len(run(*STATUS)[1].splitlines()) == 1


def test_the_socket_setting_is_honored(short_tmp, run):
    home = short_tmp / "h"
    home.mkdir()
    (home / "config.yaml").write_text(f"socket: {short_tmp}/other.sock\n")
    with serve(home):
        assert not (home / "evalwright.sock").exists()
        assert run(*ADD, "--home", home)[0] == 0
        assert len(run(*STATUS, "--home", home)[1].splitlines()) == 1


# No daemon


@every_command
@pytest.mark.parametrize("stale", [False, True], ids=["no-socket", "stale-socket"])
def test_without_a_daemon_it_is_exit_3(short_tmp, run, command, stale):
    path = short_tmp / "evalwright.sock"
    if stale:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(str(path))
    assert path.exists() == stale
    code, out, err = run(*command, "--home", short_tmp)
    assert code == 3
    _assert_one_line(out, err)
    assert "evalwright daemon --foreground" in err


@every_command
@flag_position
def test_debug_adds_the_stack_trace(short_tmp, run, command, after):
    code, out, err = run(*_with_flags(command, after, "--debug"), "--home", short_tmp)
    assert (code, out) == (3, "")
    assert err.startswith("Traceback")
    assert err.splitlines()[-1].startswith("evalwright: no daemon is running")


@every_command
def test_a_too_long_socket_path_is_exit_1(short_tmp, run, command):
    home = short_tmp / ("h" * 120)
    path = home / "evalwright.sock"
    code, out, err = run(*command, "--home", home)
    assert code == 1
    _assert_one_line(out, err)
    limit = {"darwin": 103, "linux": 107}[sys.platform]
    assert not socket_path_ok(path, sys.platform).ok
    assert f"{path} is {len(os.fsencode(path))} bytes, over the limit of {limit}" in err
    assert "set socket:" in err
