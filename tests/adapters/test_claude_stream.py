"""Claude Code's stream and hook lines as trajectory lines. The streams are synthetic."""

import gc
import json
import os
import re
from dataclasses import asdict
from pathlib import Path

import pytest
from claude_version import FORMS
from fake_tokens import FAKE_TOKENS
from growth import LINEAR, TIMES, growth

from evalwright.adapters import claude_stream
from evalwright.adapters.base import Trajectory, to_jsonl
from evalwright.adapters.claude_stream import (
    StreamTrajectory,
    read_usage,
    to_trajectory,
    unanswered,
    version_in,
)
from evalwright.core.errors import ErrorCode

ROOT = Path(__file__).resolve().parents[2]
STREAMS = ROOT / "tests/fixtures/streams"
TASK = "/srv/example/tasks/7"
USAGE = {
    "input_tokens": 2,
    "cache_read_input_tokens": 300,
    "cache_creation_input_tokens": 40,
    "output_tokens": 17,
}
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
    "total_cost_usd": 0.41,
    "num_turns": 2,
    "written_at": "2026-01-01T00:00:09.000Z",
}
CAPPED = {
    **RESULT,
    "subtype": "error_max_turns",
    "terminal_reason": "max_turns",
    "is_error": True,
}
SECRET_VALUE = "fictitious-value"  # it has no known token shape
PERMISSION_TEXTS = (
    "Permission to use Bash has been denied because Claude Code is running in don't ask mode.",
    "Permission to use Bash with command echo 1\necho 2 has been denied.",
    "File is in a directory that is denied by your permission settings.",
)


def _assistant(message_id, *blocks, parent=None, usage=USAGE, at="2026-01-01T00:00:01.000Z"):
    message = {"id": message_id, "content": list(blocks), "usage": usage}
    return {
        "type": "assistant",
        "message": message,
        "parent_tool_use_id": parent,
        "timestamp": at,
    }


def _user(*blocks, parent=None, at="2026-01-01T00:00:02.000Z"):
    message = {"role": "user", "content": list(blocks)}
    return {"type": "user", "message": message, "parent_tool_use_id": parent, "timestamp": at}


def _call(call_id, name="Bash", **given):
    return {"type": "tool_use", "id": call_id, "name": name, "input": given}


def _result(call_id, content="", **more):
    return {"type": "tool_result", "tool_use_id": call_id, "content": content, **more}


def _text(text="Done."):
    return {"type": "text", "text": text}


@pytest.fixture
def build(tmp_path):
    """Build the trajectory of a stream. A line is an object, or the text of a line."""

    def write(name, lines):
        path = tmp_path / name
        texts = [line if isinstance(line, str) else json.dumps(line) for line in lines]
        path.write_text("".join(f"{text}\n" for text in texts), encoding="utf-8")
        return path

    def build(*lines, hooks=(), **options) -> StreamTrajectory:
        harness = write("harness.jsonl", lines)
        return to_trajectory(harness, write("hooks.jsonl", hooks), **options)

    return build


def _of(trajectory, *types):
    return [event for event in trajectory.events if event["type"] in types]


def _types(trajectory):
    return [event["type"] for event in trajectory.events]


def _args(trajectory):
    return [event["args"] for event in _of(trajectory, "tool_call", "subagent")]


def test_writing_a_trajectory_belongs_to_no_adapter():
    assert to_jsonl.__module__ == "evalwright.adapters.base"
    assert not hasattr(claude_stream, "to_jsonl")


@pytest.mark.parametrize("name", ["normal", "multitool", "termination"])
def test_a_recording_gives_its_golden_trajectory_byte_for_byte(name, tmp_path):
    hooks = tmp_path / "hooks.jsonl"
    hooks.touch()
    trajectory = to_trajectory(STREAMS / f"claude-code-2.1.358-{name}.jsonl", hooks)
    golden = STREAMS / f"claude-code-2.1.358-{name}.trajectory.jsonl"
    assert to_jsonl(trajectory) == golden.read_bytes()
    assert (trajectory.complete, trajectory.error_code) == (1, None)
    assert trajectory.caps_hit == ("turns" if name == "termination" else None)


@pytest.mark.parametrize(
    ("name", "counted"),
    [
        ("normal", {"turns": 4, "tool_calls": 4, "unknown_events": 1, "wall_ms": 6658}),
        (
            "multitool",
            {"turns": 5, "tool_calls": 7, "refusals": 1, "unknown_events": 4, "wall_ms": 9148},
        ),
        (
            "termination",
            {
                "turns": 3,
                "tool_calls": 3,
                "caps_hit": "turns",
                "unknown_events": 1,
                "wall_ms": 5237,
            },
        ),
    ],
)
def test_a_recording_gives_its_summary_with_the_keys_of_the_spec(name, counted, tmp_path):
    hooks = tmp_path / "hooks.jsonl"
    hooks.touch()
    trajectory = to_trajectory(STREAMS / f"claude-code-2.1.358-{name}.jsonl", hooks)
    assert trajectory.summary == {
        "schema": 1,
        "source": "claude_stream",
        "complete": 1,
        "tool_errors": 0,
        "retries": 0,
        "refusals": 0,
        "repeated_reads": 0,
        "loops": 0,
        "caps_hit": None,
        "tests_before_done": None,
        "subagents": 0,
        **counted,
    }

    spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    section = re.search(r"^## worker\.finish\n(.*?)^## ", spec, re.M | re.S)[1]
    in_spec = json.loads(re.search(r'"trajectory": (\{.*?\})', section, re.S)[1])
    assert list(trajectory.summary) == list(in_spec)


