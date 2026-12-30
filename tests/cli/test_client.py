"""The socket client and its exit codes (FR-6a), against a fake server under ``short_tmp``."""

import json
import socket
import threading

import pytest
from fake_daemon import MIB, dripping, endless, fake_daemon, full_daemon, saying, silent

from evalwright.cli import main as main_module
from evalwright.cli.client import ClientError, DaemonNotRunningError, call
from evalwright.cli.main import main
from evalwright.config.load import load
from evalwright.config.schema import ConfigError
from evalwright.core.errors import ErrorCode, EvalwrightError

WAIT_SECONDS = 30  # far longer than anything here takes


@pytest.fixture
def serve(short_tmp):
    """Answer one connection on the home's socket with ``answer``, sent as it is.

    Returns a function that waits for the client to leave and gives every byte it sent.
    """
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.settimeout(WAIT_SECONDS)
    threads = []

    def run(answer: bytes):
        received = []

        def answer_one():
            conn, _ = listener.accept()
            conn.settimeout(WAIT_SECONDS)
            with conn, conn.makefile("rb") as stream:
                received.append(stream.readline())
                conn.sendall(answer)
                conn.shutdown(socket.SHUT_WR)
                received.append(stream.read())

        listener.bind(str(short_tmp / "evalwright.sock"))
        listener.listen()
        thread = threading.Thread(target=answer_one, daemon=True)
        thread.start()
        threads.append(thread)

        def sent() -> bytes:
            thread.join(WAIT_SECONDS)
            assert not thread.is_alive()
            return b"".join(received)

        return sent

    yield run
    for thread in threads:
        thread.join(WAIT_SECONDS)
    listener.close()


@pytest.fixture
def run_main(short_tmp, monkeypatch):
    """Run ``main`` with a command whose handler only calls the daemon."""

    def handler(args):
        call("daemon.ping", {}, home=args.home)
        return 0

    monkeypatch.setattr(main_module, "_cmd_version", handler)
    return lambda *flags: main(["version", "--home", str(short_tmp), *flags])


def _leave_stale_socket(home):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(home / "evalwright.sock"))


def _response(**fields) -> bytes:
    return json.dumps({"rpc": "2.0", "api": 1, "id": 1} | fields).encode() + b"\n"


def _error(code: int, **fields) -> bytes:
    return _response(error={"code": code, "message": "it was refused"} | fields)


def _one_line(capsys) -> str:
    out, err = capsys.readouterr()
    assert out == ""
    assert len(err.splitlines()) == 1
    assert "Traceback" not in err
    return err


def test_it_sends_one_request_line_and_returns_the_result(short_tmp, serve):
    result = {"items": [1, {"a": None}], "text": "é\n"}
    sent = serve(_response(result=result))
    params = {"task_id": 7, "note": "two\nlines"}
    assert call("task.show", params, home=short_tmp) == result
    line = sent()
    assert line.endswith(b"\n")
    assert line.count(b"\n") == 1
    request = json.loads(line)
    assert request.pop("id") is not None  # without one it would be a notification
    assert request == {"rpc": "2.0", "api": 1, "method": "task.show", "params": params}


def test_it_takes_a_loaded_config(short_tmp, serve):
    serve(_response(result={"ok": True}))
    assert call("daemon.ping", {}, config=load(short_tmp)) == {"ok": True}


def test_the_default_home_is_in_the_user_home(short_tmp, monkeypatch):
    monkeypatch.setenv("HOME", str(short_tmp))
    with pytest.raises(DaemonNotRunningError) as caught:
        call("daemon.ping", {})
    assert f"{short_tmp}/evalwright/evalwright.sock" in str(caught.value)


@pytest.mark.parametrize("stale", [False, True], ids=["no-socket", "stale-socket"])
def test_no_daemon_is_exit_3(short_tmp, run_main, capsys, stale):
    if stale:
        _leave_stale_socket(short_tmp)
    with pytest.raises(DaemonNotRunningError) as caught:
        call("daemon.ping", {}, home=short_tmp)
    assert caught.value.exit_code == 3
    assert run_main() == 3
    hint = "start one with evalwright daemon --foreground and the same home"
    assert _one_line(capsys).rstrip("\n").endswith(f": {hint}")


