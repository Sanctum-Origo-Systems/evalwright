"""``refuse``, which the drivers for real hosts use for every refusal."""

import pytest

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.drivers.base import refuse


def test_refuse_raises_with_the_check_and_the_hint_and_without_a_cause():
    with pytest.raises(EvalwrightError) as caught:
        try:
            raise OSError("what the host answered")
        except OSError:
            refuse("diff_empty", "the source changes nothing")
    error = caught.value
    assert error.code is ErrorCode.PREFLIGHT_FAILED
    assert error.message == "the source can't be served"
    assert error.data == {"check": "diff_empty", "hint": "the source changes nothing"}
    assert error.__cause__ is None
    assert error.__suppress_context__ is True  # so a traceback doesn't print the OSError
