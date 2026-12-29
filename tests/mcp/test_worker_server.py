"""``evalwright mcp worker`` (FR-6): the MCP protocol on stdio, and its calls to the daemon."""

import io
import json
import os
import select
import socket
import subprocess
import sys
import threading
from contextlib import closing, nullcontext
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from fake_daemon import dripping, endless, fake_daemon, full_daemon, saying, silent

import evalwright
from evalwright.cli.client import ClientError
from evalwright.cli.main import build_parser, main
from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.core.types import TaskLabel
from evalwright.daemon import rpc
from evalwright.daemon.identities import issue_tokens, revoke_attempt
from evalwright.daemon.server import Daemon
from evalwright.mcp import worker_server
from evalwright.store import db
from evalwright.store.repo import SqliteStore, transaction

WAIT_SECONDS = 30
STUCK_SECONDS = 0.1  # the limit of a call to a daemon that uses all of it
ATTEMPT = 41
FAKE_TOKEN = "fictitious-bridge-token"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

NOT_REPORTED = "The status could not be reported. Go on without it."
TOO_LONG = "The text is too long: the limit is 200 characters."


@pytest.fixture(autouse=True)
def _own_registry(monkeypatch):
    """What the daemon registers is gone after the test."""
    monkeypatch.setattr(rpc, "_methods", dict(rpc._methods))


@pytest.fixture
def run(short_tmp, monkeypatch, capsys):
    """Run the command on ``messages``, one line each, until stdin ends.

    A message is sent as JSON unless it's bytes. Returns the exit code, the parsed ``responses``
    and stderr. In every run, the bridge token is on neither stream. ``call_seconds`` replaces the
    limit of a call to the daemon.
    """

    def run(
        *messages,
        token=FAKE_TOKEN,
        attempt_id=str(ATTEMPT),
        flags=(),
        home=short_tmp,
        call_seconds=None,
    ):
        if call_seconds is not None:
            limited = partial(worker_server.server_from_env, call_seconds=call_seconds)
            monkeypatch.setattr("evalwright.cli.main.server_from_env", limited)
        for name, value in [
            ("EVALWRIGHT_BRIDGE_TOKEN", token),
            ("EVALWRIGHT_ATTEMPT_ID", attempt_id),
        ]:
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        lines = [m if isinstance(m, bytes) else json.dumps(m).encode() for m in messages]
        stdin = io.BytesIO(b"".join(line + b"\n" for line in lines))
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(stdin))
        # This stdin has ended before the first call is made, which may take a busy machine longer.
        monkeypatch.setattr(worker_server, "DRAIN_SECONDS", WAIT_SECONDS)
        code = main(["mcp", "worker", "--home", str(home), *flags])
        out, err = capsys.readouterr()
        if token:
            assert token not in out + err
        responses = [json.loads(line) for line in out.splitlines()]
        assert all(response["jsonrpc"] == "2.0" for response in responses)
        return SimpleNamespace(code=code, responses=responses, err=err)

    return run


@pytest.fixture
def calls(monkeypatch):
    """The calls to the daemon, which are recorded and answered with ``ok`` instead of sent."""
    made = []

    def call(method, params, *, config, timeout):
        assert timeout == 5
        made.append((method, params))
        return {"ok": True}

    monkeypatch.setattr(worker_server, "call", call)
    return made


@pytest.fixture
def daemon(short_tmp, monkeypatch):
    """The real daemon, serving in a thread, with the bridge token of a running attempt.

    ``revoke()`` revokes that token.
    """
    patient = partial(worker_server.server_from_env, call_seconds=WAIT_SECONDS)
    monkeypatch.setattr("evalwright.cli.main.server_from_env", patient)
    config, clock = load(short_tmp), FakeClock(1000)
    with closing(db.connect(config.db_path())) as conn:
        db.migrate(conn)
        store = SqliteStore(conn, clock)
        task_id = store.insert_task(
            owner="user",
            class_="research",
            template="research",
            spec_path="spec.md",
            spec_sha256="a" * 64,
            label=TaskLabel.PRIVATE,
        )
        with transaction(conn):
            conn.execute(
                "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, "
                "state, started_at, evidence_dir) "
                "VALUES (?, 'uid', ?, 1, 'fake', 'fake', '1.0.0', 'running', 0, 'e')",
                (ATTEMPT, task_id),
            )
        _, bridge = issue_tokens(store, task_id, ATTEMPT, clock)
        server = Daemon(config, store, clock)
        ready = threading.Event()
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"on_ready": ready.set}, daemon=True
        )
        thread.start()
        assert ready.wait(WAIT_SECONDS), "the daemon did not start"
        yield SimpleNamespace(
            statuses=server.statuses,
            token=bridge,
            revoke=lambda: revoke_attempt(store, ATTEMPT, clock),
        )
        server.shutdown()
        thread.join(WAIT_SECONDS)


