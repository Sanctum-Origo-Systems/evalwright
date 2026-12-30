"""Claude Code's stream and hook lines as a trajectory, and what its last event says was used.

SPEC.md#claude-code-stream-map says how the stream is read, SPEC.md#trajectory-lines how each
line is written. ``trajectory_counters.py`` adds the ``retry`` lines and the summary. A hook or
sandbox ``refusal`` isn't built: SPEC.md doesn't pin where one goes.

``version_in`` reads what ``claude --version`` prints. It's here because the doctor's checks can't
import ``claude_code.py``: that import would be circular.
"""

import json
import os.path
import re
import sys
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Literal

from evalwright.adapters.base import UNAVAILABLE, Trajectory, Usage, open_run_file
from evalwright.adapters.redact import redact_args
from evalwright.adapters.trajectory_counters import Call, add_retries, summarize
from evalwright.core.errors import ErrorCode

# The largest count or sum of counts. A larger one is treated like a missing one.
_MAX_COUNT = 2**53

_INPUT_TOKENS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")

# The input shown as a call's `args`. Any other tool shows only the names of its inputs.
_SHOWN_INPUT = {
    "Read": "file_path",
    "Write": "file_path",
    "Edit": "file_path",
    "Bash": "command",
    "Glob": "pattern",
    "Grep": "pattern",
    "ToolSearch": "query",
    "Agent": "description",
}

# Matched from the start of the text, and the second one within its first line, so that a failed
# command whose output quotes a refusal stays an error.
_REFUSED = re.compile(
    r"Permission to use (?s:.+?) has been denied|[^\n]*denied by your permission settings"
)

# Matched from the start of the output only: a number further on can be anything, such as another
# program's version or an address. Some builds print their name first.
_VERSION = re.compile(r"(?:claude +)?(\d+\.\d+\.\d+[-+.\w]*)")

# What an error category looks like. Anything else could be a text that names something private.
_CATEGORY = re.compile(r"[a-z_]{1,40}")

type _Line = dict[str, object]


@dataclass(frozen=True)
class StreamTrajectory(Trajectory):
    """A trajectory, and what the runner has to know about the run besides its lines.

    ``complete`` and ``caps_hit`` always equal the summary's.
    """

    complete: int  # 0 when the stream has no final `result` event, else 1
    caps_hit: Literal["turns"] | None  # "turns" means the turn cap, whatever the exit code
    hooks: Mapping[str, tuple[Mapping[str, object], ...]]  # call ID -> the call's hook lines
    # `provider_error`, or `provider_error_<HTTP status>`, if the run ended because the model's
    # provider refused the call. It never has any of the harness's own text.
    provider_error: str | None = None

    @property
    def error_code(self) -> ErrorCode | None:
        return None if self.complete else ErrorCode.TRAJECTORY_INCOMPLETE


@dataclass
class _Turn:
    number: int
    first: int  # the position in the stream of the turn's first event
    last: int
    usage: Mapping[str, object] = field(default_factory=dict)


@dataclass
class _Index:
    """What a line needs to know about events further on in the stream, or further back."""

    starts: dict[int, _Turn] = field(default_factory=dict)  # position -> the turn it starts
    ends: dict[int, list[_Turn]] = field(default_factory=dict)  # position -> the turns it ends
    event_turns: dict[int, int | str] = field(default_factory=dict)  # position -> turn number
    call_turns: dict[str, int | str] = field(default_factory=dict)  # call ID -> turn number
    results: set[str] = field(default_factory=set)  # IDs of the calls that have a result