# Turns


def test_events_of_one_message_are_one_turn_with_its_tokens_counted_once(build):
    trajectory = build(INIT, _assistant("m1", _text()), _assistant("m1", _text()), RESULT)
    assert isinstance(trajectory, Trajectory)
    assert _types(trajectory) == ["turn_start", "turn_end", "result"]
    end = trajectory.events[1]
    assert (end["input_tokens"], end["output_tokens"]) == (2 + 300 + 40, 17)


def test_a_turn_ends_after_its_last_tool_result(build):
    trajectory = build(
        INIT,
        _assistant("m1", _call("c1", command="ls")),
        _assistant("m1", _call("c2", command="pwd")),
        _user(_result("c2")),
        _user(_result("c1"), at="2026-01-01T00:00:03.500Z"),
        _assistant("m2", _text(), at="2026-01-01T00:00:04.000Z"),
        RESULT,
    )
    assert [(e["type"], e.get("turn"), e["t_ms"]) for e in trajectory.events] == [
        ("turn_start", 1, 1000),
        ("tool_call", 1, 1000),
        ("tool_call", 1, 1000),
        ("tool_result", None, 2000),
        ("tool_result", None, 3500),
        ("turn_end", 1, 3500),
        ("turn_start", 2, 4000),
        ("turn_end", 2, 4000),
        ("result", None, 9000),
    ]
    assert [e["seq"] for e in trajectory.events] == list(range(1, 10))


def test_a_turn_with_an_event_after_its_tool_result_ends_after_that_event(build):
    trajectory = build(
        INIT,
        _assistant("m1", _call("c1", command="ls")),
        _user(_result("c1")),
        _assistant("m1", _call("c2", command="pwd")),
    )
    assert _types(trajectory) == [
        "turn_start",
        "tool_call",
        "tool_result",
        "tool_call",
        "turn_end",
    ]


def test_one_event_can_end_more_than_one_turn(build):
    trajectory = build(
        INIT,
        _assistant("m1", _call("c1", command="ls")),
        _assistant("m2", _call("c2", command="pwd")),
        _user(_result("c2"), _result("c1")),
        RESULT,
    )
    assert [(e["type"], e.get("turn")) for e in trajectory.events[-4:]] == [
        ("tool_result", None),
        ("turn_end", 1),
        ("turn_end", 2),
        ("result", None),
    ]


def test_the_time_grows_in_proportion_to_the_number_of_events(build):
    def stream(turns):
        lines = []
        for n in range(turns):
            lines.append(json.dumps(_assistant(f"m{n}", _call(f"c{n}", command="ls"))))
            lines.append(json.dumps(_user(_result(f"c{n}"))))
        return lines

    small, large = stream(750), stream(TIMES * 750)
    gc.collect()
    gc.disable()  # a collection goes through the objects of every other test too
    try:
        assert growth(lambda: build(*small), lambda: build(*large)) < LINEAR
    finally:
        gc.enable()


# Calls and results


def test_a_call_and_its_result_are_linked_by_the_id(build):
    trajectory = build(
        INIT, _assistant("m1", _call("c1", command="ls")), _user(_result("c1")), RESULT
    )
    assert _of(trajectory, "tool_call", "tool_result") == [
        {
            "v": 1,
            "seq": 2,
            "t_ms": 1000,
            "type": "tool_call",
            "turn": 1,
            "call_id": "c1",
            "tool": "Bash",
            "args": "ls",
            "parent": None,
        },
        {
            "v": 1,
            "seq": 3,
            "t_ms": 2000,
            "type": "tool_result",
            "call_id": "c1",
            "status": "ok",
        },
    ]


def test_a_call_without_a_result_is_unmatched_and_the_key_is_last(build):
    trajectory = build(
        INIT,
        _assistant("m1", _call("c1", command="ls"), _call("c2", command="pwd")),
        _assistant("m1", _call("c3", "Agent", description="look")),
        _user(_result("c1")),
        RESULT,
    )
    matched, *unmatched = _of(trajectory, "tool_call", "subagent")
    assert "unmatched" not in matched
    for call in unmatched:
        assert list(call.items())[-1] == ("unmatched", True)


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        (f"{TASK}/work/notes.txt", "work/notes.txt"),
        (f"{TASK}/work/../artifacts/out.md", "artifacts/out.md"),
        (f"{TASK}/work/../../8/notes.txt", f"{TASK}/work/../../8/notes.txt"),
        (f"{TASK}0/notes.txt", f"{TASK}0/notes.txt"),
        ("/etc/hostname", "/etc/hostname"),
        ("~/notes.txt", "~/notes.txt"),
    ],
)
def test_only_a_path_inside_the_task_folder_is_made_relative(build, path, shown):
    assert _args(build(INIT, _assistant("m1", _call("c1", "Read", file_path=path)))) == [shown]


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        ("{link}/task/work/notes.txt", "work/notes.txt"),
        ("{real}/task/work/notes.txt", "work/notes.txt"),
        ("{link}/task/work/out/a.txt", "work/out/a.txt"),  # `out` leads out of the task folder
        ("{link}/task/../x", "{link}/task/../x"),
        ("{real}/task/../x", "{real}/task/../x"),
        ("{link}/task0/x", "{link}/task0/x"),
        ("/etc/hostname", "/etc/hostname"),
    ],
)
@pytest.mark.parametrize("cwd", ["{link}/task/work", "{real}/task/work", None])
def test_the_task_folder_is_known_by_its_link_and_by_its_target(build, tmp_path, cwd, path, shown):
    real, link = tmp_path.resolve() / "real", tmp_path.resolve() / "link"
    (real / "task/work").mkdir(parents=True)
    (real / "task/work/out").symlink_to("/etc")
    link.symlink_to(real)
    cwd, path, shown = (text and text.format(real=real, link=link) for text in (cwd, path, shown))
    events = ({**INIT, "cwd": cwd}, _assistant("m1", _call("c1", "Read", file_path=path)))
    assert _args(build(*events, task_dir=link / "task")) == [shown]