def test_debug_shows_the_stack_trace(run_main, capsys):
    assert run_main("--debug") == 3
    err = capsys.readouterr().err
    assert "Traceback" in err
    assert err.splitlines()[-1].startswith("evalwright: no daemon is running")


@pytest.mark.parametrize("given", ["home", "config"])
def test_a_too_long_socket_path_is_refused_before_connecting(short_tmp, monkeypatch, given):
    connected = []
    monkeypatch.setattr(socket.socket, "connect", lambda self, address: connected.append(address))
    home = short_tmp / ("h" * 120)
    home.mkdir()
    with pytest.raises(ConfigError) as caught:
        call("daemon.ping", {}, **{given: load(home) if given == "config" else home})
    assert "socket:" in str(caught.value)
    assert connected == []


@pytest.mark.parametrize(
    ("code", "exit_code"),
    [(1001, 4), (1003, 4), (1004, 4), (1005, 4), (1006, 6), (1007, 7), (1013, 1), (-32601, 1)],
)
def test_an_error_response_sets_the_exit_code(serve, run_main, capsys, code, exit_code):
    serve(_error(code))
    assert run_main() == exit_code
    assert "it was refused" in _one_line(capsys)


def test_a_package_error_keeps_its_code_and_data(short_tmp, serve):
    data = {"check": "disk", "hint": "free some space"}
    serve(_error(1010, data=data))
    with pytest.raises(EvalwrightError) as caught:
        call("task.add", {}, home=short_tmp)
    assert caught.value.code is ErrorCode.PREFLIGHT_FAILED
    assert caught.value.message == "it was refused"
    assert caught.value.data == data


def test_a_json_rpc_error_has_its_code_and_message(short_tmp, serve):
    serve(_error(-32602))
    with pytest.raises(ClientError) as caught:
        call("task.add", {}, home=short_tmp)
    assert (caught.value.code, caught.value.message) == (-32602, "it was refused")
    assert caught.value.exit_code == 1
    assert str(caught.value) == (
        "the daemon refused the call: it was refused (-32602): "
        "it may be another version of evalwright, so restart it"
    )


def test_a_failure_without_an_answer_has_no_code(short_tmp):
    with pytest.raises(DaemonNotRunningError) as caught:
        call("task.add", {}, home=short_tmp)
    assert (caught.value.code, caught.value.message) == (None, None)


def test_the_hint_of_an_error_is_printed(serve, run_main, capsys):
    serve(_error(1010, data={"hint": "free some space"}))
    assert run_main() == 1
    assert _one_line(capsys) == "evalwright: it was refused: free some space\n"


def test_a_line_break_in_an_error_message_stays_on_one_line(serve, run_main, capsys):
    serve(_error(1006, message="no such\ntask"))
    assert run_main() == 6
    assert "no such\\ntask" in _one_line(capsys)


@pytest.mark.parametrize(
    "answer",
    [
        b"",
        b"not json\n",
        b"\xff\n",
        b"[]\n",
        b'{"rpc": "2.0", "api": 1, "id": 1}\n',
        b'{"rpc": "2.0", "api": 1, "id": 1, "result": 7}\n',
        b'{"rpc": "2.0", "api": 1, "id": 1, "error": "no"}\n',
        b'{"rpc": "2.0", "api": 1, "id": 1, "result": {',
        _error(1015),  # reserved: not one of the package's codes yet
    ],
)
def test_no_usable_answer_is_exit_1(serve, run_main, capsys, answer):
    serve(answer)
    assert run_main() == 1
    assert "daemon" in _one_line(capsys)


@pytest.mark.parametrize("body", [{"result": {}}, {"error": {"code": 1006, "message": "no"}}])
@pytest.mark.parametrize("api", [{"api": 2}, {"api": True}, {"api": 1.0}, {}], ids=str)
def test_an_answer_in_another_api_version_is_refused(short_tmp, serve, api, body):
    serve(json.dumps({"rpc": "2.0", "id": 1} | api | body).encode() + b"\n")
    with pytest.raises(ClientError, match="is not a JSON-RPC response"):
        call("daemon.ping", {}, home=short_tmp)


