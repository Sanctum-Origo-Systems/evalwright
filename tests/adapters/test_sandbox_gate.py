"""The sandbox gate, driven by stream lines and a fake clock."""

import pytest

from evalwright.adapters.sandbox_gate import SandboxGate, SandboxState
from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode

ON = b'{"type":"system","subtype":"init","sandbox_enabled":true}'
OFF = b'{"type":"system","subtype":"init","sandbox_enabled":false}'


class Kill:
    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1


@pytest.fixture
def clock():
    clock = FakeClock(1000)
    clock.advance(100)  # the window starts at construction, not at the clock's zero
    return clock


@pytest.fixture
def kill():
    return Kill()


@pytest.fixture
def gate(clock, kill):
    return SandboxGate(clock, kill)


def _assert_off(gate, kill):
    assert gate.state is SandboxState.OFF
    assert gate.error_code is ErrorCode.SANDBOX_OFF
    assert kill.calls == 1


def _assert_not_off(gate, kill, state):
    assert gate.state is state
    assert gate.error_code is None
    assert kill.calls == 0


def test_a_new_gate_is_pending(gate, kill):
    _assert_not_off(gate, kill, SandboxState.PENDING)


@pytest.mark.parametrize("line", [ON, ON + b"\n"])
def test_an_init_event_with_the_sandbox_on_passes(gate, kill, line):
    assert gate.feed(line) is SandboxState.PASSED
    _assert_not_off(gate, kill, SandboxState.PASSED)


@pytest.mark.parametrize(
    "line",
    [
        OFF,
        b'{"type":"system","subtype":"init","sandbox_enabled":null}',
        b'{"type":"system","subtype":"init","sandbox_enabled":"true"}',
        b'{"type":"system","subtype":"init","sandbox_enabled":1}',
        b'{"type":"system","subtype":"init"}',
    ],
)
def test_an_init_event_without_a_true_field_is_off(gate, kill, line):
    assert gate.feed(line) is SandboxState.OFF
    _assert_off(gate, kill)


@pytest.mark.parametrize(
    "line",
    [
        b'{"type":"assistant","subtype":"init","sandbox_enabled":true}',
        b'{"type":"system","subtype":"status","sandbox_enabled":true}',
        b'{"type":"system","sandbox_enabled":true}',
        b"warning: the sandbox is on",
        b"",
        b"\xff",
        b"[" * 200_000,
        b"[" + ON + b"]",
        b'"init"',
        b"true",
        b"null",
    ],
    ids=[
        "assistant",
        "other-subtype",
        "no-subtype",
        "not-json",
        "empty",
        "not-utf-8",
        "too-deep",
        "array",
        "string",
        "true",
        "null",
    ],
)
def test_any_other_first_line_is_off_even_if_init_follows(gate, kill, line):
    assert gate.feed(line) is SandboxState.OFF
    assert gate.feed(ON) is SandboxState.OFF
    _assert_off(gate, kill)


def test_the_30th_second_is_still_in_time(gate, kill, clock):
    clock.advance(30)
    assert gate.poll() is SandboxState.PENDING
    _assert_not_off(gate, kill, SandboxState.PENDING)
    assert gate.feed(ON) is SandboxState.PASSED
    _assert_not_off(gate, kill, SandboxState.PASSED)


def test_no_line_within_the_window_is_off(gate, kill, clock):
    clock.advance(31)
    assert gate.poll() is SandboxState.OFF
    _assert_off(gate, kill)


def test_a_late_init_event_is_off_without_a_poll(gate, kill, clock):
    clock.advance(31)
    assert gate.feed(ON) is SandboxState.OFF
    _assert_off(gate, kill)


def test_a_stream_that_ends_without_a_line_is_off(gate, kill):
    assert gate.close() is SandboxState.OFF
    _assert_off(gate, kill)


def test_passed_is_final(gate, kill, clock):
    gate.feed(ON)
    clock.advance(31)
    assert gate.poll() is SandboxState.PASSED
    assert gate.close() is SandboxState.PASSED
    assert gate.feed(OFF) is SandboxState.PASSED
    _assert_not_off(gate, kill, SandboxState.PASSED)


def test_off_is_final(gate, kill, clock):
    gate.feed(OFF)
    clock.advance(31)
    for _ in range(2):
        assert gate.feed(ON) is SandboxState.OFF
        assert gate.feed(OFF) is SandboxState.OFF
        assert gate.poll() is SandboxState.OFF
        assert gate.close() is SandboxState.OFF
    _assert_off(gate, kill)


def test_a_kill_that_raises_leaves_the_gate_off_and_is_not_repeated(clock):
    calls = []

    def kill():
        calls.append("kill")
        raise ProcessLookupError

    gate = SandboxGate(clock, kill)
    with pytest.raises(ProcessLookupError):
        gate.close()
    assert gate.close() is SandboxState.OFF
    assert gate.error_code is ErrorCode.SANDBOX_OFF
    assert calls == ["kill"]
