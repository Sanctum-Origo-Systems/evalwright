"""The CLI's side of the daemon's API: one call per connection, and what each failure means."""

import json
import os
import socket
import sys
from pathlib import Path

from evalwright import API_VERSION
from evalwright.config.load import Config, load, socket_path_ok
from evalwright.config.schema import ConfigError
from evalwright.core.errors import ErrorCode, EvalwrightError

DEFAULT_HOME = "~/evalwright"


class ClientError(Exception):
    """A call failed for a reason that has no ``ErrorCode``.

    The message says what failed, then how to fix it.
    """

    exit_code = 1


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
) -> dict[str, object]:
    """Call a method of the daemon and return its ``result``.

    The daemon is the one of ``config``, or else of ``home``, or else of ``~/evalwright``.

    Raises ``EvalwrightError`` if the daemon answers with one of the package's error codes,
    ``DaemonNotRunningError`` if there is no daemon, ``ConfigError`` if the config is wrong or
    its socket path too long, and ``ClientError`` for any other failure.
    """
    if config is None:
        config = load_config(Path(DEFAULT_HOME).expanduser() if home is None else home)
    else:
        _check_socket_path(config)
    # The daemon's name for the version member is "rpc" (see daemon/rpc.py), not "jsonrpc".
    request = {"rpc": "2.0", "api": API_VERSION, "id": 1, "method": method, "params": params}
    return _result(_exchange(config.socket_path(), json.dumps(request).encode() + b"\n"))


def _check_socket_path(config: Config) -> None:
    check = socket_path_ok(config.socket_path(), sys.platform)
    if not check.ok:
        raise ConfigError(f"config: {check.hint}")


def _exchange(path: Path, request: bytes) -> bytes:
    """Send one line to the socket at ``path`` and return the line that comes back."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        try:
            sock.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError) as error:
            raise DaemonNotRunningError(
                f"no daemon is running on {path}: "
                "start one with evalwright daemon --foreground and the same --home"
            ) from error
        except OSError as error:
            raise ClientError(
                f"cannot connect to {path}: {error.strerror}: check that socket and its permissions"
            ) from error
        try:
            sock.sendall(request)
            with sock.makefile("rb") as stream:
                line = stream.readline()
        except OSError as error:
            raise ClientError(
                f"lost the connection to the daemon: {error.strerror}: "
                "check the daemon's output, then try again"
            ) from error
    if not line:
        raise ClientError(
            "the daemon closed the connection without an answer: "
            "check the daemon's output, then try again"
        )
    return line


def _result(line: bytes) -> dict[str, object]:
    """The ``result`` in a response line. Raises the error that the line holds instead."""
    try:
        response = json.loads(line)
    except ValueError:
        response = None
    api = response.get("api") if isinstance(response, dict) else None
    if type(api) is not int or api != API_VERSION:  # in Python True == 1 and 1.0 == 1
        response = None
    match response:
        case {"error": {"code": int(code), "message": str(message), **rest}}:
            raise _error(code, message, rest.get("data"))
        case {"result": dict(result)}:
            return result
    raise ClientError(
        "the daemon's answer is not a JSON-RPC response: "
        "it may be another version of evalwright, so restart it"
    )


def _error(code: int, message: str, data: object) -> Exception:
    try:
        known = ErrorCode(code)
    except ValueError:  # JSON-RPC's own, or from a newer daemon
        return ClientError(
            f"the daemon refused the call: {message} ({code}): "
            "it may be another version of evalwright, so restart it"
        )
    return EvalwrightError(known, message, data if isinstance(data, dict) else None)
