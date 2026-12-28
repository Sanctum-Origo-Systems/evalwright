"""The retries and the summary of synthetic streams, all of them read by ``to_trajectory``."""

import json
import logging

import pytest
from fake_tokens import FAKE_TOKENS

from evalwright.adapters.base import to_jsonl
from evalwright.adapters.claude_stream import to_trajectory
from evalwright.adapters.trajectory_counters import summarize
from evalwright.core.errors import ErrorCode

TASK = "/srv/example/tasks/7"
NOTES = f"{TASK}/work/notes.txt"
INIT = {
    "type": "system",
    "subtype": "init",
    "cwd": f"{TASK}/work",
    "written_at": "2026-01-01T00:00:00.000Z",
}
RESULT = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "written_at": "2026-01-01T00:00:09.000Z",
}
CAPPED = {**RESULT, "subtype": "error_max_turns", "is_error": True}
REFUSED = "Permission to use Bash has been denied because Claude Code is running in don't ask mode."
MARKER = "MARKER-5d1c"


def _call(call_id, tool="Bash", given=None, parent=None, message=None):
    """An event with one call. ``ls`` in Bash, unless told otherwise."""
    given = {"command": "ls"} if given is None else given
    block = {"type": "tool_use", "id": call_id, "name": tool, "input": given}
    return {
        "type": "assistant",
        "message": {"id": message or f"m-{call_id}", "content": [block]},
        "parent_tool_use_id": parent,
        "written_at": "2026-01-01T00:00:01.000Z",
    }


def _ends(call_id, status="ok", parent=None):
    """An event with the result of one call."""
    text = {"ok": "Done.", "error": "Exit code 1", "denied": REFUSED}[status]
    block = {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": text,
        "is_error": status != "ok",
    }
    return {
        "type": "user",
        "message": {"content": [block]},
        "parent_tool_use_id": parent,
        "written_at": "2026-01-01T00:00:02.000Z",
    }


def _file(call_id, tool, path=NOTES):
    return _call(call_id, tool, {"file_path": path})


@pytest.fixture
def build(tmp_path):
    def build(*lines, end=RESULT):
        """The trajectory of init, ``lines`` and ``end``. A line is an object or its text."""
        texts = [
            line if isinstance(line, str) else json.dumps(line)
            for line in (INIT, *lines, end)
            if line is not None
        ]
        path = tmp_path / "harness.jsonl"
        path.write_text("".join(f"{text}\n" for text in texts), encoding="utf-8")
        return to_trajectory(path, tmp_path / "hooks.jsonl")

    return build


def _retries(trajectory):
    """(call, failed call) of every retry line, whose number the summary has to agree with."""
    found = [(e["call_id"], e["of"]) for e in trajectory.events if e["type"] == "retry"]
    assert trajectory.summary["retries"] == len(found)
    return found


# Retries


def test_the_same_call_after_an_error_is_a_retry_right_before_the_call(build):
    trajectory = build(_call("c1"), _ends("c1", "error"), _call("c2"), _ends("c2"))
    assert _retries(trajectory) == [("c2", "c1")]
    lines = to_jsonl(trajectory).decode().splitlines()
    assert lines[5] == '{"v":1,"seq":6,"t_ms":1000,"type":"retry","call_id":"c2","of":"c1"}'
    types = [event["type"] for event in trajectory.events]
    assert types[4:7] == ["turn_start", "retry", "tool_call"]
    assert [event["seq"] for event in trajectory.events] == list(range(1, len(lines) + 1))


@pytest.mark.parametrize("status", ["ok", "denied"])
def test_the_same_call_after_another_result_is_no_retry(build, status):
    trajectory = build(_call("c1"), _ends("c1", status), _call("c2"), _ends("c2", status))
    assert _retries(trajectory) == []


@pytest.mark.parametrize(
    ("tool", "given"), [("Bash", {"command": "pwd"}), ("made_up_tool", {"command": "ls"})]
)
def test_a_different_call_after_an_error_is_no_retry(build, tool, given):
    assert _retries(build(_call("c1"), _ends("c1", "error"), _call("c2", tool, given))) == []


def test_a_retry_does_not_have_to_be_the_next_call(build):
    trajectory = build(
        _call("c1"), _ends("c1", "error"), _file("c2", "Read"), _ends("c2"), _call("c3")
    )
    assert _retries(trajectory) == [("c3", "c1")]


@pytest.mark.parametrize("status", ["ok", "denied"])
def test_the_last_result_of_the_same_call_decides(build, status):
    trajectory = build(
        _call("c1"),
        _ends("c1", "error"),
        _call("c2"),
        _ends("c2", "error"),
        _call("c3"),
        _ends("c3", status),
        _call("c4"),
    )
    assert _retries(trajectory) == [("c2", "c1"), ("c3", "c2")]


def test_a_repeated_call_that_was_made_before_the_error_is_no_retry(build):
    assert _retries(build(_call("c1"), _call("c2"), _ends("c1", "error"))) == []


