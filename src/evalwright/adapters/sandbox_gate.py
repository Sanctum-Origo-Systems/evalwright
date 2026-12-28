"""Did the harness report its sandbox on? Fails closed (SPEC.md#sandbox-and-parsed-only-classes)."""

from collections.abc import Callable
from enum import StrEnum

from evalwright.adapters.claude_stream import _is_init, _parse
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode

_WINDOW_MS = 30_000


class SandboxState(StrEnum):
    PENDING = "pending"
    PASSED = "passed"
    OFF = "off"


class SandboxGate:
    """Passes only when the first stream line is an init event that says the sandbox is on.

    The line has 30 s from construction to arrive. Passed and off are final. ``kill`` is called
    once, when the state becomes off. The gate never waits: the caller has to call ``poll``.
    """

    def __init__(self, clock: Clock, kill: Callable[[], object]) -> None:
        self._clock = clock
        self._kill = kill
        self._start = clock.monotonic_ms()
        self._state = SandboxState.PENDING

    @property
    def state(self) -> SandboxState:
        return self._state

    @property
    def error_code(self) -> ErrorCode | None:
        return ErrorCode.SANDBOX_OFF if self._state is SandboxState.OFF else None

    def feed(self, line: bytes) -> SandboxState:
        """Take one complete stream line. Only the first one counts, and not if it's late."""
        if self.poll() is SandboxState.PENDING:
            event = _parse(line)
            if _is_init(event) and event.get("sandbox_enabled") is True:
                self._state = SandboxState.PASSED
            else:
                self._turn_off()
        return self._state

    def poll(self) -> SandboxState:
        """Check the time. Call it while no line arrives."""
        if (
            self._state is SandboxState.PENDING
            and self._clock.monotonic_ms() - self._start > _WINDOW_MS
        ):
            self._turn_off()
        return self._state

    def close(self) -> SandboxState:
        """The stream ended."""
        if self._state is SandboxState.PENDING:
            self._turn_off()
        return self._state

    def _turn_off(self) -> None:
        # The state comes first, so that a kill that raises or calls the gate isn't repeated.
        self._state = SandboxState.OFF
        self._kill()