def test_each_tool_shows_its_pinned_input(build):
    trajectory = build(
        INIT,
        _assistant(
            "m1",
            _call("c1", "Glob", pattern="*.txt", path="/x"),
            _call("c2", "Grep", pattern="fox", output_mode="content"),
            _call("c3", "ToolSearch", query="select:x", max_results=5),
            _call("c4", "Agent", prompt="PROMPT", description="find the brown fox"),
            _call("c5", "mcp__evalwright__report_status", status="done", note="VALUE"),
        ),
    )
    assert _args(trajectory) == ["*.txt", "fox", "select:x", "find the brown fox", "status,note"]


# Sub-agents


def test_a_sub_agent_is_linked_to_its_call_and_adds_no_turns(build):
    trajectory = build(
        INIT,
        _assistant("m1", _call("c1", "Agent", description="find the brown fox")),
        _user(_text("Find it."), parent="c1"),
        _assistant("s1", _call("c2", "Read", file_path=f"{TASK}/work/a.txt"), parent="c1"),
        _user(_result("c2"), parent="c1"),
        _assistant("s2", _call("c3", "Agent", description="deeper"), parent="c1"),
        _assistant("s3", _call("c4", command="ls"), parent="c3"),
        _user(_result("c4"), parent="c3"),
        _user(_result("c3"), parent="c1"),
        _user(_result("c1")),
        _assistant("m2", _text()),
        RESULT,
    )
    calls = _of(trajectory, "tool_call", "subagent")
    assert [(e["type"], e["call_id"], e["parent"], e["turn"]) for e in calls] == [
        ("subagent", "c1", None, 1),
        ("tool_call", "c2", "c1", 1),
        ("subagent", "c3", "c1", 1),
        ("tool_call", "c4", "c3", 1),
    ]
    assert [e["turn"] for e in _of(trajectory, "turn_start")] == [1, 2]
    assert [e["turn"] for e in _of(trajectory, "turn_end")] == [1, 2]
    end = _types(trajectory).index("turn_end")
    assert trajectory.events[end - 1]["call_id"] == "c1"


def test_a_sub_agent_whose_call_is_not_in_the_stream_has_no_known_turn(build):
    trajectory = build(INIT, _assistant("s1", _call("c2", command="ls"), parent="c1"))
    assert [(e["type"], e["turn"], e["parent"]) for e in trajectory.events] == [
        ("tool_call", "unavailable", "c1")
    ]


# Refusals and errors


@pytest.mark.parametrize("text", PERMISSION_TEXTS)
@pytest.mark.parametrize("as_blocks", [False, True])
def test_a_permission_refusal_is_a_denied_result_and_a_refusal(build, text, as_blocks):
    content = [{"type": "text", "text": text}] if as_blocks else text
    trajectory = build(
        INIT,
        _assistant("m1", _call("c1", command="echo 1")),
        _user(_result("c1", content, is_error=True)),
        RESULT,
    )
    _, _, result, refusal, end, _ = trajectory.events
    assert (result["type"], result["call_id"], result["status"]) == ("tool_result", "c1", "denied")
    assert list(refusal.items())[2:] == [
        ("t_ms", 2000),
        ("type", "refusal"),
        ("call_id", "c1"),
        ("by", "permission"),
        ("rule", "unavailable"),
    ]
    assert end["type"] == "turn_end"


@pytest.mark.parametrize(
    "text", ["Exit code 2", *(f"Exit code 1\n{text}" for text in PERMISSION_TEXTS)]
)
def test_any_other_error_is_no_refusal(build, text):
    trajectory = build(
        INIT,
        _assistant("m1", _call("c1", command="cat log.txt")),
        _user(_result("c1", text, is_error=True)),
        RESULT,
    )
    assert [e["status"] for e in _of(trajectory, "tool_result")] == ["error"]
    assert _of(trajectory, "refusal") == []


def test_a_successful_result_that_quotes_a_refusal_is_ok(build):
    trajectory = build(INIT, _user(_result("c1", PERMISSION_TEXTS[0], is_error=False)), RESULT)
    assert _types(trajectory) == ["tool_result", "result"]
    assert trajectory.events[0]["status"] == "ok"