def to_trajectory(
    harness_jsonl: Path,
    hooks_jsonl: Path,
    *,
    secret_values: Iterable[str] = (),
    task_dir: Path | None = None,
) -> StreamTrajectory:
    """The trajectory of the run that wrote these two files, finished or cut off.

    ``secret_values`` holds the values of the configured secret environment variables. They are
    redacted from every call's ``args`` and kept nowhere. ``task_dir`` is the task folder as the
    caller spells it, which a symlink can make differ from init's ``cwd``.
    """
    secret_values = tuple(secret_values)  # every call goes through them again
    events = _read_file(harness_jsonl)
    hook_lines = _read_file(hooks_jsonl)

    index = _index(events)
    init = _init(events)
    start = _time(init.get("written_at"))
    task_dirs = _task_dirs(_text(init.get("cwd")), task_dir)

    lines: list[_Line] = []
    for position, event in enumerate(events):
        t_ms = _t_ms(event, start)
        for line in _event_lines(position, event, index, task_dirs, secret_values):
            lines.append({"v": 1, "seq": len(lines) + 1, "t_ms": t_ms, **line})
    complete = int(_final_result(events) is not None)
    calls = _calls(events)
    lines = add_retries(lines, calls)
    summary = summarize(lines, calls, source="claude_stream", complete=complete)
    hooks = _join(hook_lines, index)
    return StreamTrajectory(
        tuple(lines),
        complete,
        summary["caps_hit"],
        hooks,
        provider_error=_provider_error(events),
        summary=summary,
    )


def read_usage(harness_jsonl: Path, harness_version: str) -> Usage:
    """What the final ``result`` event reports. Whatever it doesn't report is ``None``."""
    events = _read_file(harness_jsonl)
    result = _final_result(events) or {}
    tokens = result.get("usage")
    if not isinstance(tokens, dict):
        tokens = {}
    return Usage(
        cost_usd=_reported(_cost(result.get("total_cost_usd"))),
        input_tokens=_reported(_input_tokens(tokens)),
        output_tokens=_reported(_count(tokens.get("output_tokens"))),
        duration_ms=_reported(_count(result.get("duration_ms"))),
        num_turns=_reported(_count(result.get("num_turns"))),
        model=_model(result, _init(events)),
        harness_version=harness_version,
    )


def read_version(harness_jsonl: Path) -> str | None:
    """The version of the harness that wrote the stream, or None if it doesn't say."""
    return _text(_init(_read_file(harness_jsonl)).get("claude_code_version"))


def version_in(output: str) -> str | None:
    """The bare version in what ``claude --version`` printed, or None if it doesn't start with one.

    Only the name ``claude`` may come before it.
    """
    version = _VERSION.match(output)
    return version[1] if version else None


def read_exit_code(harness_jsonl: Path) -> int | None:
    """The code the harness exited with, going by the final ``result``: 1 for an error, else 0.

    None without a final ``result``: the run was cut off.
    """
    result = _final_result(_read_file(harness_jsonl))
    return None if result is None else int(result.get("is_error") is True)


def unanswered(events: list[_Line]) -> str | None:
    """Why the model gave no answer in the run with these events, or None if it gave one.

    The cause has at most the HTTP status and the category of the error. The harness's own text is
    never part of it: that may name an account, a path or a token.
    """
    answer, result = _last(events, "assistant"), _last(events, "result") or {}
    status = result.get("api_error_status")
    if answer is not None and answer.get("error") is None and type(status) not in (int, float):
        return None
    cause = _cause(status, (answer or {}).get("error"))
    if answer is None and not cause:
        retry = _last(events, "system", "api_retry") or {}
        cause = _cause(retry.get("error_status"), retry.get("error"))
    return cause or "no reason given"


def last_result_text(events: list[_Line]) -> str | None:
    """The text of the last ``result`` event. It may hold anything: redact it to show it."""
    return _text((_last(events, "result") or {}).get("result"))


def _last(events: list[_Line], kind: str, subtype: str | None = None) -> _Line | None:
    """The last event of this type, and of this subtype if one is given."""
    for event in reversed(events):
        if event.get("type") == kind and subtype in (None, event.get("subtype")):
            return event
    return None