def request(id_, method, **params):
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params}


def report(id_, text):
    return request(id_, "tools/call", name="report_status", arguments={"text": text})


INITIALIZE = request(
    1,
    "initialize",
    protocolVersion="2025-06-18",
    capabilities={},
    clientInfo={"name": "test", "version": "1"},
)
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
LIST = request("list", "tools/list")


def assert_tool_error(response, text=NOT_REPORTED):
    """The harness's model reads exactly ``text``, so nothing about the machine or the daemon."""
    assert response["result"] == {"content": [{"type": "text", "text": text}], "isError": True}


# The protocol


def test_the_handshake_gets_two_responses_and_one_tool(run, calls):
    result = run(INITIALIZE, INITIALIZED, LIST)
    assert (result.code, result.err) == (0, "")
    initialized, listed = result.responses
    assert initialized["id"] == 1
    assert initialized["result"] == {
        "protocolVersion": "2025-06-18",
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "evalwright", "version": evalwright.__version__},
    }
    assert listed["id"] == "list"
    [tool] = listed["result"]["tools"]
    assert tool["name"] == "report_status"
    assert tool["inputSchema"]["type"] == "object"
    assert tool["inputSchema"]["properties"]["text"]["type"] == "string"
    assert tool["inputSchema"]["required"] == ["text"]
    assert calls == []


def test_ping_gets_an_empty_result_before_and_after_initialize(run, calls):
    before, _, after = run(
        {"jsonrpc": "2.0", "id": "a", "method": "ping"}, INITIALIZE, INITIALIZED, request(7, "ping")
    ).responses
    assert before == {"jsonrpc": "2.0", "id": "a", "result": {}}
    assert after == {"jsonrpc": "2.0", "id": 7, "result": {}}
    assert calls == []


@pytest.mark.parametrize("method", ["resources/list", "worker.finish", ""])
def test_any_other_method_is_not_found(run, calls, method):
    [response] = run(request(5, method)).responses
    assert (response["id"], response["error"]["code"]) == (5, METHOD_NOT_FOUND)
    assert calls == []


@pytest.mark.parametrize(
    "params",
    [
        {"name": "note_propose", "arguments": {"text": "x"}},
        {"arguments": {"text": "x"}},
        {"name": ["report_status"]},
        {"name": "report_status", "arguments": ["x"]},
        {"name": "report_status", "arguments": None},
        ["report_status"],
        None,
    ],
)
def test_a_call_of_no_known_tool_is_an_error_and_not_sent(run, calls, params):
    call = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": params}
    [response] = run(call).responses
    assert (response["id"], response["error"]["code"]) == (5, INVALID_PARAMS)
    assert calls == []


def test_a_tool_call_without_an_id_is_a_notification_and_not_sent(run, calls):
    call = report(5, "x")
    del call["id"]
    assert run(call).responses == []
    assert calls == []


@pytest.mark.parametrize(
    ("line", "id_", "code"),
    [
        (b"", None, PARSE_ERROR),
        (b"{", None, PARSE_ERROR),
        (b'"\xff"', None, PARSE_ERROR),
        (b"[" * 200_000, None, PARSE_ERROR),
        (b'"' + b"x" * 2_000_000 + b'"', None, PARSE_ERROR),
        (b"[]", None, INVALID_REQUEST),
        (b"{}", None, INVALID_REQUEST),
        (b'{"jsonrpc": "2.0", "id": 5}', 5, INVALID_REQUEST),
        (b'{"jsonrpc": "2.0", "id": 5, "method": ["x"]}', 5, INVALID_REQUEST),
        (b'{"id": 5, "method": "tools/list"}', 5, INVALID_REQUEST),
        (b'{"jsonrpc": "2.0", "id": null, "method": "tools/list"}', None, INVALID_REQUEST),
        (b'{"jsonrpc": "2.0", "id": true, "method": "tools/list"}', None, INVALID_REQUEST),
        (b'{"jsonrpc": "2.0", "id": NaN, "method": "tools/list"}', None, INVALID_REQUEST),
    ],
    ids=lambda value: repr(value)[:60],
)
def test_a_malformed_message_gets_an_error_and_the_next_one_an_answer(run, line, id_, code):
    malformed, listed = run(line, LIST).responses
    assert (malformed["id"], malformed["error"]["code"]) == (id_, code)
    assert listed["result"]["tools"]