# The end of the run


def test_the_turn_cap_is_a_cap_hit_right_before_the_result(build):
    trajectory = build(INIT, _assistant("m1", _text()), CAPPED)
    cap, result = trajectory.events[-2:]
    assert (cap["type"], cap["cap"], cap["t_ms"]) == ("cap_hit", "turns", 9000)
    assert (result["type"], result["status"], result["num_turns"]) == ("result", "error", 2)
    assert trajectory.caps_hit == "turns"
    assert (trajectory.complete, trajectory.error_code) == (1, None)


def test_another_failed_result_is_no_cap_hit(build):
    failed = {**RESULT, "subtype": "error_during_execution", "is_error": True}
    trajectory = build(INIT, failed)
    assert _types(trajectory) == ["result"]
    assert trajectory.caps_hit is None


def test_a_cut_off_stream_keeps_its_events_and_is_incomplete(build):
    trajectory = build(
        INIT,
        _assistant("m1", _call("c1", command="ls")),
        _user(_result("c1")),
        '{"type":"assistant","mess',
    )
    assert _types(trajectory) == ["turn_start", "tool_call", "tool_result", "turn_end", "unknown"]
    assert trajectory.complete == 0
    assert trajectory.error_code is ErrorCode.TRAJECTORY_INCOMPLETE


def test_an_empty_stream_is_incomplete(build):
    trajectory = build()
    assert (trajectory.events, trajectory.complete) == ((), 0)
    assert to_jsonl(trajectory) == b""


def test_a_result_that_is_not_the_final_one_does_not_complete_the_run(build):
    more = _assistant("m2", _text())
    assert build(INIT, RESULT, more).complete == 0
    assert build(INIT, RESULT, more, RESULT).complete == 1
    assert build(INIT, RESULT, {"type": "system", "subtype": "status"}).complete == 1


def test_a_missing_stream_file_is_like_an_empty_one(tmp_path):
    trajectory = to_trajectory(tmp_path / "harness.jsonl", tmp_path / "hooks.jsonl")
    assert (trajectory.events, trajectory.complete, trajectory.hooks) == ((), 0, {})
    assert trajectory.summary["complete"] == 0
    assert trajectory.error_code is ErrorCode.TRAJECTORY_INCOMPLETE


@pytest.mark.parametrize("name", ["harness.jsonl", "hooks.jsonl"])
@pytest.mark.parametrize("kind", ["fifo", "folder", "link", "dangling"])
def test_anything_but_a_regular_file_is_refused_at_once(tmp_path, kind, name):
    """The harness can put it there, and opening a fifo would wait for a writer."""
    path = tmp_path / name
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "folder":
        path.mkdir()
    else:
        path.symlink_to(tmp_path / "other.jsonl")
    if kind == "link":
        (tmp_path / "other.jsonl").write_text(json.dumps(RESULT) + "\n")
    with pytest.raises(OSError):
        to_trajectory(tmp_path / "harness.jsonl", tmp_path / "hooks.jsonl")
    with pytest.raises(OSError):
        read_usage(path, "1.2.3")


# Usage

REPORTED = {
    "cost_usd": 0.41,
    "input_tokens": 342,
    "output_tokens": 17,
    "duration_ms": 9000,
    "num_turns": 2,
    "model": "model-a",
    "harness_version": "1.2.3",
}
FULL_RESULT = {**RESULT, "duration_ms": 9000, "usage": USAGE, "modelUsage": {"model-a": {}}}
NOTHING = {**dict.fromkeys(REPORTED), "harness_version": "1.2.3"}


@pytest.fixture
def usage(tmp_path):
    """The usage of a stream of these events, as a dict."""

    def usage(*events):
        path = tmp_path / "harness.jsonl"
        path.write_text("".join(f"{json.dumps(event)}\n" for event in events))
        return asdict(read_usage(path, "1.2.3"))

    return usage


def test_usage_comes_from_the_final_result(usage):
    earlier = {**FULL_RESULT, "total_cost_usd": 0.1, "num_turns": 1}
    turn = _assistant("m1", _text(), usage=dict.fromkeys(USAGE, 5))
    assert usage(INIT, turn, earlier, turn, FULL_RESULT) == REPORTED


@pytest.mark.parametrize(
    ("key", "unreported"),
    [
        ("total_cost_usd", ["cost_usd"]),
        ("usage", ["input_tokens", "output_tokens"]),
        ("duration_ms", ["duration_ms"]),
        ("num_turns", ["num_turns"]),
        ("modelUsage", ["model"]),
    ],
)
@pytest.mark.parametrize("value", ["missing", None, "text", -1])
def test_what_the_result_does_not_report_is_none(usage, key, unreported, value):
    result = {k: v for k, v in FULL_RESULT.items() if k != key}
    if value != "missing":
        result[key] = value
    assert usage(INIT, result) == {**REPORTED, **dict.fromkeys(unreported)}


@pytest.mark.parametrize("key", USAGE)
def test_a_missing_token_count_leaves_its_sum_unknown(usage, key):
    tokens = {k: v for k, v in USAGE.items() if k != key}
    shown_as = "output_tokens" if key == "output_tokens" else "input_tokens"
    assert usage({**FULL_RESULT, "usage": tokens}) == {**REPORTED, shown_as: None}


