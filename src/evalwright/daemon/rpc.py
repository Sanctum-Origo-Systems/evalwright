"""The JSON-RPC protocol: reading lines, checking the caller and calling handlers.

Nothing here knows about sockets, the store or the clock. The server reads each request with
``read_line`` and answers it with ``handle_line``, which it gives a way to look up a token.
"""

import json
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import BinaryIO

from evalwright import API_VERSION, SCHEMA_VERSION, __version__
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Identity, IdentityKind
from evalwright.daemon.scopes import SCOPES, USER_SIGNED, authorize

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

# Every method in ``SCOPES``, with the identity kinds that may call it. One that needs a
# signature has none: no kind stands for a signed ``user``.
METHOD_SCOPES: dict[str, frozenset[IdentityKind]] = {
    method: frozenset(kind for kind in IdentityKind if method in SCOPES[kind])
    for method in sorted(frozenset().union(*SCOPES.values()))
}

# The methods that a ``user`` may call only with a signature.
_SIGNED_METHODS = SCOPES[USER_SIGNED] - SCOPES[IdentityKind.USER]


class InvalidParamsError(Exception):
    """Raised by a handler for params it can't use. The caller gets the message."""


@dataclass(frozen=True)
class _Method:
    handler: Handler
    scopes: frozenset[IdentityKind]


_methods: dict[str, _Method] = {}


def register(name: str, handler: Handler, scopes: Iterable[IdentityKind]) -> None:
    """Add a method that the identity kinds in ``scopes`` may call.

    For a method in ``METHOD_SCOPES``, ``scopes`` isn't used: ``authorize`` decides who may call
    it. If only a signature allows the method, its handler must verify ``params["sig"]`` before it
    does anything else: it is called for any ``user`` who sends one.
    """
    _methods[name] = _Method(handler, frozenset(scopes))


def is_known(name: str) -> bool:
    """Whether ``name`` is a method's, built or not, rather than any text from a caller."""
    return name in METHOD_SCOPES or name in _methods


def dispatch(request: object, identity: Identity) -> dict[str, object]:
    """Answer one parsed request, made as ``identity``.

    The caller is checked before the handler is looked up, so a method it may not call is
    ``FORBIDDEN_SCOPE`` whether or not it has a handler. "Method not found" is only for a method
    the caller may call that has no handler yet, and for an unknown name in a call without a
    token.

    Refusals: this function has no store, so it writes no audit row. The server must check each
    response for the codes ``FORBIDDEN_SCOPE`` and ``BAD_TOKEN`` and write the ``refused`` audit
    row itself.

    A handler reports a failure by raising ``EvalwrightError`` or ``InvalidParamsError``.
    Anything else it raises is a bug and propagates.
    """
    invalid = _envelope_error(request)
    if invalid is not None:
        return invalid
    request_id, name, params = request.get("id"), request["method"], request.get("params", {})
    try:
        _check_caller(identity, name, params if isinstance(params, dict) else {})
        method = _methods.get(name)
        if method is None:
            return _error(request_id, METHOD_NOT_FOUND, "method not found")
        if not isinstance(params, dict):
            return _error(request_id, INVALID_PARAMS, "params is not an object")
        result = method.handler(params, identity)
    except InvalidParamsError as error:
        return _error(request_id, INVALID_PARAMS, str(error))
    except EvalwrightError as error:
        return _failure(request_id, error)
    return _response(request_id, "result", result)


def _envelope_error(request: object) -> dict[str, object] | None:
    """The answer to a request that is malformed outside its ``params``, or None."""
    if not isinstance(request, dict):
        return _error(None, INVALID_REQUEST, "the request is not a JSON object")
    request_id = request.get("id")
    if not _is_valid_id(request_id):
        return _error(None, INVALID_REQUEST, "id is not a string, a number or null")
    if request.get("rpc") != "2.0":
        return _error(request_id, INVALID_REQUEST, 'rpc is not "2.0"')
    if not isinstance(request.get("method"), str):
        return _error(request_id, INVALID_REQUEST, "method is missing or not a string")
    api = request.get("api", API_VERSION)
    if type(api) is not int or api != API_VERSION:  # in Python True == 1 and 1.0 == 1
        message = f"this daemon speaks API version {API_VERSION} only"
        return _error(request_id, ErrorCode.SCHEMA_MISMATCH, message)
    return None


