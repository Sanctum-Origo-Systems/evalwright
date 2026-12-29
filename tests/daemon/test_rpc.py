"""The JSON-RPC protocol layer (SPEC.md#identities-and-scopes, SPEC.md#error-codes)."""

import io
import json
import re
from dataclasses import replace
from pathlib import Path

import pytest

import evalwright
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Identity, IdentityKind
from evalwright.daemon import rpc

SPEC = Path(__file__).resolve().parents[2] / "SPEC.md"
LIMIT = 1_048_576
PING_RESULT = {"ok": True, "version": evalwright.__version__, "api": 1, "schema_version": 3}


def _identity(kind: IdentityKind) -> Identity:
    return Identity(
        id=1,
        kind=kind,
        owner="user",
        task_id=None,
        attempt_id=None,
        token_hash=None,
        public_key=None,
        key_id=None,
        created_at=0,
        revoked_at=None,
    )


USER = _identity(IdentityKind.USER)


@pytest.fixture(autouse=True)
def _own_registry(monkeypatch):
    """What a test registers is gone after it."""
    monkeypatch.setattr(rpc, "_methods", dict(rpc._methods))


class Recorder:
    """A handler that records its calls."""

    def __init__(self, error: Exception | None = None):
        self.calls = []
        self.error = error

    def __call__(self, params, identity):
        self.calls.append((params, identity))
        if self.error:
            raise self.error
        return {"done": True}


def _request(method: object = "daemon.ping", **fields: object) -> dict[str, object]:
    return {"rpc": "2.0", "id": 7, "method": method} | fields


def _line(**fields: object) -> bytes:
    return json.dumps(_request(**fields)).encode()


def _assert_error(response: dict[str, object], code: int, request_id: object = 7) -> None:
    assert set(response) == {"rpc", "api", "id", "error"}
    assert response["rpc"] == "2.0"
    assert response["api"] == 1
    assert response["id"] == request_id
    assert response["error"]["code"] == code


def _assert_ping(response: dict[str, object], request_id: object = 7) -> None:
    assert response == {"rpc": "2.0", "api": 1, "id": request_id, "result": PING_RESULT}


# Requests


def test_ping():
    _assert_ping(rpc.dispatch(_request(), USER))


@pytest.mark.parametrize("request_id", ["a", 0, 1.5, None])
def test_the_id_comes_back(request_id):
    _assert_ping(rpc.dispatch(_request(id=request_id), USER), request_id)


def test_a_request_without_an_id_is_answered_with_null():
    _assert_ping(rpc.dispatch({"rpc": "2.0", "method": "daemon.ping"}, USER), None)


@pytest.mark.parametrize(
    "line",
    [
        b"{",
        b"",
        b'{"rpc": "2.0", "id": 7, "method": "\xff"}',
        _line().decode().encode("utf-16"),
        _line().replace(b"7", b"NaN"),
        b"[" * LIMIT,
    ],
    ids=["truncated", "empty", "not-utf-8", "utf-16", "nan", "deeply-nested"],
)
def test_a_line_that_is_not_utf8_json_is_a_parse_error(line):
    _assert_error(rpc.handle_line(line, USER), -32700, None)


@pytest.mark.parametrize("line", [b"[]", b"[1, 2]", b'"daemon.ping"', b"null"])
def test_json_that_is_not_an_object_is_an_invalid_request(line):
    _assert_error(rpc.handle_line(line, USER), -32600, None)


@pytest.mark.parametrize(
    "request_",
    [
        _request(rpc="1.0"),
        _request(rpc=2.0),
        {"id": 7, "method": "daemon.ping"},
        {"rpc": "2.0", "id": 7},
        _request(method=5),
        _request(method=None),
        _request(method=["daemon.ping"]),
    ],
)
def test_a_malformed_request_is_invalid(request_):
    _assert_error(rpc.handle_line(json.dumps(request_).encode(), USER), -32600)