def test_a_reported_zero_is_zero_in_the_usage(usage):
    zeros = {
        "total_cost_usd": 0,
        "num_turns": 0,
        "duration_ms": 0,
        "usage": dict.fromkeys(USAGE, 0),
    }
    assert usage({**FULL_RESULT, **zeros}) == {
        **dict.fromkeys(REPORTED, 0),
        "model": "model-a",
        "harness_version": "1.2.3",
    }


def test_without_a_final_result_nothing_is_reported(usage, tmp_path):
    turn = _assistant("m1", _text())
    assert usage() == NOTHING
    assert usage(INIT, turn) == NOTHING
    assert usage(INIT, FULL_RESULT, turn) == NOTHING
    assert asdict(read_usage(tmp_path / "absent", "1.2.3")) == NOTHING


@pytest.mark.parametrize(
    ("used", "model"),
    [
        (["model-a", "model-b"], "model-b"),  # the one init names
        (["model-a", "model-c"], None),
        ([], None),
    ],
)
def test_the_model_of_several_is_the_one_the_run_was_started_with(usage, used, model):
    result = {**FULL_RESULT, "modelUsage": dict.fromkeys(used, {})}
    assert usage({**INIT, "model": "model-b"}, result)["model"] == model


# What `claude --version` prints

NAMED_VERSION = FORMS["name-first"].printed


@pytest.mark.parametrize(
    ("output", "version"),
    [
        *FORMS.values(),
        ("claude   9.9.9.1234\n", "9.9.9.1234"),
        ("9.9.9.1234 (Example Build, channel stable)", "9.9.9.1234"),
        ("2.1.358", "2.1.358"),
        ("claude 2.1.358-beta.1+x", "2.1.358-beta.1+x"),
    ],
)
def test_the_version_is_read_alone_with_or_without_the_name_before_it(output, version):
    assert version_in(output) == version


@pytest.mark.parametrize(
    "output",
    [
        "",
        "claude",
        "claude unknown",
        "claude (Example Build 7.8.9)",
        "claude: node 18.0.0 not found",
        "claude9.9.9",
        "claude\n9.9.9",
        "Node 18.0.0 is deprecated",
        f"Node 18.0.0 is deprecated\n{NAMED_VERSION}",
        "Proxy 192.0.2.10 in use",
        f"Proxy 192.0.2.10 in use\n{NAMED_VERSION}",
    ],
)
def test_a_number_after_anything_but_the_name_is_no_version(output):
    assert version_in(output) is None


# Unknown input


def test_every_unknown_line_is_kept_on_its_own(build):
    at = "2026-01-01T00:00:03.000Z"
    trajectory = build(
        INIT,
        {"type": "rate_limit_event", "written_at": at},
        {"type": "system", "subtype": "permission_denied", "written_at": at},
        {"type": "made_up_event"},
        "not JSON",
        "",
        '{"type":NaN}',
        "[1]",
        {"written_at": at},
        RESULT,
    )
    assert [(e["t_ms"], e["raw_type"]) for e in _of(trajectory, "unknown")] == [
        (3000, "rate_limit_event"),
        (3000, "system/permission_denied"),
        ("unavailable", "made_up_event"),
        ("unavailable", "unavailable"),
        ("unavailable", "unavailable"),
        ("unavailable", "unavailable"),
        ("unavailable", "unavailable"),
        (3000, "unavailable"),
    ]


def test_a_line_that_is_not_utf8_is_unknown(tmp_path):
    (tmp_path / "harness.jsonl").write_bytes(b'{"type":"\xff"}\n')
    (tmp_path / "hooks.jsonl").touch()
    trajectory = to_trajectory(tmp_path / "harness.jsonl", tmp_path / "hooks.jsonl")
    assert [e["raw_type"] for e in trajectory.events] == ["unavailable"]


def test_known_events_with_an_unknown_shape_are_unknown(build):
    trajectory = build(
        INIT,
        {"type": "assistant"},
        {"type": "user", "message": {"content": "MARKER"}},
        _user({"type": "made_up_block", "text": "MARKER"}, "MARKER"),
    )
    assert [e["raw_type"] for e in trajectory.events] == ["assistant", "user", "user", "user"]
    assert b"MARKER" not in to_jsonl(trajectory)


# Hooks


def test_hook_lines_are_joined_to_their_call(build):
    before = {"event": "PreToolUse", "at": 1, "tool": "Bash", "tool_use_id": "c1"}
    after = {**before, "event": "PostToolUse", "status": "ok"}
    trajectory = build(
        INIT,
        _assistant("m1", _call("c1", command="ls"), _call("c2", command="pwd")),
        _user(_result("c1")),
        RESULT,
        hooks=(
            before,
            {"event": "SubagentStop", "at": 1, "agent_id": "a1"},
            {**before, "tool_use_id": "other"},
            "not JSON",
            after,
        ),
    )
    assert trajectory.hooks == {"c1": (before, after), "c2": ()}


def test_a_hook_line_does_not_make_a_call_matched(build):
    line = {"event": "PostToolUse", "at": 1, "tool": "Bash", "tool_use_id": "c1", "status": "ok"}
    trajectory = build(INIT, _assistant("m1", _call("c1", command="ls")), hooks=(line,))
    assert _of(trajectory, "tool_call")[0]["unmatched"] is True


