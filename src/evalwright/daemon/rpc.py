"""The JSON-RPC protocol: reading lines, checking scope and calling handlers.

Nothing here knows about sockets, the store or the clock. The server reads each request with
``read_line`` and answers it with ``handle_line``.
"""

import json
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import BinaryIO

from evalwright import API_VERSION, SCHEMA_VERSION, __version__
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Identity, IdentityKind

# JSON-RPC's own codes. The package's are in ErrorCode.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

MAX_LINE_BYTES = 1_048_576
"""The longest request line, not counting its newline."""

_DISCARD_BYTES = 65_536  # how much of an oversized line is read, and dropped, at a time

Handler = Callable[[dict[str, object], Identity], object]
"""Takes the request's ``params`` (empty if absent) and the caller; returns the ``result``."""

_USER = frozenset({IdentityKind.USER})
_WORKER = frozenset({IdentityKind.WORKER})
_WORKER_BRIDGE = frozenset({IdentityKind.WORKER_BRIDGE})
_SIGNED_ONLY: frozenset[IdentityKind] = frozenset()

# SPEC.md#identities-and-scopes. It holds every method, built or not, so that a call outside the
# caller's scope is refused as such even before the method has a handler.
METHOD_SCOPES: dict[str, frozenset[IdentityKind]] = {
    "task.add": _USER,
    "task.list": _USER,
    "task.show": _USER,
    "task.cancel": _USER,
    "task.pin": _USER,
    "label.raise": _USER,
    "gate.list": _USER,
    "audit.get": _USER,
    "audit.verify": _USER,
    "clean.plan": _USER,
    "clean.run": _USER,
    "doctor.daemon": _USER,
    "eval.run": _USER,
    "eval.report": _USER,
    "daemon.ping": _USER,
    # These need a signature, which no identity kind stands for.
    "gate.decide": _SIGNED_ONLY,
    "label.lower": _SIGNED_ONLY,
    "worker.heartbeat": _WORKER,
    "worker.finish": _WORKER,
    "worker.report_status": _WORKER_BRIDGE,
    "note.propose": _WORKER_BRIDGE,
}


@dataclass(frozen=True)
class _Method:
    handler: Handler
    scopes: frozenset[IdentityKind]


_methods: dict[str, _Method] = {}


def register(name: str, handler: Handler, scopes: Iterable[IdentityKind]) -> None:
    """Add a method that the identity kinds in ``scopes`` may call.

    For a method in ``METHOD_SCOPES``, ``scopes`` replaces what the table says.
    """
    _methods[name] = _Method(handler, frozenset(scopes))


def dispatch(request: object, identity: Identity) -> dict[str, object]:
    """Answer one parsed request, made as ``identity``.

    Scope is checked before the handler is looked up, so a method the caller may not call is
    ``FORBIDDEN_SCOPE`` whether or not it has a handler. Only a name that is neither in
    ``METHOD_SCOPES`` nor registered, or one the caller may call that has no handler yet, is
    "method not found".

    Refusals: this function has no store, so it writes no audit row. The server must check each
    response for ``error.code == 1001`` (``FORBIDDEN_SCOPE``) and write the ``refused`` audit
    row itself, from the request and identity it already holds.

    A handler reports a failure by raising ``EvalwrightError``. Anything else it raises is a bug
    and propagates.
    """
    if not isinstance(request, dict):
        return _error(None, INVALID_REQUEST, "the request is not a JSON object")
    request_id = request.get("id")
    if not _is_valid_id(request_id):
        return _error(None, INVALID_REQUEST, "id is not a string, a number or null")
    if request.get("rpc") != "2.0":
        return _error(request_id, INVALID_REQUEST, 'rpc is not "2.0"')
    name = request.get("method")
    if not isinstance(name, str):
        return _error(request_id, INVALID_REQUEST, "method is missing or not a string")
    api = request.get("api", API_VERSION)
    if type(api) is not int or api != API_VERSION:  # in Python True == 1 and 1.0 == 1
        message = f"this daemon speaks API version {API_VERSION} only"
        return _error(request_id, ErrorCode.SCHEMA_MISMATCH, message)

    method = _methods.get(name)
    scopes = method.scopes if method else METHOD_SCOPES.get(name)
    if scopes is not None and identity.kind not in scopes:
        message = "this identity may not call this method"
        return _error(request_id, ErrorCode.FORBIDDEN_SCOPE, message)
    if method is None:
        return _error(request_id, METHOD_NOT_FOUND, "method not found")

    params = request.get("params", {})
    if not isinstance(params, dict):
        return _error(request_id, INVALID_PARAMS, "params is not an object")
    try:
        result = method.handler(params, identity)
    except EvalwrightError as error:
        return _error(request_id, error.code, error.message or error.code.name, error.data)
    return _response(request_id, "result", result)


def read_line(stream: BinaryIO) -> bytes | None:
    """The next line of a buffered ``stream`` without its newline, or None at the end.

    A line over ``MAX_LINE_BYTES`` comes back cut to one byte more than that, which
    ``handle_line`` answers with ``TOO_LARGE``. The rest of it is read in pieces and dropped, so
    the next call returns the next line.
    """
    line = stream.readline(MAX_LINE_BYTES + 1)
    if not line:
        return None
    if line.endswith(b"\n"):
        return line[:-1]
    if len(line) > MAX_LINE_BYTES:
        while (rest := stream.readline(_DISCARD_BYTES)) and not rest.endswith(b"\n"):
            pass
    return line


def handle_line(line: bytes, identity: Identity) -> dict[str, object]:
    """Answer one raw request line, as ``read_line`` returns it.

    See ``dispatch`` for what the server does about a refusal. A refused line did parse, so the
    server can read the method's name from it.
    """
    if len(line) > MAX_LINE_BYTES:
        message = f"the request is over {MAX_LINE_BYTES} bytes"
        return _error(None, ErrorCode.TOO_LARGE, message)
    try:
        # Decoded here because json.loads() would also take UTF-16 and UTF-32 bytes.
        request = json.loads(line.decode("utf-8"), parse_constant=_refuse_constant)
    except (ValueError, RecursionError):  # RecursionError: nested too deeply
        return _error(None, PARSE_ERROR, "the request is not valid UTF-8 JSON")
    return dispatch(request, identity)


def _refuse_constant(name: str) -> None:
    # Python reads NaN, Infinity and -Infinity, which JSON doesn't have.
    raise ValueError(f"{name} is not JSON")


def _is_valid_id(value: object) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)  # 1e999 parses as infinity, which JSON can't carry back
    return value is None or (isinstance(value, str | int) and not isinstance(value, bool))


def _response(request_id: object, key: str, value: object) -> dict[str, object]:
    return {"rpc": "2.0", "api": API_VERSION, "id": request_id, key: value}


def _error(
    request_id: object, code: int, message: str, data: dict[str, object] | None = None
) -> dict[str, object]:
    error: dict[str, object] = {"code": int(code), "message": message}
    allowed = {key: data[key] for key in ("check", "hint") if key in data} if data else {}
    if allowed:
        error["data"] = allowed
    return _response(request_id, "error", error)


def _ping(params: dict[str, object], identity: Identity) -> dict[str, object]:
    return {
        "ok": True,
        "version": __version__,
        "api": API_VERSION,
        "schema_version": SCHEMA_VERSION,
    }


register("daemon.ping", _ping, METHOD_SCOPES["daemon.ping"])
