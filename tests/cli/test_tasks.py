"""``evalwright add mr`` and ``evalwright status`` (FR-13), mostly against a real daemon.

Every home is ``short_tmp`` or a folder in it. A fake daemon stands in where the answer must be
one that the real daemon doesn't give.
"""

import errno
import json
import os
import socket
import subprocess
import sys

import pytest
from fake_daemon import fake_daemon, saying, silent
from task_daemon import FIXTURE_URL, NOW, serve

from evalwright.cli import tasks as tasks_module
from evalwright.cli.main import main
from evalwright.config.load import socket_path_ok
from evalwright.core.clock import FakeClock
from evalwright.store.repo import transaction

OTHER_URL = "https://example.com/x/y/pull/1"
ADD = ["add", "mr", FIXTURE_URL]
STATUS = ["status"]
MARKER = "marker-7d20"
DAY = 86_400
MAX_COLUMNS = 100

both_commands = pytest.mark.parametrize("command", [ADD, STATUS], ids=["add-mr", "status"])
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


# Answers that the real daemon doesn't give


@both_commands
def test_a_daemon_that_never_answers_is_exit_1(short_tmp, monkeypatch, run, command):
    assert tasks_module.CALL_SECONDS == 30
    monkeypatch.setattr(tasks_module, "CALL_SECONDS", 0.2)
    with fake_daemon(short_tmp / "evalwright.sock", silent):
        code, out, err = run(*command, "--home", short_tmp)
    assert code == 1
    _assert_one_line(out, err)
    assert "did not answer in time" in err
    assert ("may have been added" in err) == (command == ADD)


@pytest.mark.parametrize(
    ("command", "result"),
    [
        (ADD, {}),
        (STATUS, {}),
        (STATUS, {"tasks": None}),
        (STATUS, {"tasks": [1]}),
        (STATUS, {"tasks": [_task(created_at="today")]}),
        (STATUS, {"tasks": [_task(state=["queued"])]}),
    ],
    ids=["add-mr", "no-tasks", "null", "not-a-task", "created-at", "state"],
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


@both_commands
def test_the_stack_trace_escapes_what_the_daemon_sends(short_tmp, run, command):
    with fake_daemon(short_tmp / "evalwright.sock", _error(-32602, "no\x1b[2J \ud800")):
        code, out, err = run(*command, "--debug", "--home", short_tmp)
    assert code == (2 if command == ADD else 1)
    assert out == ""
    assert err.startswith("Traceback")
    assert r"no\x1b[2J \ud800" in err
    assert all(line.isprintable() for line in err.split("\n"))


# Output that can't be written


@both_commands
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


@both_commands
def test_a_stdout_closed_before_the_start_is_not_a_failure(
    short_tmp, daemon, monkeypatch, run, command
):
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


@both_commands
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


@both_commands
@flag_position
def test_debug_adds_the_stack_trace(short_tmp, run, command, after):
    code, out, err = run(*_with_flags(command, after, "--debug"), "--home", short_tmp)
    assert (code, out) == (3, "")
    assert err.startswith("Traceback")
    assert err.splitlines()[-1].startswith("evalwright: no daemon is running")


@both_commands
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