def _provider_error(events: list[_Line]) -> str | None:
    """The ``provider_error`` of the run with these events.

    Without a status, the last ``assistant`` event has to say that there was an error. A status
    that is there but isn't an HTTP status says nothing.
    """
    result = _final_result(events)
    if result is None or result.get("is_error") is not True:
        return None
    status = result.get("api_error_status")
    if _is_http_status(status):
        return f"provider_error_{status}"
    failed = (_last(events, "assistant") or {}).get("error") is not None
    return "provider_error" if status is None and failed else None


def _is_http_status(status: object) -> bool:
    return type(status) is int and 100 <= status <= 599


def _cause(status: object, category: object) -> str:
    """The parts that can be shown, or an empty string."""
    parts = []
    if _is_http_status(status):
        parts.append(f"API error {status}")
    if isinstance(category, str) and _CATEGORY.fullmatch(category):
        parts.append(category)
    return ", ".join(parts)


def _read_file(path: Path) -> list[_Line]:
    """The lines of a file. A missing one has none: the first hook to fire creates its file.

    Raises ``OSError`` if it isn't a regular file or can't be read.
    """
    try:
        with open_run_file(path) as file:
            data = file.read()
    except FileNotFoundError:
        data = b""
    return _read(data)


def _read(data: bytes) -> list[_Line]:
    """One object per line. A line that isn't a JSON object gives an empty one."""
    return [_parse(line) for line in data.removesuffix(b"\n").split(b"\n")] if data else []


def _parse(line: bytes) -> _Line:
    try:
        value = json.loads(line.decode("utf-8"), parse_constant=_not_json)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _not_json(constant: str) -> None:
    raise ValueError(f"{constant} is not JSON")


def _init(events: list[_Line]) -> _Line:
    return next((event for event in events if _is_init(event)), {})


def _final_result(events: list[_Line]) -> _Line | None:
    """The ``result`` the run ended with. A run that goes on after one needs another."""
    for event in reversed(events):
        if event.get("type") in ("assistant", "user", "result"):
            return event if event["type"] == "result" else None
    return None


def _model(result: _Line, init: _Line) -> str | None:
    """The model in ``modelUsage``. If there are several, the one the run was started with."""
    used = result.get("modelUsage")
    if not isinstance(used, dict):
        return None
    if len(used) == 1:
        return _text(next(iter(used)))
    started_with = _text(init.get("model"))
    return started_with if started_with in used else None


def _task_dirs(cwd: str | None, task_dir: Path | None) -> tuple[PurePosixPath, ...]:
    """Every known spelling of the task folder. Init's ``cwd`` is a folder inside it."""
    paths = [PurePosixPath(os.path.normpath(cwd)).parent] if cwd else []
    if task_dir is not None:
        paths += [PurePosixPath(os.path.normpath(task_dir)), PurePosixPath(task_dir.resolve())]
    return tuple(paths)


def _index(events: list[_Line]) -> _Index:
    index = _Index()
    turns: dict[str | int, _Turn] = {}  # by message ID
    own_calls: dict[str, _Turn] = {}  # calls of a turn itself, not of a sub-agent in it
    for position, event in enumerate(events):
        blocks = _blocks(event)
        if blocks is None:
            continue
        parent = _text(event.get("parent_tool_use_id"))
        turn = None
        if event["type"] == "assistant" and parent is None:
            message = event["message"]
            # An event without a message ID can't be grouped, so it's a turn on its own.
            key = _text(message.get("id")) or position
            new = _Turn(len(turns) + 1, first=position, last=position)
            turn = turns.setdefault(key, new)
            turn.last = position
            if isinstance(message.get("usage"), dict):
                turn.usage = message["usage"]
        # A sub-agent's calls have the turn of the call that started it.
        number = turn.number if turn else index.call_turns.get(parent, UNAVAILABLE)
        index.event_turns[position] = number
        for block in blocks:
            if _is_call(event, block) and (call_id := _text(block.get("id"))):
                index.call_turns[call_id] = number
                if turn is not None:
                    own_calls[call_id] = turn
            elif _is_result(event, block) and (call_id := _text(block.get("tool_use_id"))):
                index.results.add(call_id)
                if call_id in own_calls:
                    own_calls[call_id].last = position
    for turn in turns.values():
        index.starts[turn.first] = turn
        index.ends.setdefault(turn.last, []).append(turn)
    return index


