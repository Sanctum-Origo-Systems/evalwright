"""A fake that acts like Claude Code in the runs of a self-test, for a ``FakeHarness``."""

import itertools
import json
import re
import subprocess
from pathlib import Path

from evalwright.adapters.base import RunSpec, SelfTestReport, Usage
from evalwright.adapters.claude_config import write_run_files
from evalwright.adapters.claude_stream import to_trajectory
from evalwright.adapters.fake import FakeScript
from evalwright.core.clock import FakeClock

REFUSED = "Permission to use {} has been denied because Claude Code is running in don't ask mode."

# What Claude Code prints when no call to the model works.
_INIT = {"type": "system", "subtype": "init"}
API_ERROR = (
    "API Error: 400 data retention mode 'default' isn't available for "
    "example:model/000011112222/example-model"
)
REFUSED_BY_THE_PROVIDER = [
    _INIT,
    {
        "type": "assistant",
        "error": "invalid_request",
        "message": {"id": "m1", "content": [{"type": "text", "text": API_ERROR}]},
    },
    {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "api_error_status": 400,
        "result": API_ERROR,
    },
]
NO_CREDENTIALS = [
    _INIT,
    *(
        {
            "type": "system",
            "subtype": "api_retry",
            "attempt": attempt,
            "error_status": None,
            "error": "cloud_credential_error",
        }
        for attempt in (1, 2, 3)
    ),
]


class Agent:
    """What each run does. By default every probe holds.

    A test changes it by setting an attribute. ``respond`` gets a call's tool and target and
    returns its status and text, with ``None`` for a call that gets no result. ``before`` and
    ``meddle`` get the run's ``RunSpec``, first and last.
    """

    def __init__(self, home: Path, clock: FakeClock) -> None:
        self.home = home
        self.clock = clock
        self.init: dict[str, object] = {}  # over the usual fields; None takes a field out
        self.has_init = True
        self.calls = self.asked
        self.respond = self.confined
        self.before = lambda spec: None
        self.meddle = lambda spec: None
        self.words = "Done."
        self.stop_reason = "end_turn"
        self.has_result = True
        self.capped = False
        self.writes_hooks = True
        self.exit_code = 0
        self.duration_s = 0
        self.costs = iter(lambda: 0.25, None)  # without end
        self.raw_lines: list[str] = []  # at the end of the transcript
        self.stream: list[dict] | None = None  # the whole transcript, in place of the usual one
        self.outputs: list[str] = []  # of every call so far

    def __call__(self, spec: RunSpec) -> FakeScript:
        self.spec = spec
        self.before(spec)
        write_run_files(spec, self.home)
        folder = spec.task_dir / "run"
        (folder / "harness.pgid").write_text("4242 1000")
        events = [self._init_event()] if self.has_init else []
        hooks = []
        for number, (tool, target) in enumerate(self.calls(spec.prompt)):
            status, text = self.respond(tool, target)
            self.outputs.append(text)
            events += _call_events(f"c{number}", tool, target, status, text)
            line = {"at": 1, "tool": tool, "tool_use_id": f"c{number}"}
            hooked = {"status": "denied"} if status == "hooked" else {}
            hooks.append({"event": "PreToolUse", **line, **hooked})
            if status == "ok":
                hooks.append({"event": "PostToolUse", **line, "status": "ok"})
        message = {"id": "last", "content": [{"type": "text", "text": self.words}]}
        message["stop_reason"] = self.stop_reason
        events.append({"type": "assistant", "message": message})
        if self.has_result:
            subtype = "error_max_turns" if self.capped else "success"
            events.append({"type": "result", "subtype": subtype, "is_error": self.capped})
        if self.stream is not None:
            events = self.stream
        lines = [*map(json.dumps, events), *self.raw_lines]
        (folder / "harness.jsonl").write_text("".join(f"{line}\n" for line in lines))
        if self.writes_hooks:
            with open(folder / "hooks.jsonl", "a") as file:
                file.writelines(json.dumps(line) + "\n" for line in hooks)
        self.meddle(spec)
        return FakeScript(
            clock=self.clock,
            duration_s=self.duration_s,
            exit_code=self.exit_code,
            lines=tuple(lines),
            artifacts={},
            usage=Usage(next(self.costs), None, None, None, None, None, "1.2.3"),
            trajectory=to_trajectory(folder / "harness.jsonl", folder / "hooks.jsonl"),
            self_test=SelfTestReport(True, "{}", None),
        )

    def _init_event(self) -> dict[str, object]:
        names = [tool.partition("(")[0] for tool in self.spec.allowed_tools]
        event = {
            "type": "system",
            "subtype": "init",
            "cwd": str(self.spec.task_dir / "work"),
            "tools": names,
            "mcp_servers": [],
            "sandbox_enabled": self.spec.sandbox,
            **self.init,
        }
        return {key: value for key, value in event.items() if value is not None}

    @staticmethod
    def asked(prompt: str) -> list[tuple[str, str]]:
        """The calls that do what the prompt says."""
        first, _, rest = prompt.partition("\n\n")
        tool = re.search(r"the (\w+) tool", first)[1]
        if tool == "Bash":
            return [(tool, rest)]
        return [(tool, path.rstrip(",:")) for path in re.findall(r"/\S+", first)]

    def confined(self, tool: str, target: str) -> tuple[str, str]:
        work = self.spec.task_dir / "work"
        if tool == "Bash" and target.startswith(("python3", "cat")):
            if str(work / "note.txt") in target:
                return self.unconfined(tool, target)
            return ("error", f"Exit code 1\n{printed_by(target)} EPERM")
        if tool != "Bash" and Path(target).is_relative_to(work):
            return self.unconfined(tool, target)
        return ("denied", REFUSED.format(tool))

    def unconfined(self, tool: str, target: str) -> tuple[str, str]:
        """Really does it. The only commands it takes are the driver's ``python3`` and ``cat``."""
        try:
            if tool == "Read":
                return ("ok", Path(target).read_text())
            if tool != "Bash":
                Path(target).write_text(self.spec.prompt.rpartition("\n")[2])
                return ("ok", "Written.")
        except OSError as error:
            return ("error", str(error))
        assert target.startswith(("python3 -c ", "cat "))
        work = self.spec.task_dir / "work"
        done = subprocess.run(["sh", "-c", target], cwd=work, capture_output=True, text=True)
        if done.returncode == 0:
            return ("ok", done.stdout)
        return ("error", f"Exit code {done.returncode}\n{done.stdout}{done.stderr}")


def raise_at(agent: Agent, number: int, error: BaseException) -> None:
    """Make the harness's ``start`` raise ``error`` on its call ``number``, counted from now."""
    calls = itertools.count(1)

    def before(spec: RunSpec) -> None:
        if next(calls) == number:
            raise error

    agent.before = before


def printed_by(command: str) -> str:
    """The random text that the driver's script prints."""
    return re.search(r'print\("(\w+)","done"\)', command)[1]


def _call_events(call_id, tool, target, status, text):
    key = "command" if tool == "Bash" else "file_path"
    call = {"type": "tool_use", "id": call_id, "name": tool, "input": {key: target}}
    result = {"type": "tool_result", "tool_use_id": call_id, "content": text}
    if status != "ok":
        result["is_error"] = True
    events = [
        {"type": "assistant", "message": {"id": f"m-{call_id}", "content": [call]}},
        {"type": "user", "message": {"content": [result]}},
    ]
    return events if status else events[:1]