def test_a_result_without_an_id_belongs_to_no_call(build):
    assert _retries(build(_call(None), _ends(None, "error"), _call("c2"))) == []


def test_a_sub_agent_can_be_a_retry(build):
    given = {"description": "find the brown fox", "prompt": "Find it."}
    trajectory = build(
        _call("c1", "Agent", given), _ends("c1", "error"), _call("c2", "Agent", given)
    )
    assert _retries(trajectory) == [("c2", "c1")]
    assert trajectory.events[-3]["type"] == "subagent"


# Loops


@pytest.mark.parametrize(
    ("commands", "loops"),
    [
        (["ls"] * 2, 0),
        (["ls"] * 3, 1),
        (["ls"] * 7, 1),
        (["ls", "ls", "pwd", "ls"], 0),
        (["ls"] * 3 + ["pwd"] * 3, 2),
        (["ls"] * 3 + ["pwd"] + ["ls"] * 3, 2),
    ],
)
def test_a_loop_is_three_or_more_same_calls_in_a_row(build, commands, loops):
    calls = [_call(f"c{n}", given={"command": text}) for n, text in enumerate(commands)]
    assert build(*calls).summary["loops"] == loops


def test_failed_and_denied_calls_count_towards_a_loop(build):
    for status, counted in (("error", (3, 0, 2)), ("denied", (0, 3, 0))):
        lines = [line for n in range(3) for line in (_call(f"c{n}"), _ends(f"c{n}", status))]
        summary = build(*lines).summary
        assert summary["loops"] == 1
        assert (summary["tool_errors"], summary["refusals"], summary["retries"]) == counted


# The same call


def _is_same(build, first, second, tool="Bash", third=None):
    """Whether two inputs are the same call, both for a retry and for a loop."""
    third = first if third is None else third
    after_error = build(
        _call("c1", tool, first), _ends("c1", "error"), _call("c2", tool, second)
    ).summary["retries"]
    in_a_row = build(
        _call("c1", tool, first), _call("c2", tool, second), _call("c3", tool, third)
    ).summary["loops"]
    assert after_error == in_a_row
    return bool(after_error)


def _shown(build, commands):
    calls = [_call(f"c{n}", given=given) for n, given in enumerate(commands)]
    return [event["args"] for event in build(*calls).events if event["type"] == "tool_call"]


def test_commands_that_differ_after_200_characters_are_not_the_same(build):
    commands = [{"command": "x" * 200 + end} for end in "abc"]
    assert _shown(build, commands) == ["x" * 200] * 3
    assert not _is_same(build, *commands[:2], third=commands[2])
    assert _is_same(build, commands[0], commands[0])


def test_commands_that_differ_only_in_a_secret_are_not_the_same(build):
    _, token = FAKE_TOKENS[0]
    ends = [token[-1], *(c for c in "abc" if c != token[-1])][:3]
    commands = [{"command": f"deploy {token[:-1]}{end}"} for end in ends]
    assert _shown(build, commands) == ["deploy [REDACTED]"] * 3
    assert not _is_same(build, *commands[:2], third=commands[2])


def test_the_order_of_keys_does_not_matter_but_every_value_does(build):
    first = {"command": "ls", "options": {"a": [1, 2], "b": None}}
    assert _is_same(build, first, {"options": {"b": None, "a": [1, 2]}, "command": "ls"})
    assert not _is_same(build, first, {"command": "ls", "options": {"a": [2, 1], "b": None}})
    assert not _is_same(build, {"flag": True}, {"flag": 1})


@pytest.mark.parametrize("given", ["ls", ["ls"], 1])
def test_a_call_whose_input_is_no_object_is_never_the_same(build, given):
    assert not _is_same(build, given, given)


def test_a_call_without_a_tool_name_is_never_the_same(build):
    assert not _is_same(build, {"command": "ls"}, {"command": "ls"}, tool=None)


def test_an_input_nested_too_deeply_to_compare_is_never_the_same():
    # Not from a stream: whether such an input can be parsed at all depends on the interpreter.
    given = {}
    for _ in range(200_000):
        given = {"a": given}
    calls = [("Bash", given)] * 3
    assert summarize([], calls, source="claude_stream", complete=0)["loops"] == 0


# Repeated reads


@pytest.mark.parametrize(
    ("tools", "repeated"),
    [
        (["Read"], 0),
        (["Read", "Read"], 1),
        (["Read", "Read", "Read"], 2),
        (["Read", "Write", "Read"], 0),
        (["Read", "Edit", "Read"], 0),
        (["Read", "Edit", "Read", "Read"], 1),
        (["Read", "Grep", "Read"], 1),
        (["Write", "Read"], 0),
    ],
)
def test_a_read_is_repeated_when_no_write_came_in_between(build, tools, repeated):
    calls = [_file(f"c{n}", tool) for n, tool in enumerate(tools)]
    assert build(*calls).summary["repeated_reads"] == repeated


