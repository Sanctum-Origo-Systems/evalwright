"""``evalwright hook`` (FR-8a): one log line per event, denied tools blocked, failures closed."""

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from evalwright.adapters.claude_settings import render_settings
from evalwright.cli import hook as hook_module
from evalwright.cli import main as main_module
from evalwright.cli.hook import EVENTS, hook
from evalwright.cli.main import main
from evalwright.core.clock import FakeClock

NOW = 1_800_000_000
TOOLS = ("Read", "Glob", "Grep", "Write", "Edit")
OWN_TOOL = "mcp__evalwright__put_artifact"
MARKER = "MARKER-7f3a"

every_event = pytest.mark.parametrize("event", EVENTS)


@pytest.fixture
def task(tmp_path):
    """A task folder with the settings a parsed-only class gets."""
    task = tmp_path / "tasks" / "t-0001"
    for name in ("run", "work/sub", "artifacts"):
        (task / name).mkdir(parents=True)
    settings = render_settings(task, tmp_path, TOOLS, False)
    (task / "run/settings.json").write_bytes(settings)
    return task


@pytest.fixture
def run(monkeypatch, capsys):
    """Run one hook on ``data``, sent as JSON unless it's bytes."""

    def run(event, data, clock=None):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
        code = hook(event, clock or FakeClock(NOW))
        out, err = capsys.readouterr()
        return SimpleNamespace(code=code, out=out, err=err)

    return run


def payload(event, task, **changes):
    """A valid input for ``event``. A change to None removes the field."""
    data = {"cwd": str(task / "work"), "hook_event_name": event}
    if event == "SubagentStop":
        data |= {"agent_id": "a1", "agent_transcript_path": "/srv/transcripts/a1.jsonl"}
    else:
        data |= {"tool_name": "Read", "tool_use_id": "c1", "tool_input": {"file_path": "x"}}
    if event == "PostToolUse":
        data["tool_response"] = {"content": "x"}
    data |= changes
    return {key: value for key, value in data.items() if value is not None}


def log_lines(task):
    text = (task / "run/hooks.jsonl").read_text()
    assert text == "" or text.endswith("\n")
    return [json.loads(line) for line in text.splitlines()]


def set_rules(task, allow, deny):
    settings = {"permissions": {"allow": allow, "deny": deny}}
    (task / "run/settings.json").write_text(json.dumps(settings))


def assert_denied(result):
    assert result.code == 2
    assert_one_error_line(result.err)
    output = json.loads(result.out)["hookSpecificOutput"]
    reason = output.pop("permissionDecisionReason")
    assert output == {"hookEventName": "PreToolUse", "permissionDecision": "deny"}
    assert reason and reason in result.err


def assert_failed(event, result):
    if event == "PreToolUse":
        assert_denied(result)
    else:
        assert (result.code, result.out) == (1, "")
        assert_one_error_line(result.err)


def assert_one_error_line(err):
    assert err.endswith("\n")
    assert len(err.splitlines()) == 1
    assert "Traceback" not in err


def test_the_three_events_append_three_lines(task, run):
    pre = payload("PreToolUse", task, agent_id="a1")
    post = payload("PostToolUse", task)
    stop = payload("SubagentStop", task)
    clock = FakeClock(NOW)
    for data in (pre, post, stop):
        result = run(data["hook_event_name"], data, clock)
        assert (result.code, result.out, result.err) == (0, "", "")
        clock.advance(1)
    assert log_lines(task) == [
        {"event": "PreToolUse", "at": NOW, "tool": "Read", "tool_use_id": "c1", "agent_id": "a1"},
        {
            "event": "PostToolUse",
            "at": NOW + 1,
            "tool": "Read",
            "tool_use_id": "c1",
            "status": "ok",
        },
        {
            "event": "SubagentStop",
            "at": NOW + 2,
            "agent_id": "a1",
            "agent_transcript_path": "/srv/transcripts/a1.jsonl",
        },
    ]