# Calls to the daemon


def test_the_call_carries_an_integer_attempt_id_and_the_token(run, calls):
    [response] = run(report(5, "reading")).responses
    assert response["id"] == 5
    assert "isError" not in response["result"]
    params = {"attempt_id": ATTEMPT, "text": "reading", "auth": {"token": FAKE_TOKEN}}
    assert calls == [("worker.report_status", params)]
    assert type(calls[0][1]["attempt_id"]) is int


@pytest.mark.parametrize(
    ("limit", "timeout"), [({}, 5), ({"call_seconds": 0.25}, 0.25)], ids=["default", "given"]
)
def test_a_call_may_take_5_seconds_unless_the_caller_gives_a_limit(
    short_tmp, monkeypatch, limit, timeout
):
    timeouts = []

    def call(*args, **kwargs):
        timeouts.append(kwargs["timeout"])
        return {"ok": True}

    monkeypatch.setattr(worker_server, "call", call)
    env = {"EVALWRIGHT_BRIDGE_TOKEN": FAKE_TOKEN, "EVALWRIGHT_ATTEMPT_ID": str(ATTEMPT)}
    server = worker_server.server_from_env(load(short_tmp), env, **limit)
    server.serve(io.BytesIO(json.dumps(report(5, "x")).encode() + b"\n"), io.BytesIO())
    assert timeouts == [timeout]


def test_calls_may_start_for_2_seconds_after_stdin_ends():
    assert worker_server.DRAIN_SECONDS == 2  # the tests of what it does replace it


def test_a_status_reaches_the_daemon(run, daemon):
    result = run(report(5, "reading"), token=daemon.token)
    [response] = result.responses
    assert response["id"] == 5
    assert "isError" not in response["result"]
    assert daemon.statuses == {ATTEMPT: "reading"}
    assert (result.code, result.err) == (0, "")


def test_a_second_status_replaces_the_first(run, daemon):
    run(report(5, "one"), token=daemon.token)
    assert daemon.statuses == {ATTEMPT: "one"}
    run(report(5, "two"), report(6, "three"), token=daemon.token)
    assert daemon.statuses == {ATTEMPT: "three"}


@pytest.mark.parametrize(
    ("text", "error"),
    [("x" * 201, TOO_LONG), (None, NOT_REPORTED), (5, NOT_REPORTED)],
    ids=["201-characters", "null", "number"],
)
def test_a_refused_text_is_a_tool_error_and_changes_nothing(run, daemon, text, error):
    run(report(5, "kept"), token=daemon.token)
    [refused] = run(report(5, text), token=daemon.token).responses
    assert_tool_error(refused, error)
    assert daemon.statuses == {ATTEMPT: "kept"}


def test_a_status_of_200_characters_after_a_refused_one_succeeds(run, daemon):
    longest = "é" * 200
    refused, accepted = run(report(5, "x" * 201), report(6, longest), token=daemon.token).responses
    assert_tool_error(refused, TOO_LONG)
    assert accepted["id"] == 6
    assert "isError" not in accepted["result"]
    assert daemon.statuses == {ATTEMPT: longest}


def test_a_revoked_token_is_a_tool_error(run, daemon):
    daemon.revoke()
    result = run(report(5, "late"), LIST, token=daemon.token)  # it checks for the token's text
    refused, listed = result.responses
    assert_tool_error(refused)
    assert listed["result"]["tools"]
    assert result.err == ""
    assert daemon.statuses == {}


def test_another_attempts_id_is_a_tool_error(run, daemon):
    [refused] = run(report(5, "x"), token=daemon.token, attempt_id="42").responses
    assert_tool_error(refused)
    assert daemon.statuses == {}