@pytest.mark.parametrize("request_id", [b"true", b"[1]", b'{"a": 1}', b"1e999"])
def test_an_id_of_another_type_is_an_invalid_request(request_id):
    line = _line().replace(b"7", request_id)
    _assert_error(rpc.handle_line(line, USER), -32600, None)


@pytest.mark.parametrize("api", [2, 0, "1", True, 1.0, None])
def test_another_api_version_is_refused_and_the_handler_not_called(api):
    handler = Recorder()
    rpc.register("test.method", handler, {IdentityKind.USER})
    _assert_error(rpc.dispatch(_request("test.method", api=api), USER), 1013)
    assert handler.calls == []


def test_api_1_is_accepted():
    _assert_ping(rpc.dispatch(_request(api=1), USER))


@pytest.mark.parametrize("params", [[], [1], "x", None])
def test_params_that_are_not_an_object_are_invalid(params):
    _assert_error(rpc.dispatch(_request(params=params), USER), -32602)


# Scope


@pytest.mark.parametrize(
    "method",
    [
        "worker.finish",
        "worker.heartbeat",
        "worker.report_status",
        "note.propose",
        "gate.decide",
        "label.lower",
    ],
)
def test_a_method_outside_the_users_scope_is_forbidden_without_a_handler(method):
    _assert_error(rpc.dispatch(_request(method), USER), 1001)


@pytest.mark.parametrize("method", ["gate.decide", "label.lower"])
def test_only_a_call_with_a_signature_reaches_the_handler_that_verifies_it(method):
    signed = _request(method, params={"sig": "AAAA"})
    _assert_error(rpc.dispatch(signed, USER), 1001)  # there is no handler to verify it
    handler = Recorder()
    rpc.register(method, handler, rpc.METHOD_SCOPES[method])
    for params in ({}, {"payload": "{}"}, {"sig": None}):
        _assert_error(rpc.dispatch(_request(method, params=params), USER), 1001)
    for kind in IdentityKind:
        caller = replace(_identity(kind), token_hash="c" * 64)
        _assert_error(rpc.dispatch(signed, caller), 1001)
    assert handler.calls == []

    rpc.dispatch(signed, USER)
    assert len(handler.calls) == 1


def test_a_signature_does_not_open_any_other_method():
    handler = Recorder()
    rpc.register("worker.finish", handler, rpc.METHOD_SCOPES["worker.finish"])
    _assert_error(rpc.dispatch(_request("worker.finish", params={"sig": "AAAA"}), USER), 1001)
    assert handler.calls == []


@pytest.mark.parametrize("method", ["no.such", "", "task.list"])
def test_an_unknown_or_unhandled_method_is_not_found(method):
    _assert_error(rpc.dispatch(_request(method), USER), -32601)


def test_a_registered_method_refuses_an_identity_outside_its_scopes():
    handler = Recorder()
    rpc.register("test.method", handler, {IdentityKind.WORKER})
    # Bad params too: the refusal comes first, so that the server can audit it.
    _assert_error(rpc.dispatch(_request("test.method", params=[]), USER), 1001)
    assert handler.calls == []


@pytest.mark.parametrize("kind", [k for k in IdentityKind if k is not IdentityKind.USER])
def test_a_token_never_gets_user_scope(kind):
    _assert_error(rpc.dispatch(_request(), _identity(kind)), 1001)


def test_a_token_that_cannot_be_looked_up_is_refused_not_ignored():
    line = _line(params={"auth": {"token": "unknown"}})
    _assert_error(rpc.handle_line(line, USER), 1002)