@every_event
def test_the_command_reaches_the_handler(task, monkeypatch, event):
    data = json.dumps(payload(event, task)).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    monkeypatch.setattr(main_module, "SystemClock", lambda: FakeClock(NOW))
    assert main(["hook", event]) == 0
    assert [(line["event"], line["at"]) for line in log_lines(task)] == [(event, NOW)]


def test_an_unknown_event_is_a_usage_error():
    with pytest.raises(SystemExit) as exc:
        main(["hook", "Stop"])
    assert exc.value.code == 2


@pytest.mark.parametrize("tool", [*TOOLS, OWN_TOOL])
def test_a_tool_of_the_class_is_allowed(task, run, tool):
    result = run("PreToolUse", payload("PreToolUse", task, tool_name=tool))
    assert (result.code, result.out, result.err) == (0, "", "")
    [line] = log_lines(task)
    assert line["tool"] == tool
    assert "status" not in line


@pytest.mark.parametrize(
    "tool",
    ["Bash", "WebFetch", "WebSearch", "Task", "read", "", "mcp__other__x", "mcp__evalwright"],
)
def test_any_other_tool_is_denied(task, run, tool):
    assert_denied(run("PreToolUse", payload("PreToolUse", task, tool_name=tool)))
    [line] = log_lines(task)
    assert (line["tool"], line["tool_use_id"], line["status"]) == (tool, "c1", "denied")


@pytest.mark.parametrize(
    ("allow", "deny", "tool", "allowed"),
    [
        (["Read"], ["Read"], "Read", False),
        (["Read(//x/**)"], ["Read"], "Read", False),
        ([OWN_TOOL], [OWN_TOOL], OWN_TOOL, False),
        (["mcp__evalwright__*"], ["mcp__evalwright__*"], OWN_TOOL, False),
        (["Read"], ["Read(//x/**)"], "Read", True),
        (["Bash(ls)"], ["Bash(gh:*)"], "Bash", True),
        ([], [], OWN_TOOL, True),
        ([], [], "Read", False),
        (["Read(//x/**)"], [], "Grep", True),
        (["Read(//x/**)"], [], "Write", False),
        (["mcp__other__*"], [], "mcp__other__x", True),
        (["*"], [], "Bash", False),
    ],
)
def test_the_rules_decide_by_tool_name(task, run, allow, deny, tool, allowed):
    set_rules(task, allow, deny)
    result = run("PreToolUse", payload("PreToolUse", task, tool_name=tool))
    if allowed:
        assert (result.code, result.out) == (0, "")
    else:
        assert_denied(result)


@every_event
@pytest.mark.parametrize(
    "raw",
    [b"", b"not json " + MARKER.encode(), b"\xff\xfe\xfa", b'["cwd"]', b"null", b"[" * 200_000],
    ids=["empty", "text", "bytes", "array", "null", "deep"],
)
def test_stdin_that_is_not_an_object_fails(run, event, raw):
    result = run(event, raw)
    assert_failed(event, result)
    assert MARKER not in result.out + result.err


@pytest.mark.parametrize(
    ("event", "field"),
    [
        ("PreToolUse", "cwd"),
        ("PreToolUse", "tool_name"),
        ("PostToolUse", "cwd"),
        ("PostToolUse", "tool_name"),
        ("SubagentStop", "cwd"),
        ("SubagentStop", "agent_id"),
        ("SubagentStop", "agent_transcript_path"),
    ],
)
@pytest.mark.parametrize("value", [None, 7, [MARKER]], ids=["missing", "number", "list"])
def test_a_missing_or_wrongly_typed_field_fails(task, run, event, field, value):
    result = run(event, payload(event, task, **{field: value}))
    assert_failed(event, result)
    assert MARKER not in result.out + result.err
    assert not (task / "run/hooks.jsonl").exists()


@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
@pytest.mark.parametrize("field", ["tool_use_id", "agent_id"])
def test_a_wrongly_typed_identifier_fails(task, run, event, field):
    assert_failed(event, run(event, payload(event, task, **{field: 7})))


@every_event
def test_no_task_folder_fails(tmp_path, run, event):
    assert_failed(event, run(event, payload(event, tmp_path)))