MARKER = "MARKER"


def _response(**fields) -> bytes:
    return json.dumps({"rpc": "2.0", "api": 1, "id": 1} | fields).encode() + b"\n"


def _refusal(code: int) -> bytes:
    text = f"{MARKER} {FAKE_TOKEN}: run evalwright daemon"
    return _response(error={"code": code, "message": text, "data": {"hint": text}})


def _stale_socket(path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(path))
    return nullcontext()


def _answering(answer):
    return lambda path: fake_daemon(path, answer)


@pytest.mark.parametrize(
    ("daemon_at", "call_seconds"),
    [
        # None is the default limit. These fail before it, so what fails them is the daemon.
        pytest.param(lambda path: nullcontext(), None, id="no-socket"),
        pytest.param(_stale_socket, None, id="stale-socket"),
        pytest.param(full_daemon, STUCK_SECONDS, id="full-backlog"),
        pytest.param(_answering(silent), STUCK_SECONDS, id="silent"),
        pytest.param(_answering(dripping), STUCK_SECONDS, id="dripping"),
        pytest.param(_answering(endless), None, id="endless"),
        pytest.param(_answering(saying(b"")), None, id="closed"),
        pytest.param(_answering(saying(MARKER.encode() + b"\n")), None, id="not-json"),
        pytest.param(_answering(saying(b"[" * 200_000 + b"\n")), None, id="nested-too-deeply"),
        pytest.param(_answering(saying(_refusal(1002))), None, id="package-error"),
        pytest.param(_answering(saying(_refusal(-32602))), None, id="json-rpc-error"),
        pytest.param(_answering(saying(_refusal(1999))), None, id="unknown-error"),
        pytest.param(_answering(saying(_response(result={"ok": MARKER}))), None, id="not-ok"),
    ],
)
def test_a_failed_call_tells_nothing_and_the_server_keeps_serving(
    run, short_tmp, daemon_at, call_seconds
):
    home = short_tmp / MARKER
    home.mkdir()
    with daemon_at(home / "evalwright.sock"):
        result = run(report(5, "x"), LIST, home=home, call_seconds=call_seconds)
    refused, listed = result.responses
    assert_tool_error(refused)
    assert listed["result"]["tools"]
    assert (result.code, result.err) == (0, "")


def test_a_connect_that_is_denied_tells_nothing(run, monkeypatch):
    def connect(self, address):
        raise PermissionError(13, MARKER)

    monkeypatch.setattr(socket.socket, "connect", connect)
    result = run(report(5, "x"))
    assert_tool_error(result.responses[0])
    assert (result.code, result.err) == (0, "")


def test_a_text_nested_to_any_depth_does_not_stop_the_server(run):
    start = b'{"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": '
    start += b'{"name": "report_status", "arguments": {"text": '
    lines = [start + b"[" * n + b"]" * n + b"}}}" for n in (*range(100, 12_000, 100), 100_000)]
    *refused, listed = run(*lines, LIST).responses
    assert len(refused) == len(lines)
    for response in refused:
        assert "error" in response or response["result"]["isError"] is True
    assert listed["result"]["tools"]


# The command


def test_a_stdout_that_cannot_be_written_ends_it(short_tmp):
    class Closed(io.BytesIO):
        def write(self, data):
            raise BrokenPipeError(32, "Broken pipe")

    server = worker_server.WorkerServer(load(short_tmp), ATTEMPT, FAKE_TOKEN)
    with pytest.raises(BrokenPipeError):
        server.serve(io.BytesIO(json.dumps(LIST).encode() + b"\n"), Closed())


def test_a_failed_read_is_raised_after_the_answers(short_tmp):
    class Broken(io.BytesIO):
        def readline(self, size=-1):
            line = super().readline(size)
            if not line:
                raise OSError(5, "Input/output error")
            return line

    server = worker_server.WorkerServer(load(short_tmp), ATTEMPT, FAKE_TOKEN)
    stdout = io.BytesIO()
    with pytest.raises(OSError, match="Input/output error"):
        server.serve(Broken(json.dumps(LIST).encode() + b"\n"), stdout)
    assert json.loads(stdout.getvalue())["id"] == "list"


