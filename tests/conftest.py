"""Shared test setup. Every test runs behind the live-call guard (``guard.py``, BT-18)."""

from collections.abc import Iterator

import pytest
from guard import no_live_calls


@pytest.fixture(autouse=True)
def _no_live_calls(request: pytest.FixtureRequest) -> Iterator[None]:
    yield from no_live_calls(request)
