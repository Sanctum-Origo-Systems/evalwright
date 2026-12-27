"""The committed harness recordings are sanitized, complete, and stay that way."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "sanitize_stream", _ROOT / "scripts" / "sanitize_stream.py"
)
san = importlib.util.module_from_spec(_spec)
sys.modules["sanitize_stream"] = san
_spec.loader.exec_module(san)

STREAMS = _ROOT / "tests" / "fixtures" / "streams"
NAMES = ("normal", "multitool", "termination")
# Any real home and user would do: a sanitized file holds neither.
HOME, USER = "/home/jordan", "jordan"


def _lines(name: str) -> list[str]:
    return (STREAMS / f"claude-code-2.1.358-{name}.jsonl").read_text().splitlines()


@pytest.mark.parametrize("name", NAMES)
def test_a_recording_passes_the_sanitizer_check(name):
    assert list(san.leftovers(_lines(name), HOME, USER)) == []


@pytest.mark.parametrize("name", NAMES)
def test_sanitizing_a_recording_again_changes_nothing(name):
    lines = _lines(name)
    out, _ = san.sanitize_lines(lines, HOME, USER)
    assert out == lines


@pytest.mark.parametrize("name", NAMES)
def test_a_recording_starts_with_init_and_ends_with_a_result(name):
    events = [json.loads(line) for line in _lines(name)]
    assert (events[0]["type"], events[0]["subtype"]) == ("system", "init")
    assert events[0]["claude_code_version"] == "2.1.358"
    assert events[-1]["type"] == "result"


def test_the_termination_recording_ends_at_the_turn_cap():
    result = json.loads(_lines("termination")[-1])
    assert (result["subtype"], result["terminal_reason"]) == ("error_max_turns", "max_turns")
    assert result["is_error"] is True


def test_every_tool_call_in_the_multitool_recording_has_its_result():
    calls, results = set(), set()
    for line in _lines("multitool"):
        event = json.loads(line)
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                calls.add(block["id"])
            elif block.get("type") == "tool_result":
                results.add(block["tool_use_id"])
    assert calls and calls == results