def test_the_scopes_match_the_spec_table():
    text = SPEC.read_text(encoding="utf-8")

    def methods(row: str) -> set[str]:
        may_call = re.search(rf"^\| {re.escape(row)} \|.*\|(.*)\|$", text, re.M).group(1)
        return set(re.findall(r"`([a-z]+\.[a-z_]+)`", may_call))

    def callable_by(kind: IdentityKind) -> set[str]:
        return {name for name, scopes in rpc.METHOD_SCOPES.items() if kind in scopes}

    user = methods("`user` (unsigned)")
    assert len(user) == 15
    assert callable_by(IdentityKind.USER) == user
    assert callable_by(IdentityKind.WORKER) == methods("`worker` (runner token)")
    assert callable_by(IdentityKind.WORKER_BRIDGE) == methods("`worker_bridge` (bridge token)")
    assert callable_by(IdentityKind.PERSONAL_AGENT) == set()
    signed_only = {name for name, scopes in rpc.METHOD_SCOPES.items() if not scopes}
    assert signed_only == methods("`user` (signed)") - user


# Handlers


def test_a_handler_gets_the_params_and_the_identity():
    handler = Recorder()
    rpc.register("test.method", handler, {IdentityKind.WORKER})
    worker = _identity(IdentityKind.WORKER)
    response = rpc.dispatch(_request("test.method", params={"a": 1}), worker)
    assert response == {"rpc": "2.0", "api": 1, "id": 7, "result": {"done": True}}
    rpc.dispatch(_request("test.method"), worker)
    assert handler.calls == [({"a": 1}, worker), ({}, worker)]


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"check": "disk", "hint": "free it", "path": "x"}, {"check": "disk", "hint": "free it"}),
        ({"hint": "free it"}, {"hint": "free it"}),
        ({"path": "x"}, None),
        (None, None),
    ],
)
def test_a_handlers_error_keeps_its_code_and_only_check_and_hint(data, expected):
    error = EvalwrightError(ErrorCode.PREFLIGHT_FAILED, "a check failed", data)
    rpc.register("test.method", Recorder(error), {IdentityKind.USER})
    response = rpc.dispatch(_request("test.method"), USER)
    _assert_error(response, 1010)
    assert type(response["error"]["code"]) is int
    assert response["error"].get("data") == expected
    assert ("data" in response["error"]) == (expected is not None)


# Lines


class RecordingStream(io.BytesIO):
    """Records the size of every read."""

    def __init__(self, content: bytes):
        super().__init__(content)
        self.sizes = []

    def read(self, size=-1):
        self.sizes.append(size)
        return super().read(size)

    def readline(self, size=-1):
        self.sizes.append(size)
        return super().readline(size)


def _padded_ping(size: int) -> bytes:
    return _line().ljust(size)


def test_an_oversized_line_is_refused_and_the_next_one_answered():
    stream = io.BytesIO(_padded_ping(LIMIT + 1) + b"\n" + _line(id=8) + b"\n")
    _assert_error(rpc.handle_line(rpc.read_line(stream), USER), 1014, None)
    _assert_ping(rpc.handle_line(rpc.read_line(stream), USER), 8)
    assert rpc.read_line(stream) is None


def test_a_line_of_exactly_the_limit_is_answered():
    stream = io.BytesIO(_padded_ping(LIMIT) + b"\n" + _line(id=8) + b"\n")
    _assert_ping(rpc.handle_line(rpc.read_line(stream), USER))
    _assert_ping(rpc.handle_line(rpc.read_line(stream), USER), 8)


def test_an_oversized_line_is_never_read_whole():
    stream = RecordingStream(b"x" * (3 * LIMIT) + b"\n" + _line() + b"\n")
    assert len(rpc.read_line(stream)) == LIMIT + 1
    assert rpc.read_line(stream) == _line()
    assert stream.sizes
    assert all(size is not None and 0 < size <= LIMIT + 1 for size in stream.sizes)


def test_an_oversized_line_that_never_ends_stops_at_the_end_of_the_stream():
    stream = io.BytesIO(b"x" * (2 * LIMIT))
    _assert_error(rpc.handle_line(rpc.read_line(stream), USER), 1014, None)
    assert rpc.read_line(stream) is None


def test_a_last_line_without_a_newline_is_still_read():
    stream = io.BytesIO(b"\n" + _line())
    assert rpc.read_line(stream) == b""  # a blank line is not the end
    assert rpc.read_line(stream) == _line()
    assert rpc.read_line(stream) is None