@pytest.mark.parametrize(
    "answer",
    [b"[" * 200_000 + b"\n", b'{"rpc": "2.0", "api": 1, "id": 1, "result": ' + b"[" * 200_000],
    ids=["array", "in-a-response"],
)
def test_an_answer_nested_too_deeply_is_refused(short_tmp, serve, answer):
    serve(answer)
    with pytest.raises(ClientError, match="is not a JSON-RPC response"):
        call("daemon.ping", {}, home=short_tmp)


def test_an_answer_of_16_mib_is_read_and_a_longer_one_refused(short_tmp):
    path = short_tmp / "evalwright.sock"
    line = _response(result={"ok": True})
    longest = line[:-1].ljust(16 * MIB - 1) + b"\n"
    with fake_daemon(path, saying(longest)):
        assert call("daemon.ping", {}, home=short_tmp) == {"ok": True}
    path.unlink()
    with fake_daemon(path, saying(b" " + longest)):
        with pytest.raises(ClientError, match="is not a JSON-RPC response"):
            call("daemon.ping", {}, home=short_tmp)


def test_the_rest_of_a_too_long_answer_is_not_read(short_tmp):
    with fake_daemon(short_tmp / "evalwright.sock", endless) as daemon:
        with pytest.raises(ClientError, match="is not a JSON-RPC response") as caught:
            call("daemon.ping", {}, home=short_tmp)
    assert daemon.sent < 32 * MIB  # more than was read: some of it is in the socket's buffer
    text = str(caught.value)
    assert "the daemon's answer is not a JSON-RPC response: it is longer than 16 MiB" in text
    assert "restart" not in text


@pytest.mark.parametrize("answer", [silent, dripping])
def test_a_daemon_that_does_not_answer_in_time_is_an_error(short_tmp, answer):
    with fake_daemon(short_tmp / "evalwright.sock", answer):
        with pytest.raises(ClientError, match="in time") as caught:
            call("daemon.ping", {}, home=short_tmp, timeout=0.2)
    assert len(str(caught.value).splitlines()) == 1


def test_a_request_that_is_not_read_in_time_is_an_error(short_tmp):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(short_tmp / "evalwright.sock"))
        listener.listen()
        with pytest.raises(ClientError, match="in time"):
            call("daemon.ping", {"text": "x" * 8 * MIB}, home=short_tmp, timeout=0.2)


def test_a_full_backlog_is_an_error(short_tmp):
    with full_daemon(short_tmp / "evalwright.sock"):
        with pytest.raises(ClientError) as caught:
            call("daemon.ping", {}, home=short_tmp, timeout=0.2)
    assert len(str(caught.value).splitlines()) == 1


@pytest.mark.parametrize("full_for", [2, None], ids=["for-a-while", "for-ever"])
def test_with_a_time_limit_it_waits_for_room_in_the_backlog(
    short_tmp, serve, monkeypatch, full_for
):
    connect, attempts = socket.socket.connect, []

    def full_at_first(self, address):  # as on Linux
        attempts.append(address)
        if full_for is None or len(attempts) <= full_for:
            raise BlockingIOError(11, "Resource temporarily unavailable")
        connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", full_at_first)
    if full_for is None:
        with pytest.raises(ClientError, match="in time"):
            call("daemon.ping", {}, home=short_tmp, timeout=0.2)
    else:
        serve(_response(result={"ok": True}))
        assert call("daemon.ping", {}, home=short_tmp, timeout=WAIT_SECONDS) == {"ok": True}
        assert len(attempts) == full_for + 1


def test_a_connect_that_fails_otherwise_is_exit_1(run_main, monkeypatch, capsys):
    def connect(self, address):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(socket.socket, "connect", connect)
    assert run_main() == 1
    assert "Permission denied" in _one_line(capsys)


def test_a_lost_connection_is_exit_1(short_tmp, run_main, monkeypatch, capsys):
    def sendall(self, data):
        raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(socket.socket, "sendall", sendall)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(short_tmp / "evalwright.sock"))
        listener.listen()
        assert run_main() == 1
    assert "Broken pipe" in _one_line(capsys)