@every_event
def test_missing_settings_fail(task, run, event):
    (task / "run/settings.json").unlink()
    assert_failed(event, run(event, payload(event, task)))
    assert not (task / "run/hooks.jsonl").exists()


@every_event
@pytest.mark.parametrize("cwd", ["", "work", "/a\0b"])
def test_a_cwd_that_is_no_absolute_path_fails(task, run, monkeypatch, event, cwd):
    monkeypatch.chdir(task)
    assert_failed(event, run(event, payload(event, task, cwd=cwd)))


@every_event
@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        "{}",
        '{"permissions": []}',
        '{"permissions": {"allow": ["Read"]}}',
        '{"permissions": {"deny": []}}',
        '{"permissions": {"allow": "Read", "deny": []}}',
        '{"permissions": {"allow": ["Read"], "deny": [1]}}',
    ],
)
def test_invalid_settings_fail(task, run, event, text):
    (task / "run/settings.json").write_text(text)
    assert_failed(event, run(event, payload(event, task)))


@every_event
def test_settings_that_cannot_be_read_fail(task, run, event):
    (task / "run/settings.json").unlink()
    (task / "run/settings.json").mkdir()
    assert_failed(event, run(event, payload(event, task)))


@every_event
def test_a_log_that_is_a_folder_fails(task, run, event):
    (task / "run/hooks.jsonl").mkdir()
    assert_failed(event, run(event, payload(event, task)))


@every_event
def test_a_log_that_is_a_symlink_fails(task, run, tmp_path, event):
    target = tmp_path / "target"
    target.write_text("before\n")
    (task / "run/hooks.jsonl").symlink_to(target)
    assert_failed(event, run(event, payload(event, task)))
    assert target.read_text() == "before\n"


@every_event
def test_a_short_log_write_fails(task, run, monkeypatch, event):
    real_write = os.write
    monkeypatch.setattr(hook_module.os, "write", lambda fd, data: real_write(fd, data[:5]))
    result = run(event, payload(event, task))
    monkeypatch.undo()
    assert_failed(event, result)


def test_the_line_is_one_write_in_append_mode(task, run, monkeypatch):
    (task / "run/hooks.jsonl").write_text('{"event": "earlier"}\n')
    writes = []
    real_write = os.write

    def write(fd, data):
        writes.append(data)
        os.lseek(fd, 0, os.SEEK_SET)  # append mode ignores the position
        return real_write(fd, data)

    monkeypatch.setattr(hook_module.os, "write", write)
    run("PreToolUse", payload("PreToolUse", task))
    monkeypatch.undo()
    assert len(writes) == 1
    assert [line["event"] for line in log_lines(task)] == ["earlier", "PreToolUse"]


@every_event
def test_an_unexpected_exception_fails(task, run, event):
    class BrokenClock(FakeClock):
        def now(self):
            raise RuntimeError(f"line one\n{MARKER}")

    result = run(event, payload(event, task), BrokenClock(NOW))
    assert_failed(event, result)
    assert MARKER not in result.out + result.err


@every_event
@pytest.mark.parametrize("cwd", ["work", "work/sub", "work/deleted", "artifacts", "."])
def test_the_line_goes_to_the_task_that_holds_cwd(task, run, event, cwd):
    assert run(event, payload(event, task, cwd=str(task / cwd))).code == 0
    assert len(log_lines(task)) == 1


@pytest.fixture
def fake_task(task):
    """A task folder made by the harness inside ``work/``, with settings that allow ``Bash``."""
    fake = task / "work"
    (fake / "run").mkdir()
    (fake / "work").mkdir()
    set_rules(fake, ["Bash"], [])
    return fake


def contents(folder: Path):
    return {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}


@pytest.mark.parametrize("cwd", ["work", "work/work"])
def test_a_fake_task_folder_inside_work_is_ignored(task, fake_task, run, cwd):
    before = contents(fake_task)
    data = payload("PreToolUse", task, cwd=str(task / cwd), tool_name="Bash")
    assert_denied(run("PreToolUse", data))
    assert contents(fake_task) == before
    assert [line["status"] for line in log_lines(task)] == ["denied"]


