"""``evalwright hook <event>``: log one harness hook event, and block a tool the task denies.

The harness runs this with the event as one JSON object on stdin (SPEC.md#claude-code-adapter).
A ``PreToolUse`` hook blocks the call only by exiting 2, so every failure there exits 2 as well.
A ``PostToolUse`` hook tells the model if the ``review.json`` it just wrote isn't valid JSON, while
it can still correct it. The runner's own check comes later and trusts nothing of this one.
Input may hold private content: messages are fixed texts that never quote it. What the model is told
has at most a line and a column number besides, since the harness passes it on as its own message.
"""

import json
import os
import stat
import sys
from pathlib import Path

from evalwright.adapters.claude_settings import _COVERED_TOOLS
from evalwright.classes.checks import json_error
from evalwright.core.clock import Clock
from evalwright.worker.folders import UnsafeOutputError, read_class_output

EVENTS = ("PreToolUse", "PostToolUse", "SubagentStop")

_MAX_ID_CHARS = 200
_OWN_TOOLS = "mcp__evalwright__"
_REVIEW_JSON = "review.json"
_INVALID_JSON = (
    "artifacts/review.json is not valid JSON ({error}), so the review would be lost. Correct the "
    'file and change nothing else in the review. A quotation mark inside a text is written as \\".'
)


class _HookError(Exception):
    """A failure with a message that is safe to print: it holds nothing from the input."""


def hook(event: str, clock: Clock) -> int:
    """Handle the event on stdin and return the exit code the harness acts on.

    0 is success, also if there is something to tell the model. A denied call, or any failure on
    ``PreToolUse``, is 2. Any other failure is 1.
    """
    try:
        answer = _handle(event, clock)
    except _HookError as error:
        return _fail(event, str(error))
    except Exception as error:  # whatever went wrong, a call that wasn't checked must not run
        return _fail(event, f"unexpected {type(error).__name__}")
    if answer is None:
        return 0
    return _deny(answer) if event == "PreToolUse" else _tell(answer)


def _handle(event: str, clock: Clock) -> str | None:
    """Check and log one event. Returns why the call is denied, or what to tell the model after it.

    None if there is neither.
    """
    data = _read_event()
    task_dir = _find_task_dir(_required(data, "cwd"))
    allow, deny = _read_rules(task_dir / "run" / "settings.json")

    line: dict[str, object] = {"event": event, "at": clock.now()}
    denied = None
    if event == "SubagentStop":
        line["agent_id"] = _required(data, "agent_id")[:_MAX_ID_CHARS]
        line["agent_transcript_path"] = _required(data, "agent_transcript_path")
    else:
        tool = _required(data, "tool_name")
        line["tool"] = tool[:_MAX_ID_CHARS]
        for key in ("tool_use_id", "agent_id"):
            if data.get(key) is not None:
                line[key] = _required(data, key)[:_MAX_ID_CHARS]
        if event == "PreToolUse":
            denied = _why_denied(tool, allow, deny)
            if denied is not None:
                line["status"] = "denied"
        else:
            response = data.get("tool_response")
            failed = isinstance(response, dict) and response.get("is_error") is True
            line["status"] = "error" if failed else "ok"
    _append(task_dir / "run" / "hooks.jsonl", line)
    return _invalid_review(task_dir, data) if event == "PostToolUse" else denied


def _read_event() -> dict[str, object]:
    try:
        data = json.loads(sys.stdin.buffer.read())
    except ValueError:
        raise _HookError("stdin is not valid JSON") from None
    if not isinstance(data, dict):
        raise _HookError("stdin is not a JSON object")
    return data


