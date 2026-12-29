"""``evalwright mcp worker``: the stdio MCP server that lets a harness report to the daemon.

The harness starts it, writes one JSON-RPC message per line to its stdin and reads the responses
from its stdout. Each tool call becomes one call to the daemon, made with the attempt's bridge
token (SPEC.md#identities-and-scopes). Nothing but responses is written to stdout, and the token
is written nowhere except to the daemon's socket.
"""

import json
import select
import threading
import time
from collections import deque
from collections.abc import Mapping
from typing import BinaryIO

from evalwright import __version__
from evalwright.cli.client import ClientError, call
from evalwright.config.load import Config
from evalwright.core.errors import EvalwrightError
from evalwright.daemon.rpc import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    read_line,
)
from evalwright.daemon.server import MAX_STATUS_CHARS

PROTOCOL_VERSION = "2025-06-18"
TOKEN_VARIABLE = "EVALWRIGHT_BRIDGE_TOKEN"
ATTEMPT_VARIABLE = "EVALWRIGHT_ATTEMPT_ID"

CALL_SECONDS = 5.0
"""How long one call to the daemon may take. Only tests pass another limit: the harness can't."""

DRAIN_SECONDS = 2.0
"""How long after stdin ends a call that is still waiting its turn may start."""

MAX_QUEUED_BYTES = 2 * 1_048_576
"""How much input may wait its turn before no more is read. The last line may go over it."""

# What the harness's model reads when a status isn't reported. It reads nothing else about it: no
# path, no command, no token and no text from the daemon.
_TOO_LONG = f"The text is too long: the limit is {MAX_STATUS_CHARS} characters."
_NOT_REPORTED = "The status could not be reported. Go on without it."

_REPORT_STATUS = {
    "name": "report_status",
    "description": (
        "Report what you are doing now, in one short line of at most 200 characters. "
        "It replaces the status you reported before."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"text": {"type": "string", "description": "The status"}},
        "required": ["text"],
    },
}


class BridgeError(Exception):
    """The server can't start. The message never holds a variable's value."""