def _event_lines(
    position: int,
    event: _Line,
    index: _Index,
    task_dirs: tuple[PurePosixPath, ...],
    secret_values: tuple[str, ...],
) -> Iterator[_Line]:
    """The lines of one event, without the keys that every line has."""
    if position in index.starts:
        yield {"type": "turn_start", "turn": index.starts[position].number}

    blocks = _blocks(event)
    if blocks is not None:
        for block in blocks:
            if _is_call(event, block):
                parent = _text(event.get("parent_tool_use_id"))
                number = index.event_turns[position]
                line = _call_line(block, number, parent, task_dirs, secret_values)
                if line["call_id"] not in index.results:
                    line["unmatched"] = True
                yield line
            elif _is_result(event, block):
                yield from _result_lines(block)
            elif not isinstance(block, dict) or block.get("type") not in ("text", "thinking"):
                yield _unknown(event)
    elif event.get("type") == "result":
        if event.get("subtype") == "error_max_turns":
            yield {"type": "cap_hit", "cap": "turns"}
        yield {
            "type": "result",
            "status": "error" if event.get("is_error") is True else "ok",
            "cost_usd": _cost(event.get("total_cost_usd")),
            "num_turns": _count(event.get("num_turns")),
        }
    elif not _is_init(event):
        yield _unknown(event)

    for turn in index.ends.get(position, ()):
        yield {
            "type": "turn_end",
            "turn": turn.number,
            "input_tokens": _input_tokens(turn.usage),
            "output_tokens": _count(turn.usage.get("output_tokens")),
        }


def _calls(events: list[_Line]) -> list[Call]:
    """The call behind each ``tool_call`` and ``subagent`` line, in the order of the lines.

    It holds the full input, which must never be stored or logged.
    """
    return [
        (_text(block.get("name")), block.get("input"))
        for event in events
        for block in _blocks(event) or ()
        if _is_call(event, block)
    ]


def _call_line(
    block: _Line,
    turn: int | str,
    parent: str | None,
    task_dirs: tuple[PurePosixPath, ...],
    secret_values: tuple[str, ...],
) -> _Line:
    tool = _text(block.get("name"))
    return {
        "type": "subagent" if tool == "Agent" else "tool_call",
        "turn": turn,
        "call_id": _text(block.get("id")) or UNAVAILABLE,
        "tool": tool or UNAVAILABLE,
        "args": _args(tool, block.get("input"), task_dirs, secret_values),
        "parent": parent,
    }


def _args(
    tool: str | None,
    given: object,
    task_dirs: tuple[PurePosixPath, ...],
    secret_values: tuple[str, ...],
) -> str:
    """The summary of a call's input. File contents and unlisted values never get here."""
    if not isinstance(given, dict):
        return UNAVAILABLE
    key = _SHOWN_INPUT.get(tool)
    if key is None:
        return redact_args(",".join(given), secret_values)
    value = given.get(key)
    if not isinstance(value, str):
        return UNAVAILABLE
    if key == "file_path":
        # Normalized first: `<task>/../x` isn't inside the task folder. Never resolved: where a
        # link leads doesn't change what the call asked for.
        path = PurePosixPath(os.path.normpath(value))
        task_dir = next((folder for folder in task_dirs if path.is_relative_to(folder)), None)
        if task_dir is not None:
            relative = str(path.relative_to(task_dir))
            # A secret that the shorter form breaks up, as in `a//b`, could no longer be found.
            if not any(secret in value and secret not in relative for secret in secret_values):
                value = relative
    return redact_args(value, secret_values)