def _check_caller(identity: Identity, name: str, params: dict[str, object]) -> None:
    """Return if ``identity`` may make this call, else raise ``BAD_TOKEN`` or ``FORBIDDEN_SCOPE``.

    A revoked token is a bad one whatever its scope, except on ``worker.finish``: there the table
    in SPEC.md#workerfinish decides by scope first. That refuses a bridge token and another
    attempt's token. The attempt's own runner token passes with ``revoked_at`` set, and it is up
    to the handler to answer it with the stored result or ``BAD_TOKEN``.

    On a method that needs a signature, a call without a token passes if it has a ``sig``, and it
    is up to the handler to refuse a bad one with ``BAD_SIGNATURE``. Without a ``sig`` the caller
    is the unsigned ``user``, who may not call it. A token is refused whatever is signed.
    """
    if identity.revoked_at is not None and name != "worker.finish":
        raise EvalwrightError(ErrorCode.BAD_TOKEN, "the token was revoked")
    method = _methods.get(name)
    if method is not None and name in _SIGNED_METHODS and _is_signed_user(identity, params):
        return
    if method is not None and name not in METHOD_SCOPES:
        if identity.kind not in method.scopes:
            message = "this identity may not call this method"
            raise EvalwrightError(ErrorCode.FORBIDDEN_SCOPE, message)
    elif name in METHOD_SCOPES or identity.token_hash is not None:
        authorize(identity, name, params)  # it refuses a token on an unknown name too


def _is_signed_user(identity: Identity, params: dict[str, object]) -> bool:
    """Whether this is a ``user`` without a token who sent a signature. It isn't verified here."""
    is_user = identity.kind is IdentityKind.USER and identity.token_hash is None
    return is_user and params.get("sig") is not None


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


def _refuse_token(token: object) -> Identity:
    raise EvalwrightError(ErrorCode.BAD_TOKEN, "unknown token")


def handle_line(
    line: bytes, identity: Identity, resolve: Callable[[object], Identity] = _refuse_token
) -> dict[str, object]:
    """Answer one raw request line, as ``read_line`` returns it.

    A call without a token is made as ``identity``. For any other, ``resolve`` gets the token,
    which can be any JSON value but null, and returns the caller or raises ``BAD_TOKEN``.

    See ``dispatch`` for what the server does about a refusal. A refused line did parse and its
    method is a string, but maybe not a known name: the token is checked first.
    """
    if len(line) > MAX_LINE_BYTES:
        message = f"the request is over {MAX_LINE_BYTES} bytes"
        return _error(None, ErrorCode.TOO_LARGE, message)
    try:
        # Decoded here because json.loads() would also take UTF-16 and UTF-32 bytes.
        request = json.loads(line.decode("utf-8"), parse_constant=_refuse_constant)
    except (ValueError, RecursionError):  # RecursionError: nested too deeply
        return _error(None, PARSE_ERROR, "the request is not valid UTF-8 JSON")
    invalid = _envelope_error(request)
    if invalid is not None:
        return invalid
    try:
        token = _token(request)
        if token is not None:
            identity = resolve(token)
    except EvalwrightError as error:
        return _failure(request.get("id"), error)
    return dispatch(request, identity)


def _token(request: dict[str, object]) -> object:
    """The request's ``params.auth.token``, of whatever type, or None if it has none.

    Raises ``BAD_TOKEN`` for an ``auth`` that isn't an object.
    """
    params = request.get("params")
    if not isinstance(params, dict) or "auth" not in params:
        return None
    auth = params["auth"]
    if not isinstance(auth, dict):
        raise EvalwrightError(ErrorCode.BAD_TOKEN, "auth is not an object")
    return auth.get("token")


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


def _failure(request_id: object, error: EvalwrightError) -> dict[str, object]:
    return _error(request_id, error.code, error.message or error.code.name, error.data)


def ping(params: dict[str, object], identity: Identity) -> dict[str, object]:
    """What every daemon answers to ``daemon.ping``. ``server.py`` may add to it."""
    return {
        "ok": True,
        "version": __version__,
        "api": API_VERSION,
        "schema_version": SCHEMA_VERSION,
    }


register("daemon.ping", ping, METHOD_SCOPES["daemon.ping"])