class _RequestError(Exception):
    """A request that gets a JSON-RPC error."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(code, message)
        self.code = code
        self.message = message


class _Queue:
    """The lines of ``stdin`` that wait for their answer, from one thread to another."""

    def __init__(self, stdin: BinaryIO) -> None:
        self._stdin = stdin
        self._lines: deque[bytes | None] = deque()
        self._bytes = 0
        self._changed = threading.Condition()

    def put(self, line: bytes | None) -> None:
        """Add a line, or None for the end."""
        with self._changed:
            self._lines.append(line)
            self._bytes += _size(line)
            self._changed.notify_all()

    def get(self) -> bytes | None:
        with self._changed:
            self._changed.wait_for(lambda: self._lines)
            line = self._lines.popleft()
            self._bytes -= _size(line)
            self._changed.notify_all()
            return line

    def wait_for_room(self) -> None:
        """Return when the next line may be read. A full queue checks again after each ``get``.

        The limit doesn't count once the sender has closed its end: what is left in the pipe is
        little then, and the end of ``stdin`` comes only after it.
        """
        with self._changed:
            self._changed.wait_for(
                lambda: self._bytes < MAX_QUEUED_BYTES or _sender_is_gone(self._stdin)
            )


class WorkerServer:
    """Answers the MCP messages of one attempt's harness. The daemon is the one of ``config``."""

    def __init__(
        self, config: Config, attempt_id: int, token: str, *, call_seconds: float = CALL_SECONDS
    ) -> None:
        self._config = config
        self._attempt_id = attempt_id
        self._token = token
        self._call_seconds = call_seconds
        self._stdin_ended_at: float | None = None

    def serve(self, stdin: BinaryIO, stdout: BinaryIO) -> None:
        """Answer one message at a time until ``stdin`` ends and every request has its answer.

        A second thread reads, so that the end of ``stdin`` is seen while a call waits for the
        daemon. After it, no call starts later than ``DRAIN_SECONDS``: with a stuck daemon, each
        of those still waiting would take its own ``call_seconds``. That thread stops reading
        while ``MAX_QUEUED_BYTES`` wait for their answer, which slows the sender down.

        A failed write is raised at once, even if the second thread is blocked in a read. It then
        still holds the lock of ``stdin``, so nothing else may read or close ``stdin``.
        """
        lines = _Queue(stdin)
        failures: list[BaseException] = []

        def read_all() -> None:
            try:
                while True:
                    lines.wait_for_room()
                    line = read_line(stdin)
                    if line is None:
                        break
                    lines.put(line)
            except BaseException as error:  # raised again below, in the caller's thread
                failures.append(error)
            finally:
                self._stdin_ended_at = time.monotonic()
                lines.put(None)

        threading.Thread(target=read_all, daemon=True).start()
        while (line := lines.get()) is not None:
            response = self._answer(line)
            if response is not None:
                stdout.write(json.dumps(response, allow_nan=False).encode() + b"\n")
                stdout.flush()
        if failures:
            raise failures[0]

    def _answer(self, line: bytes) -> dict[str, object] | None:
        """The response to one line, or None for a notification."""
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):  # RecursionError: nested too deeply
            return _error(None, PARSE_ERROR, "the message is not valid UTF-8 JSON")
        if not isinstance(message, dict):
            return _error(None, INVALID_REQUEST, "the message is not a JSON object")
        request_id, method = message.get("id"), message.get("method")
        if "id" in message and type(request_id) not in (str, int):  # True is an int too
            return _error(None, INVALID_REQUEST, "id is not a string or an integer")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return _error(request_id, INVALID_REQUEST, "the message is not a JSON-RPC 2.0 request")
        if "id" not in message:
            return None
        try:
            result = self._result(method, message.get("params"))
        except _RequestError as error:
            return _error(request_id, error.code, error.message)
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _result(self, method: str, params: object) -> dict[str, object]:
        match method:
            case "initialize":
                return {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "evalwright", "version": __version__},
                }
            case "ping":
                return {}
            case "tools/list":
                return {"tools": [_REPORT_STATUS]}
            case "tools/call":
                return self._call_tool(params)
        raise _RequestError(METHOD_NOT_FOUND, "method not found")

    def _call_tool(self, params: object) -> dict[str, object]:
        if not isinstance(params, dict) or params.get("name") != _REPORT_STATUS["name"]:
            raise _RequestError(INVALID_PARAMS, "unknown tool")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise _RequestError(INVALID_PARAMS, "arguments is not an object")
        return self._report_status(arguments.get("text"))

    def _report_status(self, text: object) -> dict[str, object]:
        """Send the status. The daemon checks that ``text`` is a string: here it may be anything."""
        if isinstance(text, str) and len(text) > MAX_STATUS_CHARS:
            return _tool_error(_TOO_LONG)
        ended_at = self._stdin_ended_at
        if ended_at is not None and time.monotonic() - ended_at > DRAIN_SECONDS:
            return _tool_error(_NOT_REPORTED)
        params = {"attempt_id": self._attempt_id, "text": text, "auth": {"token": self._token}}
        try:
            result = call(
                "worker.report_status", params, config=self._config, timeout=self._call_seconds
            )
        except (EvalwrightError, ClientError):
            return _tool_error(_NOT_REPORTED)
        if result.get("ok") is not True:
            return _tool_error(_NOT_REPORTED)
        return _tool_result("status reported")


def server_from_env(
    config: Config, env: Mapping[str, str], *, call_seconds: float = CALL_SECONDS
) -> WorkerServer:
    """The server for the attempt and the bridge token in ``env``. Raises ``BridgeError``."""
    hint = "the harness must start this command with the env in run/mcp.json"
    token = env.get(TOKEN_VARIABLE)
    if not token:
        raise BridgeError(f"{TOKEN_VARIABLE} is not set: {hint}")
    try:
        attempt_id = int(env.get(ATTEMPT_VARIABLE, ""))
    except ValueError:
        # "from None": the original message quotes the value, and --debug would print it.
        raise BridgeError(f"{ATTEMPT_VARIABLE} is not an integer: {hint}") from None
    return WorkerServer(config, attempt_id, token, call_seconds=call_seconds)


def _size(line: bytes | None) -> int:
    return 0 if line is None else len(line) + 1  # its newline, so that empty lines count too


def _sender_is_gone(stream: BinaryIO) -> bool:
    """Whether the other end of a pipe or socket is closed, even if there is still data to read."""
    try:
        fd = stream.fileno()
    except OSError:  # it is no real file
        return False
    poll = select.poll()
    poll.register(fd, select.POLLHUP)
    return any(events & select.POLLHUP for _, events in poll.poll(0))


def _tool_result(text: str) -> dict[str, object]:
    return {"content": [{"type": "text", "text": text}]}


def _tool_error(text: str) -> dict[str, object]:
    return _tool_result(text) | {"isError": True}


def _error(request_id: object, code: int, message: str) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