def padded_reports(count, size):
    """The lines of ``count`` requests, with IDs from 0 and a little more than ``size`` bytes."""
    lines = []
    for id_ in range(count):
        message = report(id_, "x")
        message["params"]["_meta"] = {"padding": "x" * size}
        lines.append(json.dumps(message).encode() + b"\n")
    return b"".join(lines)


def send_until_blocked(fd, data, at_least):
    """Write ``data`` to a pipe until nobody reads it any more. Returns how much was accepted.

    The reader has all the time it needs for the first ``at_least`` bytes, which it must accept.
    Only after them does a short pause mean that it has stopped reading.
    """
    os.set_blocking(fd, False)
    sent = 0
    while sent < len(data):
        patience = WAIT_SECONDS if sent < at_least else 0.25
        if not select.select([], [fd], [], patience)[1]:
            break
        sent += os.write(fd, data[sent : sent + 65_536])
    os.set_blocking(fd, True)
    assert sent >= at_least
    return sent


@pytest.fixture
def serving(short_tmp):
    """The server, answering in a thread what is written to the pipe ``stdin``."""
    server = worker_server.WorkerServer(load(short_tmp), ATTEMPT, FAKE_TOKEN)
    read_end, write_end = os.pipe()
    with open(read_end, "rb") as stdin, open(write_end, "wb", buffering=0) as sender:
        stdout = io.BytesIO()
        thread = threading.Thread(target=server.serve, args=(stdin, stdout), daemon=True)
        thread.start()
        yield SimpleNamespace(stdin=sender, stdout=stdout, thread=thread)
        sender.close()
        thread.join(WAIT_SECONDS)


def test_a_full_queue_sees_the_end_of_stdin_when_the_call_has_ended(monkeypatch, serving):
    made = []
    closed = threading.Event()

    def call(*args, **kwargs):  # to a daemon that never answers
        made.append(args)
        closed.wait(WAIT_SECONDS)  # however long a busy machine takes to fill the pipe
        threading.Event().wait(0.2)
        raise ClientError("out of time")

    monkeypatch.setattr(worker_server, "call", call)
    monkeypatch.setattr(worker_server, "DRAIN_SECONDS", 0)
    data = padded_reports(6000, 1000)
    sent = send_until_blocked(serving.stdin.fileno(), data, worker_server.MAX_QUEUED_BYTES)
    assert sent < len(data)
    # Each of the dozens of requests that the pipe still holds would take a call of its own.
    serving.stdin.close()
    closed.set()
    serving.thread.join(2 * WAIT_SECONDS)
    assert not serving.thread.is_alive(), "the end of stdin was not seen"
    assert len(serving.stdout.getvalue().splitlines()) == len(data[:sent].splitlines())
    assert len(made) < 10


def test_empty_lines_fill_the_queue_too(monkeypatch, serving):
    answered = threading.Event()

    def call(*args, **kwargs):
        answered.wait(WAIT_SECONDS)
        return {"ok": True}

    monkeypatch.setattr(worker_server, "call", call)
    monkeypatch.setattr(worker_server, "MAX_QUEUED_BYTES", 10_000)
    data = padded_reports(1, 1) + b"\n" * 1_000_000
    sent = send_until_blocked(serving.stdin.fileno(), data, worker_server.MAX_QUEUED_BYTES)
    answered.set()
    assert sent < len(data)


@pytest.mark.parametrize(
    "env",
    [
        {"token": None},
        {"token": ""},
        {"attempt_id": None},
        {"attempt_id": ""},
        {"attempt_id": FAKE_TOKEN},  # the two mixed up
    ],
    ids=repr,
)
@pytest.mark.parametrize("flags", [[], ["--debug"]], ids=["plain", "debug"])
def test_a_missing_or_wrong_variable_stops_it_at_start(run, env, flags):
    result = run(LIST, **env, flags=flags)
    assert (result.code, result.responses) == (1, [])
    assert result.err.splitlines()[-1].startswith("evalwright: EVALWRIGHT_")
    if not flags:
        assert len(result.err.splitlines()) == 1


@pytest.mark.parametrize("position", [0, 1, 2])
def test_the_home_flag_is_taken_at_every_position(position):
    argv = ["mcp", "worker"]
    argv[position:position] = ["--home", "/x/h"]
    assert build_parser().parse_args(argv).home == Path("/x/h")