def _required(data: dict[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise _HookError(f"the input field {key} is missing or not a string")
    return value


def _find_task_dir(cwd: str) -> Path:
    """The outermost task folder among ``cwd`` and its ancestors.

    The harness can write in ``work/``, so it could make a folder there that looks like a task
    with settings of its own. The real task folder is always further out.
    """
    path = Path(cwd)
    if not path.is_absolute():
        raise _HookError("the input field cwd is not an absolute path")
    for folder in (*reversed(path.parents), path):
        if _is_task_dir(folder):
            return folder
    raise _HookError("no task folder at or above cwd")


def _is_task_dir(folder: Path) -> bool:
    # Any error but "not there" is raised. Taking it for "no" could pass over the real task
    # folder and pick a fake one inside it. lstat, so that a broken link counts as there too.
    try:
        os.lstat(folder / "run" / "settings.json")
        return stat.S_ISDIR(os.stat(folder / "work").st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _read_rules(path: Path) -> tuple[list[str], list[str]]:
    """The allow and deny rules of a settings file that ``render_settings`` wrote."""
    try:
        settings = json.loads(path.read_bytes())
    except OSError as error:
        raise _HookError(f"cannot read run/settings.json: {error.strerror}") from None
    except ValueError:
        raise _HookError("run/settings.json is not valid JSON") from None
    permissions = settings.get("permissions") if isinstance(settings, dict) else None
    if not isinstance(permissions, dict):
        raise _HookError("run/settings.json has no permissions object")
    allow, deny = permissions.get("allow"), permissions.get("deny")
    for rules in (allow, deny):
        if not isinstance(rules, list) or not all(isinstance(rule, str) for rule in rules):
            raise _HookError("run/settings.json has no valid allow and deny lists")
    return allow, deny


def _why_denied(tool: str, allow: list[str], deny: list[str]) -> str | None:
    """Decide by the tool's name only. The harness itself applies the path and Bash rules."""
    if any("(" not in rule and _matches(rule, tool) for rule in deny):
        return "the task's settings deny this tool"
    if tool.startswith(_OWN_TOOLS):
        return None
    for rule in allow:
        name = rule.partition("(")[0]
        if _matches(name, tool) or tool in _COVERED_TOOLS.get(name, ()):
            return None
    return "the task's settings don't allow this tool"


def _matches(name: str, tool: str) -> bool:
    """Whether a rule's tool name is ``tool``. An MCP name may end in ``*``, for any ending."""
    if name.startswith("mcp__") and name.endswith("*"):
        return tool.startswith(name[:-1])
    return name == tool


def _invalid_review(task_dir: Path, data: dict[str, object]) -> str | None:
    """What to tell the model if this call left a ``review.json`` that isn't valid JSON, or None.

    Whatever else is wrong with the file is only the runner's to report, after the run.
    """
    tool_input = data.get("tool_input")
    path = tool_input.get("file_path") if isinstance(tool_input, dict) else None
    if data["tool_name"] not in _COVERED_TOOLS["Edit"] or not isinstance(path, str):
        return None
    try:
        # A symlink above the task folder can make the harness's spelling of the path another one.
        written = os.path.realpath(os.path.join(_required(data, "cwd"), path))
        if written != os.path.realpath(task_dir / "artifacts" / _REVIEW_JSON):
            return None
        raw = read_class_output(task_dir, _REVIEW_JSON)
    except (UnsafeOutputError, OSError, ValueError):  # ValueError: a null byte in the path
        return None
    error = None if raw is None else json_error(raw)
    return None if error is None else _INVALID_JSON.format(error=error)


def _append(path: Path, line: dict[str, object]) -> None:
    """Add one line in a single write, so that hooks running at once don't mix their lines."""
    data = (json.dumps(line) + "\n").encode()
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(path, flags, 0o600)
        try:
            written = os.write(fd, data)
        finally:
            os.close(fd)
    except OSError as error:
        raise _HookError(f"cannot write run/hooks.jsonl: {error.strerror}") from None
    if written != len(data):
        raise _HookError("cannot write run/hooks.jsonl: the line was cut short")


def _fail(event: str, reason: str) -> int:
    if event == "PreToolUse":
        return _deny(reason)
    _print("stderr", f"evalwright hook: {reason}")
    return 1


def _deny(reason: str) -> int:
    decision = {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }
    _print("stderr", f"evalwright hook: {reason}")
    _print("stdout", json.dumps({"hookSpecificOutput": decision}))
    return 2


def _tell(text: str) -> int:
    """Have the harness pass ``text`` on to the model. The call has already run."""
    answer = {"hookEventName": "PostToolUse", "additionalContext": text}
    _print("stdout", json.dumps({"hookSpecificOutput": answer}))
    return 0


def _print(name: str, line: str) -> None:
    """Print to ``sys.<name>``. A stream that can't be written must not change the exit code."""
    stream = getattr(sys, name)
    if stream is None:  # it was closed before Python started
        return
    try:
        print(line, file=stream, flush=True)
    except OSError:
        setattr(sys, name, None)  # else Python flushes it again at exit, fails and exits 120
