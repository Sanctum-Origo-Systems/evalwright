"""``evalwright mcp worker``: the stdio MCP server that lets a harness report to the daemon.

The harness starts it, writes one JSON-RPC message per line to its stdin and reads the responses
from its stdout. Each tool call becomes one call to the daemon, made with the attempt's bridge
token (SPEC.md#identities-and-scopes). Nothing but responses is written to stdout, and the token
is written nowhere except to the daemon's socket.
"""

import json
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

PROTOCOL_VERSION = "2025-06-18"
TOKEN_VARIABLE = "EVALWRIGHT_BRIDGE_TOKEN"
ATTEMPT_VARIABLE = "EVALWRIGHT_ATTEMPT_ID"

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


class WorkerServer:
    """Answers the MCP messages of one attempt's harness. The daemon is the one of ``config``."""

    def __init__(self, config: Config, attempt_id: int, token: str) -> None:
        self._config = config
        self._attempt_id = attempt_id
        self._token = token

    def serve(self, stdin: BinaryIO, stdout: BinaryIO) -> None:
        """Answer one message at a time until ``stdin`` ends."""
        while (line := read_line(stdin)) is not None:
            response = self._answer(line)
            if response is not None:
                stdout.write(json.dumps(response, allow_nan=False).encode() + b"\n")
                stdout.flush()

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
        """Send the status. The daemon checks ``text``, so it may be anything here."""
        params = {"attempt_id": self._attempt_id, "text": text, "auth": {"token": self._token}}
        try:
            result = call("worker.report_status", params, config=self._config)
        except EvalwrightError as error:
            return self._tool_error(f"{error.code.name}: {error.message}")
        except ClientError as error:
            return self._tool_error(str(error))
        if result.get("ok") is not True:
            return self._tool_error("the daemon did not confirm the status")
        return _tool_result("status reported")

    def _tool_error(self, text: str) -> dict[str, object]:
        # The text can come from the daemon. It never sends a token back, but this makes sure.
        return _tool_result(text.replace(self._token, "[token]")) | {"isError": True}


def server_from_env(config: Config, env: Mapping[str, str]) -> WorkerServer:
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
    return WorkerServer(config, attempt_id, token)


def _tool_result(text: str) -> dict[str, object]:
    return {"content": [{"type": "text", "text": text}]}


def _error(request_id: object, code: int, message: str) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
