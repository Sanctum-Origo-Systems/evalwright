"""A worker reads back exactly the context it was sent, and no error quotes what it was sent."""

import dataclasses
import json
import os
import traceback
from pathlib import Path
from types import MappingProxyType

import pytest

from evalwright.adapters.base import RunSpec
from evalwright.worker.context import read_context, write_context
from evalwright.worker.runner import AttemptContext

HOME = Path("/example/evalwright")
SOCKET = HOME / "evalwright.sock"
TOKEN = "distinctive-" + "ab" * 16
RUN_SPEC = RunSpec(
    task_dir=HOME / "tasks/7",
    prompt='Review the "café" change.\nThen stop.',
    turn_cap=5,
    allowed_tools=("Read", "Write"),
    endpoint_env={"EXAMPLE_BASE_URL": "http://endpoint.invalid", "EXAMPLE_KEY": "fake"},
    mcp_config=HOME / "tasks/7/run/mcp.json",
    sandbox=True,
    evidence_dir=HOME / "evidence/uid-1",
)
CTX = AttemptContext(
    attempt_id=41,
    attempt_uid="01FICTITIOUSATTEMPTUID0001",
    n=2,
    home=HOME,
    run_spec=RUN_SPEC,
    fixture=True,
    class_outputs=("review.md", "review.json"),
    endpoint="claude-max",
    auth_path="subscription_login",
    endpoint_sha256="c" * 64,
    policy_hash="b" * 64,
    prompt_sha256="d" * 64,
    harness_version="1.2.3",
    runner_token=TOKEN,
    bridge_token="fictitious-bridge-token",
    wall_clock_s=900,
    lease_ttl_s=1500,
    heartbeat_s=60,
    fixture_dir=Path("/example/evals/fixtures/mr-none-check"),
    graders_file=Path("/example/evals/graders.py"),
    recording=Path("/example/replay/mr-none-check/pass"),
)
OPTIONAL = [("attempt", "fixture_dir"), ("attempt", "graders_file"), ("attempt", "recording")]
ATTEMPT_FIELDS = [("attempt", field.name) for field in dataclasses.fields(AttemptContext)]
RUN_SPEC_FIELDS = [("attempt", "run_spec", field.name) for field in dataclasses.fields(RunSpec)]
FIELDS = [("attempt",), ("socket_path",), *ATTEMPT_FIELDS, *RUN_SPEC_FIELDS]


def sent() -> dict:
    """What the writer sends, as JSON objects that a test may change."""
    return json.loads(write_context(CTX, SOCKET))


def parent_of(message: dict, field: tuple[str, ...]) -> dict:
    for name in field[:-1]:
        message = message[name]
    return message


def refusal(data: bytes) -> str:
    """The message of the ``ValueError`` for ``data``, which must not have the token anywhere."""
    with pytest.raises(ValueError) as caught:
        read_context(data)
    error = caught.value
    assert TOKEN not in str(error)
    assert TOKEN not in "".join(traceback.format_exception(error))
    # A chained error would still hold the data, even if the traceback doesn't show it.
    assert error.__context__ is None
    assert error.__cause__ is None
    return str(error)


def test_the_context_the_home_and_the_socket_path_come_back_with_their_types():
    ctx, socket_path = read_context(write_context(CTX, SOCKET))
    assert ctx == CTX
    assert ctx.home == HOME
    assert socket_path == SOCKET

    assert type(ctx) is AttemptContext
    assert type(ctx.run_spec) is RunSpec
    paths = [ctx.home, socket_path]
    paths += [ctx.run_spec.task_dir, ctx.run_spec.mcp_config, ctx.run_spec.evidence_dir]
    paths += [ctx.fixture_dir, ctx.graders_file, ctx.recording]
    assert all(isinstance(path, Path) for path in paths)
    assert type(ctx.run_spec.allowed_tools) is tuple
    assert type(ctx.class_outputs) is tuple

    assert ctx.run_spec.endpoint_env == RUN_SPEC.endpoint_env
    assert ctx.fixture is True
    assert ctx.runner_token == TOKEN