@pytest.mark.parametrize("broken", ["run", "run/settings.json"])
def test_an_unreadable_task_folder_is_not_passed_over_for_a_fake_one(task, fake_task, run, broken):
    # A link to itself: an error other than "not there", which works for root too.
    (task / "run/settings.json").unlink()
    if broken == "run":
        (task / "run").rmdir()
    (task / broken).symlink_to(task / broken)
    before = contents(fake_task)
    assert_denied(run("PreToolUse", payload("PreToolUse", task, tool_name="Bash")))
    assert contents(fake_task) == before


@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
@pytest.mark.parametrize("tool", ["Write", "Bash"])
def test_no_argument_or_response_text_is_logged_or_printed(task, run, event, tool):
    command = "echo " + "z" * 995
    tool_input = {"command": command, "content": f"line\n{MARKER}\n"}
    data = payload(event, task, tool_name=tool, tool_input=tool_input)
    data["tool_response"] = {"is_error": True, "content": MARKER}
    result = run(event, data)
    written = (task / "run/hooks.jsonl").read_text() + result.out + result.err
    assert MARKER not in written
    assert "echo" not in written
    assert "zzz" not in written


@every_event
def test_long_identifiers_are_cut_to_200_characters(task, run, event):
    ids = {"agent_id": "a" * 1000}
    if event != "SubagentStop":
        ids |= {"tool_name": OWN_TOOL + "t" * 1000, "tool_use_id": "c" * 1000}
    assert run(event, payload(event, task, **ids)).code == 0
    [line] = log_lines(task)
    assert line["agent_id"] == "a" * 200
    if event != "SubagentStop":
        assert line["tool"] == (OWN_TOOL + "t" * 1000)[:200]
        assert line["tool_use_id"] == "c" * 200


def test_a_long_tool_name_is_checked_whole(task, run):
    set_rules(task, ["x" * 200], [])
    assert_denied(run("PreToolUse", payload("PreToolUse", task, tool_name="x" * 1000)))
    assert log_lines(task)[0]["tool"] == "x" * 200


@pytest.mark.parametrize(
    ("response", "status"),
    [
        ({"is_error": True}, "error"),
        ({"is_error": False}, "ok"),
        ({"is_error": "true"}, "ok"),
        ({}, "ok"),
        ("text", "ok"),
        ([{"is_error": True}], "ok"),
        (None, "ok"),
    ],
)
def test_the_status_is_the_responses_is_error(task, run, response, status):
    run("PostToolUse", payload("PostToolUse", task, tool_response=response))
    assert [line["status"] for line in log_lines(task)] == [status]


# What the model is told after it wrote a review.json that isn't valid JSON

# The quotation marks around "Quick Brown Fox" aren't escaped, and "é" is two bytes but one column.
UNESCAPED = """\
{"schema": "review.v1", "source": "fixture://mr-none-check",
 "comments": [
  {"file": "src/greet.py", "line": 12, "severity": "major",
   "comment": "The café greeting for "Quick Brown Fox" fails if the name is None.",
   "evidence": "src/greet.py:10-14"}
 ]}
"""
ESCAPED = UNESCAPED.replace('"Quick Brown Fox"', r"\"Quick Brown Fox\"")
# Where the first text that isn't escaped begins, counted in characters.
PLACE = f"line 4, column {UNESCAPED.splitlines()[3].index('Quick') + 1}"
TOLD = (
    "artifacts/review.json is not valid JSON ({}), so the review would be lost. Correct the "
    'file and change nothing else in the review. A quotation mark inside a text is written as \\".'
)


@pytest.fixture
def wrote(task, run):
    """Run the hook for a call that has left ``raw`` in the review. Gives what the model is told."""

    def wrote(raw=None, *, path=None, event="PostToolUse", **changes):
        review = task / "artifacts/review.json"
        if raw is not None:
            review.write_bytes(raw if isinstance(raw, bytes) else raw.encode())
        tool_input = {"file_path": str(path or review), "content": MARKER}
        data = payload(event, task, **{"tool_name": "Write", "tool_input": tool_input} | changes)
        result = run(event, data)
        assert (result.code, result.err) == (0, "")
        assert len(log_lines(task)) == 1
        if result.out == "":
            return None
        output = json.loads(result.out)
        assert output.keys() == {"hookSpecificOutput"}
        answer = output["hookSpecificOutput"]
        assert answer.pop("hookEventName") == "PostToolUse"
        [(key, text)] = answer.items()
        assert key == "additionalContext"
        return text

    return wrote