def _result_lines(block: _Line) -> Iterator[_Line]:
    call_id = _text(block.get("tool_use_id")) or UNAVAILABLE
    failed = block.get("is_error") is True
    denied = failed and _REFUSED.match(_result_text(block)) is not None
    status = "denied" if denied else "error" if failed else "ok"
    yield {"type": "tool_result", "call_id": call_id, "status": status}
    if denied:
        yield {"type": "refusal", "call_id": call_id, "by": "permission", "rule": UNAVAILABLE}


def _result_text(block: _Line) -> str:
    """The text of a tool result, which is a string or a list of blocks."""
    content = block.get("content")
    if isinstance(content, list):
        texts = (part.get("text") for part in content if isinstance(part, dict))
        return "\n".join(text for text in texts if isinstance(text, str))
    return content if isinstance(content, str) else ""


def _unknown(event: _Line) -> _Line:
    raw_type = _text(event.get("type"))
    subtype = _text(event.get("subtype"))
    if raw_type and subtype:
        raw_type = f"{raw_type}/{subtype}"
    return {"type": "unknown", "raw_type": raw_type or UNAVAILABLE}


def _join(hook_lines: list[_Line], index: _Index) -> dict[str, tuple[Mapping[str, object], ...]]:
    """Each call's hook lines, in order. A call that no hook logged has none."""
    joined: dict[str, list[Mapping[str, object]]] = {call_id: [] for call_id in index.call_turns}
    for line in hook_lines:
        call_id = _text(line.get("tool_use_id"))
        if call_id in joined:
            joined[call_id].append(line)
    return {call_id: tuple(lines) for call_id, lines in joined.items()}


def _is_init(event: _Line) -> bool:
    return event.get("type") == "system" and event.get("subtype") == "init"


def _blocks(event: _Line) -> list | None:
    """The content blocks of an ``assistant`` or ``user`` event, or None if it has no list."""
    message = event.get("message")
    if event.get("type") not in ("assistant", "user") or not isinstance(message, dict):
        return None
    content = message.get("content")
    return content if isinstance(content, list) else None


def _is_call(event: _Line, block: object) -> bool:
    return _is_block(block, "tool_use") and event["type"] == "assistant"


def _is_result(event: _Line, block: object) -> bool:
    return _is_block(block, "tool_result") and event["type"] == "user"


def _is_block(block: object, kind: str) -> bool:
    return isinstance(block, dict) and block.get("type") == kind


def _t_ms(event: _Line, start: datetime | None) -> int | str:
    at = _time(event.get("timestamp")) or _time(event.get("written_at"))
    if at is None or start is None:
        return UNAVAILABLE
    return max(0, (at - start) // timedelta(milliseconds=1))


def _time(value: object) -> datetime | None:
    """A time with its UTC offset. Without one it can't be compared, so it's no time at all."""
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return at if at is not None and at.tzinfo is not None else None


def _text(value: object) -> str | None:
    """A non-empty string, or None."""
    return value if isinstance(value, str) and value else None


def _count(value: object) -> int | str:
    return value if type(value) is int and 0 <= value <= _MAX_COUNT else UNAVAILABLE


def _input_tokens(usage: Mapping[str, object]) -> int | str:
    """Every input token the model read, cached or not."""
    counts = [_count(usage.get(key)) for key in _INPUT_TOKENS]
    return UNAVAILABLE if UNAVAILABLE in counts else _count(sum(counts))


def _reported[T](value: T) -> T | None:
    """A count or cost for ``Usage``, where a missing one is ``None``."""
    return None if value == UNAVAILABLE else value


def _cost(value: object) -> int | float | str:
    """A finite number of at least 0. An integer too large for a float isn't finite either."""
    if type(value) in (int, float) and 0 <= value <= sys.float_info.max:
        return value
    return UNAVAILABLE