def test_empty_and_unusual_values_come_back_equal():
    run_spec = dataclasses.replace(
        RUN_SPEC,
        task_dir=Path(os.fsdecode(b"/example/not-utf-8-\xff")),
        allowed_tools=(),
        endpoint_env=MappingProxyType({"EXAMPLE_KEY": "fake"}),
        sandbox=False,
    )
    original = dataclasses.replace(CTX, run_spec=run_spec, fixture=False, class_outputs=())
    ctx, _ = read_context(write_context(original, SOCKET))
    assert ctx == original
    assert ctx.fixture is False
    assert ctx.class_outputs == ctx.run_spec.allowed_tools == ()


def test_a_context_without_the_optional_paths_comes_back_without_them():
    original = dataclasses.replace(CTX, fixture_dir=None, graders_file=None, recording=None)
    ctx, _ = read_context(write_context(original, SOCKET))
    assert ctx == original
    assert ctx.fixture_dir is None
    assert ctx.graders_file is None
    assert ctx.recording is None


def test_no_repr_of_what_is_read_has_the_token():
    assert TOKEN not in repr(read_context(write_context(CTX, SOCKET)))


def test_truncated_input_is_refused_at_every_length():
    data = write_context(CTX, SOCKET)
    for length in range(len(data)):
        assert refusal(data[:length]) == "the worker's input is not valid JSON"


@pytest.mark.parametrize(
    "data",
    [
        TOKEN.encode(),
        f'{{"runner_token": "{TOKEN}"'.encode() + b'\xff"}',
        write_context(CTX, SOCKET) + TOKEN.encode(),
        json.dumps(TOKEN).encode() + b"[" * 200_000,
        b"[" * 200_000 + json.dumps(TOKEN).encode(),
    ],
    ids=["text", "not-utf-8", "text-after-it", "brackets-after-it", "nested-too-deeply"],
)
def test_input_that_is_not_json_is_refused(data):
    assert refusal(data) == "the worker's input is not valid JSON"


@pytest.mark.parametrize("value", [TOKEN, [TOKEN], None, 1])
def test_json_that_is_not_an_object_is_refused(value):
    assert refusal(json.dumps(value).encode()) == "the worker's input is not an object"


@pytest.mark.parametrize("field", FIELDS, ids=".".join)
def test_a_wrongly_typed_field_is_refused_by_name(field):
    # The type of no field: a number isn't text, a float no integer, and a list item no string.
    for wrong in [None, 1.5, [TOKEN, 1], {TOKEN: [TOKEN]}]:
        if wrong is None and field in OPTIONAL:
            continue
        message = sent()
        parent_of(message, field)[field[-1]] = wrong
        assert ".".join(field) in refusal(json.dumps(message).encode())


@pytest.mark.parametrize(
    ("field", "wrong"),
    [
        (("attempt", "attempt_id"), True),
        (("attempt", "attempt_id"), "41"),
        (("attempt", "fixture"), 1),
        (("attempt", "run_spec", "sandbox"), "true"),
        (("attempt", "class_outputs"), "review.md"),
        (("attempt", "run_spec", "allowed_tools"), TOKEN),
        (("attempt", "runner_token"), [TOKEN]),
    ],
)
def test_a_value_that_python_would_take_for_the_right_type_is_refused(field, wrong):
    message = sent()
    parent_of(message, field)[field[-1]] = wrong
    assert ".".join(field) in refusal(json.dumps(message).encode())


@pytest.mark.parametrize("field", FIELDS, ids=".".join)
def test_a_missing_field_is_refused_by_name(field):
    message = sent()
    del parent_of(message, field)[field[-1]]
    assert refusal(json.dumps(message).encode()).endswith(f"has no {field[-1]}")


@pytest.mark.parametrize("field", [("x",), ("attempt", "x"), ("attempt", "run_spec", "x")])
def test_an_unknown_field_is_refused_without_its_name(field):
    message = sent()
    parent_of(message, field)[TOKEN] = "x"
    assert refusal(json.dumps(message).encode()).endswith("has an unknown field")


def test_a_value_with_no_json_form_is_not_quoted_by_the_writer():
    with pytest.raises(TypeError) as caught:
        write_context(dataclasses.replace(CTX, runner_token=TOKEN.encode()), SOCKET)
    assert TOKEN not in "".join(traceback.format_exception(caught.value))