def test_a_server_name_is_required(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["mcp"])
    assert exc.value.code == 2


COMMAND = ["-m", "evalwright.cli.main"]

# The same, but a call to the daemon may take only 0.25 seconds, and none starts after stdin ends.
# It takes a program to say so: the command has no option or variable that the harness could use.
HURRIED_COMMAND = [
    "-c",
    """
import sys
from functools import partial
from evalwright.cli import main
from evalwright.mcp import worker_server
main.server_from_env = partial(main.server_from_env, call_seconds=0.25)
worker_server.DRAIN_SECONDS = 0
sys.exit(main.main())
""",
]


@pytest.fixture
def process(request, short_tmp):
    """The command, running in a process of its own. A parameter replaces ``COMMAND``."""
    command = getattr(request, "param", COMMAND)
    env = os.environ | {
        "EVALWRIGHT_BRIDGE_TOKEN": FAKE_TOKEN,
        "EVALWRIGHT_ATTEMPT_ID": str(ATTEMPT),
    }
    process = subprocess.Popen(
        [sys.executable, *command, "--home", str(short_tmp), "mcp", "worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        yield process
    finally:
        process.kill()
        process.communicate()


def test_the_process_answers_each_request_at_once_and_exits_0_when_stdin_closes(process):
    for message in (INITIALIZE, LIST):
        process.stdin.write(json.dumps(message).encode() + b"\n")
        process.stdin.flush()
        readable, _, _ = select.select([process.stdout], [], [], WAIT_SECONDS)
        assert readable, "no answer while stdin is open"
        response = json.loads(process.stdout.readline())
        assert (response["jsonrpc"], response["id"]) == ("2.0", message["id"])
        assert "result" in response
    out, err = process.communicate(timeout=WAIT_SECONDS)  # it closes stdin
    assert (process.returncode, out, err) == (0, b"", b"")


@pytest.mark.parametrize("process", [HURRIED_COMMAND], indirect=True, ids=["hurried"])
def test_the_process_exits_0_soon_after_stdin_closes_during_a_call(short_tmp, process):
    ids = list(range(240))  # one after the other, their calls would take a minute
    with fake_daemon(short_tmp / "evalwright.sock", silent) as daemon:
        for id_ in ids:
            process.stdin.write(json.dumps(report(id_, "x")).encode() + b"\n")
        process.stdin.flush()
        assert daemon.asked.wait(WAIT_SECONDS), "the call was not made"
        out, err = process.communicate(timeout=WAIT_SECONDS)  # it closes stdin
    assert (process.returncode, err) == (0, b"")
    responses = [json.loads(line) for line in out.splitlines()]
    assert [response["id"] for response in responses] == ids
    for response in responses:
        assert_tool_error(response)


def test_a_stuck_daemon_blocks_the_sender_and_no_accepted_request_is_lost(short_tmp, process):
    works_again = threading.Event()

    def answer(daemon, conn):
        works_again.wait(WAIT_SECONDS)
        conn.sendall(_response(result={"ok": True}))

    data = padded_reports(500, 100_000)  # 50 MB
    with fake_daemon(short_tmp / "evalwright.sock", answer):
        accepted = send_until_blocked(process.stdin.fileno(), data, worker_server.MAX_QUEUED_BYTES)
        works_again.set()
        assert accepted < 5 * 1_048_576
        end = data.index(b"\n", accepted - 1) + 1  # of the request that is only partly sent
        out, err = process.communicate(data[accepted:end], timeout=WAIT_SECONDS)
    assert (process.returncode, err) == (0, b"")
    responses = [json.loads(line) for line in out.splitlines()]
    assert [response["id"] for response in responses] == list(range(data[:end].count(b"\n")))
    assert all("result" in response for response in responses)


def test_the_process_ends_when_its_stdout_is_closed_and_stdin_is_not(process):
    message = json.dumps(LIST).encode() + b"\n"
    process.stdin.write(message)
    process.stdin.flush()
    assert process.stdout.readline()
    process.stdout.close()
    process.stdin.write(message)
    process.stdin.flush()
    assert process.wait(WAIT_SECONDS) > 0  # it would be negative if Python aborted
    assert b"Broken pipe" in process.stderr.read()