def test_hooks_that_never_fired_leave_no_file(tmp_path):
    (tmp_path / "harness.jsonl").write_text(json.dumps(RESULT) + "\n")
    trajectory = to_trajectory(tmp_path / "harness.jsonl", tmp_path / "hooks.jsonl")
    assert (trajectory.complete, trajectory.hooks) == (1, {})


# Missing fields and times


def test_a_missing_field_is_written_as_unavailable(build):
    usage = {key: value for key, value in USAGE.items() if key != "cache_read_input_tokens"}
    trajectory = build(
        INIT,
        _assistant("m1", {"type": "tool_use"}, usage=usage, at=None),
        _assistant("m2", _call("c1"), usage=None),
        _user({"type": "tool_result"}),
        {"type": "result"},
    )
    assert to_jsonl(trajectory).decode().splitlines() == [
        '{"v":1,"seq":1,"t_ms":"unavailable","type":"turn_start","turn":1}',
        '{"v":1,"seq":2,"t_ms":"unavailable","type":"tool_call","turn":1,'
        '"call_id":"unavailable","tool":"unavailable","args":"unavailable","parent":null,'
        '"unmatched":true}',
        '{"v":1,"seq":3,"t_ms":"unavailable","type":"turn_end","turn":1,'
        '"input_tokens":"unavailable","output_tokens":17}',
        '{"v":1,"seq":4,"t_ms":1000,"type":"turn_start","turn":2}',
        '{"v":1,"seq":5,"t_ms":1000,"type":"tool_call","turn":2,"call_id":"c1","tool":"Bash",'
        '"args":"unavailable","parent":null,"unmatched":true}',
        '{"v":1,"seq":6,"t_ms":1000,"type":"turn_end","turn":2,"input_tokens":"unavailable",'
        '"output_tokens":"unavailable"}',
        '{"v":1,"seq":7,"t_ms":2000,"type":"tool_result","call_id":"unavailable","status":"ok"}',
        '{"v":1,"seq":8,"t_ms":"unavailable","type":"result","status":"ok",'
        '"cost_usd":"unavailable","num_turns":"unavailable"}',
    ]


def test_a_reported_zero_stays_zero(build):
    usage = dict.fromkeys(USAGE, 0)
    trajectory = build(
        INIT, _assistant("m1", _text(), usage=usage), {**RESULT, "total_cost_usd": 0}
    )
    _, end, result = trajectory.events
    assert (end["input_tokens"], end["output_tokens"], result["cost_usd"]) == (0, 0, 0)


@pytest.mark.parametrize(
    ("times", "t_ms"),
    [
        ({"timestamp": "2026-01-01T00:00:01.250Z", "written_at": "2026-01-01T00:00:02Z"}, 1250),
        ({"written_at": "2026-01-01T01:00:02+01:00"}, 2000),
        ({"written_at": "2025-12-31T23:59:59Z"}, 0),
        ({"written_at": "2026-01-01T00:00:02"}, "unavailable"),
        ({"written_at": "soon"}, "unavailable"),
        ({}, "unavailable"),
    ],
)
def test_time_runs_from_the_init_event(build, times, t_ms):
    event = {"type": "made_up_event", **times}
    assert build(INIT, event).events[0]["t_ms"] == t_ms
    assert build(event, INIT).events[0]["t_ms"] == t_ms
    assert build(event).events[0]["t_ms"] == "unavailable"


# Forged numbers


def _with_number(event, key, number):
    """The line of ``event`` with ``number`` as its value of ``key``, digit for digit."""
    text = json.dumps(event)
    old = f'"{key}": {json.dumps({**USAGE, **RESULT}[key])}'
    assert text.count(old) == 1
    return text.replace(old, f'"{key}": {number}')