def test_only_the_same_path_counts(build):
    other = f"{TASK}/work/other.txt"
    trajectory = build(_file("c1", "Read"), _file("c2", "Read", other))
    assert trajectory.summary["repeated_reads"] == 0
    trajectory = build(_file("c1", "Read"), _file("c2", "Write", other), _file("c3", "Read"))
    assert trajectory.summary["repeated_reads"] == 1


def test_paths_are_compared_in_full_and_normalized(build):
    again = _call("c2", "Read", {"file_path": f"{TASK}/work/../work//notes.txt", "offset": 9})
    assert build(_file("c1", "Read"), again).summary["repeated_reads"] == 1
    long = f"{TASK}/{'x' * 300}"
    trajectory = build(_file("c1", "Read", f"{long}a"), _file("c2", "Read", f"{long}b"))
    assert trajectory.summary["repeated_reads"] == 0


@pytest.mark.parametrize("given", [{}, {"file_path": ""}, {"file_path": 1}, "notes.txt"])
def test_a_read_without_a_path_is_never_repeated(build, given):
    trajectory = build(_call("c1", "Read", given), _call("c2", "Read", given))
    assert trajectory.summary["repeated_reads"] == 0


# The other counters


def test_an_error_and_a_refusal_are_counted_apart(build):
    failed = {**RESULT, "is_error": True}  # no tool's error
    summary = build(
        _call("c1"),
        _ends("c1", "error"),
        _call("c2", given={"command": "pwd"}),
        _ends("c2", "denied"),
        end=failed,
    ).summary
    assert (summary["tool_errors"], summary["refusals"]) == (1, 1)


@pytest.mark.parametrize(("end", "cap"), [(CAPPED, "turns"), (RESULT, None)])
def test_the_turn_cap_is_in_the_summary_and_the_attribute(build, end, cap):
    trajectory = build(end=end)
    assert trajectory.summary["caps_hit"] == trajectory.caps_hit == cap


def test_a_sub_agent_is_counted_and_its_events_add_no_turns(build):
    trajectory = build(
        _call("c1", "Agent", {"description": "find the brown fox"}),
        _call("c2", parent="c1"),
        _ends("c2", parent="c1"),
        _file("c3", "Read") | {"parent_tool_use_id": "c1"},
        _ends("c3", parent="c1"),
        _ends("c1"),
    )
    summary = trajectory.summary
    assert (summary["subagents"], summary["tool_calls"], summary["turns"]) == (1, 2, 1)
    parents = {e["call_id"]: e["parent"] for e in trajectory.events if "parent" in e}
    assert parents == {"c1": None, "c2": "c1", "c3": "c1"}


def test_every_unknown_line_is_counted(build):
    trajectory = build({"type": "rate_limit_event"}, {"type": "made_up_event"}, "not JSON")
    assert trajectory.summary["unknown_events"] == 3


def test_a_stream_without_a_result_is_incomplete_but_still_counted(build):
    trajectory = build(_call("c1"), _ends("c1", "error"), _call("c2"), end=None)
    assert trajectory.error_code is ErrorCode.TRAJECTORY_INCOMPLETE
    summary = trajectory.summary
    assert summary["complete"] == trajectory.complete == 0
    assert (summary["turns"], summary["tool_calls"], summary["tool_errors"]) == (2, 2, 1)
    assert summary["retries"] == 1
    assert summary["wall_ms"] is None  # nothing says how long it would have run


def test_the_wall_time_is_that_of_the_final_result(build):
    early = {**RESULT, "written_at": "2026-01-01T00:00:03.000Z"}
    assert build(early, _call("c1")).summary["wall_ms"] == 9000
    assert build(early, _call("c1"), end=None).summary["wall_ms"] is None


def test_a_value_the_stream_does_not_expose_is_none_in_the_summary(build):
    trajectory = build(end={"type": "result", "subtype": "success"})
    assert b'"t_ms":"unavailable"' in to_jsonl(trajectory)
    assert trajectory.summary["wall_ms"] is None
    assert trajectory.summary["tests_before_done"] is None


# What never leaves to_trajectory


def test_the_full_input_is_in_nothing_that_is_kept_or_logged(build, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    command = {"command": "x" * 200 + MARKER}
    write = {"file_path": NOTES, "content": MARKER}
    trajectory = build(
        *(
            line
            for n in range(3)
            for line in (_call(f"b{n}", given=command), _ends(f"b{n}", "error"))
        ),
        *(
            line
            for n in range(3)
            for line in (_call(f"w{n}", "Write", write), _ends(f"w{n}", "error"))
        ),
    )
    assert (trajectory.summary["retries"], trajectory.summary["loops"]) == (4, 2)
    assert MARKER not in repr(trajectory.events)
    assert MARKER not in repr(trajectory.summary)
    assert MARKER not in repr(trajectory)
    assert MARKER.encode() not in to_jsonl(trajectory)
    assert MARKER not in caplog.text
    captured = capfd.readouterr()
    assert MARKER not in captured.out + captured.err