@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_the_model_is_told_where_its_review_is_no_json(task, wrote, tool):
    assert wrote(UNESCAPED, tool_name=tool) == TOLD.format(PLACE)
    # It stays as it is: only the model corrects it.
    assert (task / "artifacts/review.json").read_text() == UNESCAPED


@pytest.mark.parametrize("text", [ESCAPED, "[]", "{}"], ids=["review", "list", "object"])
def test_the_model_is_told_nothing_about_valid_json(wrote, text):
    assert wrote(text) is None


@pytest.mark.parametrize(
    "raw",
    [b'{"a": "\xff"}', b'{"a": 1, "a": 2}', b'{"a": NaN}', b"[" * (1 << 20), b"1" * (1 << 20)],
    ids=["bytes", "repeated-key", "constant", "deep", "long-number"],
)
def test_an_error_without_a_place_is_told_without_one(wrote, raw):
    reason = "it isn't UTF-8, repeats a key, or has a value that can't be read"
    assert wrote(raw) == TOLD.format(reason)


def test_the_model_is_told_nothing_of_what_is_in_the_file(wrote):
    text = wrote(f'{{"{MARKER}": "{MARKER}" {MARKER}\n}}')
    assert text == TOLD.format("line 1, column 31")


@pytest.mark.parametrize("path", ["work/review.json", "artifacts/notes.json", "artifacts", "\0"])
def test_a_call_on_another_path_is_not_checked(task, wrote, path):
    assert wrote(UNESCAPED, path=f"{task}/{path}") is None


@pytest.mark.parametrize("tool", ["Read", "Glob", OWN_TOOL])
def test_a_call_that_does_not_write_is_not_checked(wrote, tool):
    assert wrote(UNESCAPED, tool_name=tool) is None


def test_nothing_is_checked_before_the_call(wrote):
    assert wrote(UNESCAPED, event="PreToolUse") is None


@pytest.mark.parametrize("tool_input", [None, "x", {}, {"file_path": 7}])
def test_a_call_without_a_path_is_not_checked(wrote, tool_input):
    assert wrote(UNESCAPED, tool_input=tool_input) is None


@pytest.mark.parametrize("path", ["../artifacts/review.json", "{link}/artifacts/review.json"])
def test_another_spelling_of_the_path_is_the_same_file(task, wrote, tmp_path, path):
    (tmp_path / "link").symlink_to(task)
    assert wrote(UNESCAPED, path=path.format(link=tmp_path / "link")) == TOLD.format(PLACE)


@pytest.mark.parametrize("kind", ["missing", "folder", "fifo", "link", "too-large"])
def test_a_review_that_is_no_safe_file_is_left_to_the_runner(task, wrote, tmp_path, kind):
    review = task / "artifacts/review.json"
    if kind == "folder":
        review.mkdir()
    elif kind == "fifo":
        os.mkfifo(review)  # opening it the ordinary way would wait for a writer
    elif kind == "link":
        (tmp_path / "target").write_text(UNESCAPED)
        review.symlink_to(tmp_path / "target")
    elif kind == "too-large":
        review.write_bytes(b"[" * ((1 << 20) + 1))
    assert wrote(path=review) is None


def test_a_reader_that_is_gone_does_not_unblock_a_call(task):
    # In its own process: Python's flush at exit could still turn exit code 2 into 120.
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        done = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from evalwright.cli.main import main; sys.exit(main())",
                "hook",
                "PreToolUse",
            ],
            input=json.dumps(payload("PreToolUse", task, tool_name="Bash")).encode(),
            stdout=write_end,
            stderr=write_end,
        )
    finally:
        os.close(write_end)
    assert done.returncode == 2
    assert log_lines(task)[0]["status"] == "denied"