@pytest.mark.parametrize(
    "number",
    ["9" * 4300, "-1", "1e999", "-1e999"],  # JSON has no `Infinity`, but 1e999 is read as one
    ids=["huge", "negative", "infinite", "negative-infinite"],
)
@pytest.mark.parametrize(
    ("key", "shown_as"),
    [
        ("input_tokens", "input_tokens"),
        ("cache_read_input_tokens", "input_tokens"),
        ("cache_creation_input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
        ("total_cost_usd", "cost_usd"),
        ("num_turns", "num_turns"),
    ],
)
def test_a_forged_number_is_treated_like_a_missing_one(build, key, shown_as, number):
    turn, result = _assistant("m1", _text()), RESULT
    if key in USAGE:
        turn = _with_number(turn, key, number)
    else:
        result = _with_number(result, key, number)
    lines = to_jsonl(build(INIT, turn, result)).splitlines()
    _, end, last = (json.loads(line) for line in lines)
    shown = {"input_tokens": 342, "output_tokens": 17, "cost_usd": 0.41, "num_turns": 2}
    assert {name: {**end, **last}[name] for name in shown} == {**shown, shown_as: "unavailable"}


def test_huge_counts_whose_sum_has_too_many_digits_can_be_written(build):
    usage = dict.fromkeys(USAGE, 10**4300 - 1)
    trajectory = build(INIT, _assistant("m1", _text(), usage=usage), RESULT)
    assert b'"input_tokens":"unavailable","output_tokens":"unavailable"' in to_jsonl(trajectory)


@pytest.mark.parametrize(
    ("changed", "tokens"),
    [
        ({"input_tokens": 2**53 - 340}, (2**53, 17)),
        ({"input_tokens": 2**53 - 339}, ("unavailable", 17)),
        ({"output_tokens": 2**53}, (342, 2**53)),
        ({"output_tokens": 2**53 + 1}, (342, "unavailable")),
    ],
)
def test_a_count_and_a_sum_have_the_same_limit(build, changed, tokens):
    end = build(INIT, _assistant("m1", _text(), usage={**USAGE, **changed})).events[-1]
    assert (end["input_tokens"], end["output_tokens"]) == tokens


# Whether the model answered

ANSWER = _assistant("m1", _text())


def _failed(category="server_error"):
    return {**ANSWER, "error": category}


def _ended(status=None):
    return {**RESULT, "is_error": True, "api_error_status": status}


def _retry(status=None, category="overloaded"):
    return {"type": "system", "subtype": "api_retry", "error_status": status, "error": category}


@pytest.mark.parametrize(
    "events",
    [
        [INIT, ANSWER],
        [INIT, ANSWER, RESULT],
        [INIT, ANSWER, _ended()],
        [INIT, {**ANSWER, "error": None}, RESULT],
        [INIT, _retry(529), ANSWER],
        [INIT, ANSWER, _retry(529)],
        [INIT, _failed(), ANSWER, RESULT],
        [INIT, _ended(500), ANSWER, RESULT],
        [INIT, ANSWER, _ended(True)],
        [INIT, ANSWER, _ended("400")],
    ],
)
def test_a_run_in_which_the_model_answered_has_no_cause(events):
    assert unanswered(events) is None


@pytest.mark.parametrize(
    ("events", "cause"),
    [
        ([], "no reason given"),
        ([{}], "no reason given"),
        ([INIT], "no reason given"),
        ([INIT, RESULT], "no reason given"),
        ([INIT, _failed(), _ended(500)], "API error 500, server_error"),
        ([INIT, _failed()], "server_error"),
        ([INIT, ANSWER, _ended(500)], "API error 500"),
        ([INIT, ANSWER, _failed("rate_limit")], "rate_limit"),  # it answered only at first
        ([_failed(), _failed("overloaded"), _ended(500), _ended(529)], "API error 529, overloaded"),
        ([INIT, _retry(500, "server_error"), _retry(529)], "API error 529, overloaded"),
        ([INIT, _retry(category="cloud_credential_error")], "cloud_credential_error"),
        ([INIT, _retry(529), {"type": "system", "subtype": "other"}], "API error 529, overloaded"),
        # What ended the run counts, not an earlier try.
        ([INIT, _retry(529), _failed(), _ended()], "server_error"),
        ([INIT, _retry(529), _failed("Jordan Example"), _ended()], "no reason given"),
        ([INIT, _retry(529), _ended(401)], "API error 401"),
        ([INIT, _retry(529), _ended()], "API error 529, overloaded"),
    ],
)
def test_the_cause_comes_from_the_last_events(events, cause):
    assert unanswered(events) == cause


@pytest.mark.parametrize(
    ("category", "shown"),
    [
        ("a" * 40, True),
        ("a" * 41, False),
        ("", False),
        ("Jordan Example", False),
        ("server_error\n", False),
        ("Server_error", False),
        ("error_1", False),
        (["server_error"], False),
        (True, False),
    ],
)
def test_only_what_looks_like_a_category_is_shown(category, shown):
    cause = category if shown else "no reason given"
    assert unanswered([INIT, _failed(category)]) == cause
    assert unanswered([INIT, _retry(category=category)]) == cause


@pytest.mark.parametrize(
    ("status", "shown"),
    [
        (100, True),
        (599, True),
        (99, False),
        (600, False),
        (99999, False),
        (400.0, False),
        (True, False),
        ("400", False),
        (None, False),
    ],
)
def test_only_an_http_status_is_shown(status, shown):
    prefix = f"API error {status}, " if shown else ""
    assert unanswered([INIT, _failed(), _ended(status)]) == f"{prefix}server_error"
    assert unanswered([INIT, _retry(status)]) == f"{prefix}overloaded"


# Whether the provider refused the call

NO_STATUS = {**RESULT, "is_error": True}


@pytest.mark.parametrize(
    ("events", "code"),
    [
        ([INIT, _failed("invalid_request"), _ended(400)], "provider_error_400"),
        ([INIT, ANSWER, _ended(100)], "provider_error_100"),
        ([INIT, _ended(599)], "provider_error_599"),
        ([INIT, _failed("cloud_credential_error"), _ended()], "provider_error"),
        ([INIT, _failed("cloud_credential_error"), NO_STATUS], "provider_error"),
        ([INIT, _failed("Jordan Example"), NO_STATUS], "provider_error"),
        ([INIT, _ended(500), ANSWER, _failed(), _ended(529)], "provider_error_529"),
    ],
)
def test_a_run_that_the_provider_ended_has_its_status_at_most(build, events, code):
    assert build(*events).provider_error == code


@pytest.mark.parametrize(
    "events",
    [
        [],
        [INIT, ANSWER, RESULT],
        [INIT, ANSWER, _ended()],
        [INIT, ANSWER, NO_STATUS],
        [INIT, {**ANSWER, "error": None}, _ended()],
        [INIT, _failed(), ANSWER, _ended()],  # it went on after the error
        [INIT, _retry(529), _ended()],
        [INIT, ANSWER, CAPPED],
        # Not an error.
        [INIT, _failed(), RESULT],
        [INIT, _failed(), {**_ended(400), "is_error": False}],
        [INIT, _failed(), {**_ended(400), "is_error": "true"}],
        # Not the end of the run.
        [INIT, _failed()],
        [INIT, _failed(), _ended(400), ANSWER],
    ],
)
def test_a_run_that_ended_in_another_way_has_no_provider_error(build, events):
    assert build(*events).provider_error is None


@pytest.mark.parametrize("answer", [ANSWER, _failed()], ids=["answered", "failed"])
@pytest.mark.parametrize("status", [True, 99, 600, 99999, -400, 400.0, "400", [400]])
def test_a_status_that_is_none_gives_no_provider_error(build, status, answer):
    assert build(INIT, answer, _ended(status)).provider_error is None


# What never gets into the trajectory


def test_long_arguments_are_cut_to_200_characters(build):
    trajectory = build(INIT, _assistant("m1", _call("c1", command="x" * 300)))
    assert _args(trajectory) == ["x" * 200]


def test_a_secret_in_the_arguments_is_redacted(build):
    _, token = FAKE_TOKENS[0]
    trajectory = build(
        INIT,
        _assistant(
            "m1",
            _call("c1", command=f"curl -H 'X-Token: {token}' https://example.com"),
            _call("c2", "Read", file_path=f"{TASK}/work/{token}"),
            _call("c3", "made_up_tool", **{token: 1}),
            _call("c4", command="." * 190 + token),
        ),
    )
    assert "[REDACTED]" in _args(trajectory)[0]
    assert token[:8].encode() not in to_jsonl(trajectory)


@pytest.mark.parametrize(
    ("tool", "key"),
    [
        ("Read", "file_path"),
        ("Write", "file_path"),
        ("Edit", "file_path"),
        ("Bash", "command"),
        ("Glob", "pattern"),
        ("Grep", "pattern"),
        ("ToolSearch", "query"),
        ("Agent", "description"),
        ("made_up_tool", None),  # shows the names of its inputs
    ],
)
def test_a_configured_secret_value_is_redacted_before_the_cut(build, tool, key):
    # The cut goes through the second one, and would leave its first 10 characters.
    texts = [f"a {SECRET_VALUE} b", "." * 190 + SECRET_VALUE]
    calls = [
        _call(f"c{n}", tool, **({key: text} if key else {text: 1})) for n, text in enumerate(texts)
    ]
    events = (INIT, _assistant("m1", *calls))
    assert _args(build(*events)) == [texts[0], texts[1][:200]]

    # An iterator can be read only once, but has to do for every call.
    trajectory = build(*events, secret_values=iter([SECRET_VALUE]))
    assert _args(trajectory) == ["a [REDACTED] b", "." * 190 + "[REDACTED]"]
    assert SECRET_VALUE[:10] not in repr(trajectory)


@pytest.mark.parametrize(
    ("path", "secret", "shown"),
    [
        (f"{TASK}/work/{SECRET_VALUE}", SECRET_VALUE, "work/[REDACTED]"),
        # Making these paths relative would break up the value.
        (f"{TASK}/work/made//up", "made//up", f"{TASK}/work/[REDACTED]"),
        (f"{TASK}/work/made-up", "7/work/made-up", "/srv/example/tasks/[REDACTED]"),
    ],
)
def test_a_relative_path_leaves_no_part_of_a_secret_value(build, path, secret, shown):
    event = _assistant("m1", _call("c1", "Read", file_path=path))
    assert _args(build(INIT, event, secret_values=[secret])) == [shown]


def test_file_contents_and_result_bodies_are_never_copied(build):
    trajectory = build(
        INIT,
        _assistant(
            "m1",
            _call("c1", "Write", file_path=f"{TASK}/work/a", content="MARKER-WRITE"),
            _call(
                "c2",
                "Edit",
                file_path=f"{TASK}/work/a",
                old_string="MARKER-OLD",
                new_string="MARKER-NEW",
            ),
            _call("c3", "NotebookEdit", new_source="MARKER-CELL"),
            _text("MARKER-TEXT"),
        ),
        _user(
            _result("c1", "MARKER-BODY"),
            _result("c2", [{"type": "text", "text": "MARKER-BODY"}], is_error=True),
            _result("c3", f"{PERMISSION_TEXTS[0]} MARKER-BODY", is_error=True),
        ),
        {**RESULT, "result": "MARKER-FINAL"},
    )
    assert _args(trajectory) == ["work/a", "work/a", "new_source"]
    assert b"MARKER" not in to_jsonl(trajectory)


def test_text_is_written_as_utf8_with_only_the_escapes_json_needs(build):
    trajectory = build(INIT, _assistant("m1", _call("c1", command='é "x"\n\ud800')))
    data = to_jsonl(trajectory)
    assert '"args":"é \\"x\\"\\n\\ud800"'.encode() in data
    assert [json.loads(line) for line in data.splitlines()] == list(trajectory.events)
