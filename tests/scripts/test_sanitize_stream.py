"""scripts/sanitize_stream.py: recorded streams lose every machine detail before commit."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "sanitize_stream.py"
_spec = importlib.util.spec_from_file_location("sanitize_stream", _PATH)
san = importlib.util.module_from_spec(_spec)
sys.modules["sanitize_stream"] = san  # dataclasses look their module up while it loads
_spec.loader.exec_module(san)

HOME = "/home/jordan"
USER = "jordan"
SESSION = "3f2b9c1e-7a4d-4e8b-9c2a-1b5d6e7f8a90"

# A fictitious stream in the shape the harness writes: init, a tool call, its result, the end.
RECORDING = [
    {
        "type": "system",
        "subtype": "init",
        "cwd": f"{HOME}/evalwright/tasks/7/work",
        "session_id": SESSION,
        "tools": ["Read", "Bash", "mcp__evalwright__report_status", "mcp__notes__search"],
        "mcp_servers": [
            {"name": "evalwright", "status": "connected"},
            {"name": "notes", "status": "connected"},
        ],
        "slash_commands": ["standup"],
        "agents": ["helper"],
        "model": "example-model",
    },
    {
        "type": "assistant",
        "session_id": SESSION,
        "message": {
            "id": "msg_01AbCdEfGhIjKlMnOpQrStUv",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_01",
                    "name": "Read",
                    "input": {"file_path": f"{HOME}/evalwright/tasks/7/work/clone/app.py"},
                }
            ],
        },
    },
    {
        "type": "user",
        "session_id": SESSION,
        "uuid": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_01",
                    "content": f"The quick brown fox. Owner: {USER}, see {HOME}/notes.txt",
                }
            ]
        },
    },
    {"type": "result", "subtype": "success", "session_id": SESSION, "num_turns": 2},
]


def _lines(events) -> list[str]:
    return [json.dumps(event) for event in events]


def _sanitize(events=RECORDING):
    out, sanitizer = san.sanitize_lines(_lines(events), HOME, USER)
    return out, sanitizer


def test_the_raw_recording_fails_the_check():
    found = list(san.leftovers(_lines(RECORDING), HOME, USER))
    kinds = {finding.split(": ", 1)[1] for finding in found}
    assert {
        "home path",
        "user name",
        "session or message UUID",
        "message ID",
        "tool list",
        "MCP server list",
        "setup list",
    } <= kinds


def test_the_sanitized_recording_passes_and_keeps_every_event():
    out, _ = _sanitize()
    assert list(san.leftovers(out, HOME, USER)) == []
    assert [json.loads(line)["type"] for line in out] == [e["type"] for e in RECORDING]


def test_paths_and_the_user_name_are_replaced():
    out, _ = _sanitize()
    init = json.loads(out[0])
    assert init["cwd"] == "/home/example/evalwright/tasks/7/work"
    result = json.loads(out[2])["message"]["content"][0]["content"]
    assert result == "The quick brown fox. Owner: example, see /home/example/notes.txt"


def test_one_session_id_maps_to_one_fake_everywhere():
    out, sanitizer = _sanitize()
    sessions = {json.loads(line)["session_id"] for line in out}
    assert sessions == {"00000000-0000-4000-8000-000000000001"}
    assert SESSION not in "\n".join(out)
    assert len(sanitizer.ids) == 2


def test_tool_use_ids_are_kept_so_calls_still_join_their_results():
    out, _ = _sanitize()
    call = json.loads(out[1])["message"]["content"][0]["id"]
    result = json.loads(out[2])["message"]["content"][0]["tool_use_id"]
    assert call == result == "toolu_01"


def test_only_built_in_tools_and_the_own_mcp_server_stay():
    out, sanitizer = _sanitize()
    init = json.loads(out[0])
    assert init["tools"] == ["Read", "Bash", "mcp__evalwright__report_status"]
    assert init["mcp_servers"] == [{"name": "evalwright", "status": "connected"}]
    assert init["slash_commands"] == [] and init["agents"] == []
    assert sanitizer.dropped == 4


def test_a_line_that_is_not_json_is_kept_and_rewritten():
    out, _ = san.sanitize_lines([f"warning: cache at {HOME}/.cache"], HOME, USER)
    assert out == ["warning: cache at /home/example/.cache"]


def test_the_user_name_inside_a_longer_word_is_left_alone():
    out, _ = san.sanitize_lines([json.dumps({"type": "x", "text": "jordanian"})], HOME, USER)
    assert json.loads(out[0])["text"] == "jordanian"


def test_an_email_address_fails_the_check_and_is_rewritten():
    line = json.dumps({"type": "x", "text": "mail sam@example.org, then Sam@Example.org, kim@x.io"})
    assert list(san.leftovers([line], HOME, USER)) == ["line 1: e-mail address"]
    out, _ = san.sanitize_lines([line], HOME, USER)
    text = json.loads(out[0])["text"]
    assert text == "mail user1@example.com, then user1@example.com, user2@example.com"
    assert list(san.leftovers(out, HOME, USER)) == []


def test_cli_writes_sanitized_output(tmp_path, capsys):
    recording = tmp_path / "raw.jsonl"
    recording.write_text("\n".join(_lines(RECORDING)) + "\n")
    out = tmp_path / "clean.jsonl"
    assert san.main([str(recording), str(out), "--home", HOME, "--user", USER]) == 0
    assert list(san.leftovers(out.read_text().splitlines(), HOME, USER)) == []
    assert capsys.readouterr().out.strip() == (
        "sanitized 4 lines: 2 IDs replaced, 4 setup entries dropped"
    )


def test_cli_refuses_and_writes_nothing_when_something_is_left(tmp_path, monkeypatch):
    recording = tmp_path / "raw.jsonl"
    recording.write_text("\n".join(_lines(RECORDING)) + "\n")
    out = tmp_path / "clean.jsonl"
    monkeypatch.setattr(san.Sanitizer, "text", lambda self, value: value)
    assert san.main([str(recording), str(out), "--home", HOME, "--user", USER]) == 1
    assert not out.exists()


@pytest.mark.parametrize(("home", "user"), [("/", USER), (HOME, "jo")])
def test_cli_rejects_a_home_or_user_too_vague_to_sanitize(tmp_path, home, user):
    recording = tmp_path / "raw.jsonl"
    recording.write_text("{}\n")
    with pytest.raises(SystemExit) as exc:
        san.main([str(recording), str(tmp_path / "o"), "--home", home, "--user", user])
    assert exc.value.code == 2


def test_a_home_that_does_not_contain_the_user_name_is_replaced():
    line = json.dumps({"type": "x", "cwd": "/srv/u1001/evalwright/tasks/1/work"})
    out, _ = san.sanitize_lines([line], "/srv/u1001", USER)
    assert json.loads(out[0])["cwd"] == "/home/example/evalwright/tasks/1/work"
    assert list(san.leftovers([line], "/srv/u1001", USER)) == ["line 1: home path"]


def test_a_uuid_in_free_text_is_replaced_like_the_session_id():
    text = f"transcript at sessions/{SESSION}.jsonl"
    lines = [json.dumps({"type": "x", "session_id": SESSION}), json.dumps({"type": "y", "t": text})]
    out, _ = san.sanitize_lines(lines, HOME, USER)
    assert (
        json.loads(out[1])["t"]
        == "transcript at sessions/00000000-0000-4000-8000-000000000001.jsonl"
    )


def test_an_id_key_that_is_not_a_uuid_is_mapped_too():
    line = json.dumps({"type": "x", "request_id": "req_011CAbCdEfGhIjKlMnOpQrSt"})
    out, _ = san.sanitize_lines([line], HOME, USER)
    assert json.loads(out[0])["request_id"] == "00000000-0000-4000-8000-000000000001"


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("projects/-home-jordan-evalwright/s.jsonl", "projects/-home-example-evalwright/s.jsonl"),
        ("host jordan-laptop", "host example-laptop"),
        ("Author: Jordan <x>", "Author: example <x>"),
        ("JORDAN was here", "example was here"),
    ],
)
def test_the_user_name_is_replaced_next_to_hyphens_and_in_any_case(raw, clean):
    out, _ = san.sanitize_lines([raw], HOME, USER)
    assert out == [clean]
    assert list(san.leftovers([raw], HOME, USER))
    assert list(san.leftovers(out, HOME, USER)) == []


def test_a_path_that_only_starts_with_the_home_is_not_the_home():
    line = json.dumps({"type": "x", "p": "/home/jordanb/x"})
    out, _ = san.sanitize_lines([line], "/home/jordan", "zzz")
    assert json.loads(out[0])["p"] == "/home/jordanb/x"
    assert list(san.leftovers([line], "/home/jordan", "zzz")) == []


@pytest.mark.parametrize("pin", ["react@18.2.0", "pkg@1.2.3", "npx create-app@latest"])
def test_a_package_pin_is_not_an_email(pin):
    assert list(san.leftovers([json.dumps({"type": "x", "c": pin})], HOME, USER)) == []


def test_tools_given_as_objects_are_filtered_by_name():
    init = {"type": "system", "tools": [{"name": "Read"}, {"name": "mcp__notes__x"}, 7]}
    out, sanitizer = san.sanitize_lines([json.dumps(init)], HOME, USER)
    assert json.loads(out[0])["tools"] == [{"name": "Read"}]
    assert sanitizer.dropped == 2
    assert list(san.leftovers([json.dumps(init)], HOME, USER)) == [
        "line 1: another MCP server's tool",
        "line 1: tool list",
    ]


def test_the_user_name_after_a_hyphen_is_replaced():
    out, _ = san.sanitize_lines(["runner build-jordan-01"], "/srv/u1001", USER)
    assert out == ["runner build-example-01"]


def test_the_slug_form_of_a_home_without_the_user_name_is_replaced():
    raw = "projects/-srv-u1001-evalwright/s.jsonl"
    out, _ = san.sanitize_lines([raw], "/srv/u1001", USER)
    assert out == ["projects/-home-example-evalwright/s.jsonl"]
    assert list(san.leftovers([raw], "/srv/u1001", USER)) == ["line 1: home path"]


def test_a_dotted_user_name_and_its_slug_home_are_replaced():
    home, user = "/home/jordan.blake", "jordan.blake"
    raw = [
        "projects/-home-jordan-blake-evalwright/s.jsonl",
        "cd /home/jordan.blake/x",
        "owner jordan.blake",
        "tag jordan-blake",
    ]
    out, _ = san.sanitize_lines(raw, home, user)
    assert out == [
        "projects/-home-example-evalwright/s.jsonl",
        "cd /home/example/x",
        "owner example",
        "tag example",
    ]
    assert list(san.leftovers(out, home, user)) == []


def test_a_part_of_the_user_name_is_flagged_but_not_guessed_at():
    line = "Author: Jordan B"
    out, _ = san.sanitize_lines([line], "/home/jordan.blake", "jordan.blake")
    assert out == [line]
    assert list(san.leftovers(out, "/home/jordan.blake", "jordan.blake")) == [
        "line 1: part of the user name"
    ]


def test_a_request_id_in_free_text_is_replaced():
    lines = [
        json.dumps({"type": "x", "request_id": "req_011CAbCdEfGhIjKlMnOpQrSt"}),
        json.dumps({"type": "y", "error": "failed, request ID req_011CAbCdEfGhIjKlMnOpQrSt"}),
        json.dumps({"type": "z", "error": "another: req_022DAbCdEfGhIjKlMnOpQrSt"}),
    ]
    out, _ = san.sanitize_lines(lines, HOME, USER)
    fake = json.loads(out[0])["request_id"]
    assert json.loads(out[1])["error"] == f"failed, request ID {fake}"
    assert "req_022DAbCdEfGhIjKlMnOpQrSt" not in out[2]
    assert list(san.leftovers(lines, HOME, USER))
    assert list(san.leftovers(out, HOME, USER)) == []


@pytest.mark.parametrize("user", ["example", "home", "Example"])
def test_cli_rejects_a_user_that_is_part_of_the_fakes(tmp_path, user):
    recording = tmp_path / "raw.jsonl"
    recording.write_text("{}\n")
    with pytest.raises(SystemExit) as exc:
        san.main([str(recording), str(tmp_path / "o"), "--home", "/srv/x1", "--user", user])
    assert exc.value.code == 2


def test_a_part_is_flagged_even_when_the_other_part_is_short():
    line = "Reviewed by Blake"
    assert list(san.leftovers([line], "/home/jo.blake", "jo.blake")) == [
        "line 1: part of the user name"
    ]


def test_another_mcp_servers_tool_is_replaced_in_tool_calls_and_flagged_raw():
    call = {
        "type": "assistant",
        "message": {
            "content": [{"type": "tool_use", "id": "toolu_2", "name": "mcp__notes__search"}]
        },
    }
    raw = [json.dumps(call)]
    assert "line 1: another MCP server's tool" in list(san.leftovers(raw, HOME, USER))
    out, _ = san.sanitize_lines(raw, HOME, USER)
    assert json.loads(out[0])["message"]["content"][0]["name"] == "mcp__other__tool"
    assert list(san.leftovers(out, HOME, USER)) == []


def test_a_local_agent_or_skill_call_is_flagged():
    def call(name, **inp):
        block = {"type": "tool_use", "id": "t", "name": name, "input": inp}
        return json.dumps({"type": "assistant", "message": {"content": [block]}})

    assert list(san.leftovers([call("Task", subagent_type="general-purpose")], HOME, USER)) == []
    assert list(san.leftovers([call("Task", subagent_type="my-helper")], HOME, USER)) == [
        "line 1: local agent name"
    ]
    assert list(san.leftovers([call("Skill", skill="x")], HOME, USER)) == [
        "line 1: local skill call"
    ]


@pytest.mark.parametrize("word", ["msg_received", "req_payload1", "msg_0short"])
def test_ordinary_identifiers_are_not_taken_for_message_ids(word):
    out, _ = san.sanitize_lines([f"handler {word}"], HOME, USER)
    assert out == [f"handler {word}"]


def test_a_raw_id_inside_a_longer_token_is_left_alone():
    lines = [json.dumps({"type": "x", "session_id": "abcdef1234"}), "file abcdef1234_backup"]
    out, _ = san.sanitize_lines(lines, HOME, USER)
    assert out[1] == "file abcdef1234_backup"


def test_sanitizing_twice_changes_nothing():
    once, _ = _sanitize()
    twice, _ = san.sanitize_lines(once, HOME, USER)
    assert twice == once


@pytest.mark.parametrize("user", ["user1", "User12", "com", "msg", "req", "other", "tool"])
def test_cli_rejects_a_user_the_script_writes_itself(tmp_path, user):
    recording = tmp_path / "raw.jsonl"
    recording.write_text("{}\n")
    with pytest.raises(SystemExit) as exc:
        san.main([str(recording), str(tmp_path / "o"), "--home", "/srv/x1", "--user", user])
    assert exc.value.code == 2


@pytest.mark.parametrize("home", ["/home/example", "/home/example/", "/home/example/sub"])
def test_cli_rejects_the_fake_home(tmp_path, home):
    recording = tmp_path / "raw.jsonl"
    recording.write_text("{}\n")
    with pytest.raises(SystemExit) as exc:
        san.main([str(recording), str(tmp_path / "o"), "--home", home, "--user", "zed1x"])
    assert exc.value.code == 2


# What a subscription login adds to the stream: the credential's expiry on the result, and the
# account's usage and overage state on a rate-limit event. Fictitious values.
ACCOUNT_EVENTS = [
    {
        "type": "rate_limit_event",
        "session_id": SESSION,
        "rate_limit_info": {
            "status": "allowed",
            "resetsAt": 1700000000,
            "rateLimitType": "five_hour",
            "overageStatus": "rejected",
            "overageDisabledReason": "out_of_credits",
            "unifiedWindows": {"five_hour": {"utilization": 0.18}},
        },
    },
    {
        "type": "result",
        "subtype": "success",
        "session_id": SESSION,
        "num_turns": 1,
        "credential_expires_at": "2030-01-01T00:00:00.000Z",
    },
]


def test_account_details_fail_the_check_raw():
    found = {f.split(": ", 1)[1] for f in san.leftovers(_lines(ACCOUNT_EVENTS), HOME, USER)}
    assert {"account usage", "account detail"} <= found


def test_account_details_are_dropped_and_only_the_rate_limit_status_stays():
    out, _ = _sanitize(ACCOUNT_EVENTS)
    rate, result = (json.loads(line) for line in out)
    assert rate["rate_limit_info"] == {"status": "allowed"}
    assert "credential_expires_at" not in result
    assert result["num_turns"] == 1
    assert list(san.leftovers(out, HOME, USER)) == []


def test_a_thinking_signature_becomes_a_fixed_placeholder():
    event = {
        "type": "assistant",
        "message": {
            "content": [{"type": "thinking", "thinking": "", "signature": "Q0FRUzdRVUtFQWdr" * 8}]
        },
    }
    out, _ = _sanitize([event])
    block = json.loads(out[0])["message"]["content"][0]
    assert block["signature"] == san.FAKE_SIGNATURE
