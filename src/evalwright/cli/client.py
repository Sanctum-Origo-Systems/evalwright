"""The CLI's side of the daemon's API: one call per connection, and what each failure means."""

import json
import os
import socket
import sys
import time
from pathlib import Path

from evalwright import API_VERSION
from evalwright.config.load import Config, load, socket_path_ok
from evalwright.config.schema import ConfigError
from evalwright.core.errors import ErrorCode, EvalwrightError

DEFAULT_HOME = "~/evalwright"
HOME_VARIABLE = "EVALWRIGHT_HOME"
"""Names the home if ``--home`` isn't given. Only ``main`` reads it, never ``call``."""

MAX_ANSWER_BYTES = 16 * 1_048_576
"""The longest answer line, counting its newline."""

_PIECE_BYTES = 65_536  # how much of an answer is read at a time
_RETRY_SECONDS = 0.05  # the wait before connecting again to a daemon whose backlog is full

_CHECK_AND_RETRY = "check the daemon's output, then try again"
_NOT_A_RESPONSE = "the daemon's answer is not a JSON-RPC response"


class ClientError(Exception):
    """A call failed for a reason that has no ``ErrorCode``.

    The text says what failed, then how to fix it. If the daemon answered with a JSON-RPC error,
    ``code`` and ``message`` are the ones it sent. Otherwise both are None.
    """

    exit_code = 1

    def __init__(self, text: str, *, code: int | None = None, message: str | None = None) -> None:
        super().__init__(text)
        self.code = code
        self.message = message


class NoUsableAnswerError(ClientError):
    """The daemon gave no answer, or one that can't be used. It may have done what was asked.

    ``what`` is the first part of the text: what failed, without the hint.
    """

    def __init__(self, what: str, hint: str) -> None:
        super().__init__(f"{what}: {hint}")
        self.what = what


class DaemonNotRunningError(ClientError):
    """Nothing listens on the socket, or there is no socket."""

    exit_code = 3


def load_config(home: Path) -> Config:
    """The config of ``home``, whose socket path fits the platform. Raises ``ConfigError``."""
    if not os.path.exists(home):
        # With no config, the socket is the default one. Checked before load, which can't look
        # inside a home so long that the system refuses its path, and would report that instead.
        _check_socket_path(Config(home=home, data={}))
    try:
        config = load(home)
    except ConfigError as error:
        raise ConfigError(f"{error}: fix config.yaml or config.local.yaml in {home}") from error
    _check_socket_path(config)
    return config


def call(
    method: str,
    params: dict[str, object],
    *,
    config: Config | None = None,
    home: Path | None = None,
    timeout: float | None = None,
) -> dict[str, object]:
    """Call a method of the daemon and return its ``result``.

    The daemon is the one of ``config``, or else of ``home``, or else of ``~/evalwright``.

    ``timeout`` is how many seconds connecting, sending and reading the whole answer may take
    together. Without it, there is no limit.

    Raises ``EvalwrightError`` if the daemon answers with one of the package's error codes,
    ``DaemonNotRunningError`` if there is no daemon, ``ConfigError`` if the config is wrong or
    its socket path too long, ``NoUsableAnswerError`` if no usable answer came in time, and
    ``ClientError`` for any other failure.
    """
    if config is None:
        config = load_config(Path(DEFAULT_HOME).expanduser() if home is None else home)
    else:
        _check_socket_path(config)
    # The daemon's name for the version member is "rpc" (see daemon/rpc.py), not "jsonrpc".
    request = {"rpc": "2.0", "api": API_VERSION, "id": 1, "method": method, "params": params}
    return _result(_exchange(config.socket_path(), json.dumps(request).encode() + b"\n", timeout))


def _check_socket_path(config: Config) -> None:
    check = socket_path_ok(config.socket_path(), sys.platform)
    if not check.ok:
        raise ConfigError(f"config: {check.hint}")


def _exchange(path: Path, request: bytes, timeout: float | None) -> bytes:
    """Send one line to the socket at ``path`` and return the line that comes back."""
    deadline = None if timeout is None else time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        try:
            _connect(sock, path, deadline)
        except TimeoutError as error:
            raise _out_of_time() from error
        except (FileNotFoundError, ConnectionRefusedError) as error:
            raise DaemonNotRunningError(
                f"no daemon is running on {path}: "
                "start one with evalwright daemon --foreground and the same home"
            ) from error
        except OSError as error:
            raise ClientError(
                f"cannot connect to {path}: {error.strerror}: check that socket and its permissions"
            ) from error
        try:
            sock.settimeout(_remaining(deadline))
            sock.sendall(request)
            line = _read_answer(sock, deadline)
        except TimeoutError as error:
            raise _out_of_time() from error
        except OSError as error:
            raise NoUsableAnswerError(
                f"lost the connection to the daemon: {error.strerror}", _CHECK_AND_RETRY
            ) from error
    if not line:
        raise NoUsableAnswerError(
            "the daemon closed the connection without an answer", _CHECK_AND_RETRY
        )
    return line


def _connect(sock: socket.socket, path: Path, deadline: float | None) -> None:
    while True:
        sock.settimeout(_remaining(deadline))
        try:
            sock.connect(str(path))
            return
        except BlockingIOError:
            # With a time limit, Linux doesn't wait for room in a full backlog.
            if deadline is None:
                raise
        time.sleep(min(_RETRY_SECONDS, _remaining(deadline)))


def _read_answer(sock: socket.socket, deadline: float | None) -> bytes:
    """The first line that comes back, or what there is of it when the daemon closes."""
    line = bytearray()
    while len(line) < MAX_ANSWER_BYTES:
        sock.settimeout(_remaining(deadline))  # each time: it limits one recv(), not all of them
        piece = sock.recv(min(_PIECE_BYTES, MAX_ANSWER_BYTES - len(line)))
        end = piece.find(b"\n") + 1
        line += piece[:end] if end else piece
        if end or not piece:
            return bytes(line)
    raise NoUsableAnswerError(
        f"{_NOT_A_RESPONSE}: it is longer than {MAX_ANSWER_BYTES // 1_048_576} MiB",
        "this home holds too much for one answer, so use a new one",
    )


def _remaining(deadline: float | None) -> float | None:
    """The seconds until ``deadline``, more than 0. Raises ``TimeoutError`` if it has passed."""
    if deadline is None:
        return None
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _out_of_time() -> NoUsableAnswerError:
    return NoUsableAnswerError("the daemon did not answer in time", _CHECK_AND_RETRY)


def _result(line: bytes) -> dict[str, object]:
    """The ``result`` in a response line. Raises the error that the line holds instead."""
    try:
        response = json.loads(line)
    except Exception:  # whatever went wrong: one nested too deeply is a RecursionError
        response = None
    api = response.get("api") if isinstance(response, dict) else None
    if type(api) is not int or api != API_VERSION:  # in Python True == 1 and 1.0 == 1
        response = None
    match response:
        case {"error": {"code": int(code), "message": str(message), **rest}}:
            raise _error(code, message, rest.get("data"))
        case {"result": dict(result)}:
            return result
    raise NoUsableAnswerError(
        _NOT_A_RESPONSE, "it may be another version of evalwright, so restart it"
    )


def _error(code: int, message: str, data: object) -> Exception:
    try:
        known = ErrorCode(code)
    except ValueError:  # JSON-RPC's own, or from a newer daemon
        return ClientError(
            f"the daemon refused the call: {message} ({code}): "
            "it may be another version of evalwright, so restart it",
            code=code,
            message=message,
        )
    return EvalwrightError(known, message, data if isinstance(data, dict) else None)
