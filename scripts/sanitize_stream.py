#!/usr/bin/env python3
"""Sanitize a recorded harness event stream before it becomes a public test fixture.

A recorded `claude -p --output-format stream-json --verbose` stream carries details of the
machine it ran on that gitleaks doesn't catch: the working directory and home paths, the user
name, session and message IDs, and the lists of tools, MCP servers, slash commands, agents and
plugins installed there. This script rewrites a recording so none of that is left, keeps every
event and its order, and refuses to write output that still holds any of it.

    python3 scripts/sanitize_stream.py RECORDING OUT --home /home/someone --user someone

Exit 0 when the output was written and passed the check, 1 when the check failed (nothing is
written), 2 on a usage error. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

FAKE_HOME = "/home/example"
FAKE_USER = "example"
# Built-in tools that may stay in an init event's tool list; everything else is machine setup.
BUILTIN_TOOLS = frozenset(
    {
        "Bash",
        "Edit",
        "Glob",
        "Grep",
        "LS",
        "MultiEdit",
        "NotebookEdit",
        "NotebookRead",
        "Read",
        "Task",
        "TodoWrite",
        "WebFetch",
        "WebSearch",
        "Write",
        "ExitPlanMode",
        "BashOutput",
        "KillShell",
        "Agent",
    }
)
OWN_MCP_SERVER = "evalwright"
# Init-event lists that describe the machine's setup. Emptied completely.
SETUP_LISTS = ("slash_commands", "agents", "skills", "plugins")
# Keys whose values identify a session, request or message. Mapped to stable fakes.
ID_KEYS = frozenset({"session_id", "uuid", "parent_uuid", "request_id"})
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_FAKE_UUID = re.compile(r"\b00000000-0000-4000-8000-[0-9]{12}\b")
_MESSAGE_ID = re.compile(r"\bmsg_[0-9A-Za-z]{8,}\b")
_FAKE_MESSAGE_ID = re.compile(r"\bmsg_example[0-9]{6}\b")
# A domain must end in a letters-only top-level label, so `pkg@1.2.3` pins don't count.
_EMAIL = re.compile(r"\b[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")


def _user_pattern(user: str) -> re.Pattern[str]:
    """The user name as a whole word, any case: `-home-jordan-x` and `Jordan` match,
    `jordanian` doesn't."""
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(user)}(?![A-Za-z0-9])", re.I)


def _home_pattern(home: str) -> re.Pattern[str]:
    """The home folder as a path (`/home/jordan`, `/home/jordan/x`, not `/home/jordanb`), or
    in the slug form some harnesses use for project folders (`-home-jordan`)."""
    home = home.rstrip("/")
    forms = [re.escape(home), re.escape(home.replace("/", "-"))]
    return re.compile(rf"(?:{'|'.join(forms)})(?![A-Za-z0-9_.])")


def _tool_name(tool: object) -> str:
    if isinstance(tool, str):
        return tool
    if isinstance(tool, dict) and isinstance(tool.get("name"), str):
        return tool["name"]
    return ""


def _kept_tool(tool: object) -> bool:
    name = _tool_name(tool)
    return name in BUILTIN_TOOLS or name.startswith(f"mcp__{OWN_MCP_SERVER}__")


@dataclass
class Sanitizer:
    home: str
    user: str
    ids: dict[str, str] = field(default_factory=dict)
    message_ids: dict[str, str] = field(default_factory=dict)
    dropped: int = 0

    def fake_id(self, value: str) -> str:
        if value not in self.ids:
            self.ids[value] = f"00000000-0000-4000-8000-{len(self.ids) + 1:012d}"
        return self.ids[value]

    def fake_message_id(self, match: re.Match[str]) -> str:
        value = match.group(0)
        if value not in self.message_ids:
            self.message_ids[value] = f"msg_example{len(self.message_ids) + 1:06d}"
        return self.message_ids[value]

    def text(self, value: str) -> str:
        value = _home_pattern(self.home).sub(
            lambda m: FAKE_HOME if m.group(0).startswith("/") else FAKE_HOME.replace("/", "-"),
            value,
        )
        value = _user_pattern(self.user).sub(FAKE_USER, value)
        value = _UUID.sub(lambda m: self.fake_id(m.group(0).lower()), value)
        return _MESSAGE_ID.sub(self.fake_message_id, value)

    def value(self, value: object, key: str | None = None) -> object:
        if isinstance(value, str):
            if key in ID_KEYS:
                return self.fake_id(value.lower())
            return self.text(value)
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, dict):
            return {self.text(k): self.value(v, k) for k, v in value.items()}
        return value

    def event(self, event: object) -> object:
        if isinstance(event, dict) and event.get("type") == "system":
            event = dict(event)
            if isinstance(event.get("tools"), list):
                kept = [t for t in event["tools"] if _kept_tool(t)]
                self.dropped += len(event["tools"]) - len(kept)
                event["tools"] = kept
            if isinstance(event.get("mcp_servers"), list):
                kept = [
                    s
                    for s in event["mcp_servers"]
                    if isinstance(s, dict) and s.get("name") == OWN_MCP_SERVER
                ]
                self.dropped += len(event["mcp_servers"]) - len(kept)
                event["mcp_servers"] = kept
            for name in SETUP_LISTS:
                if isinstance(event.get(name), list):
                    self.dropped += len(event[name])
                    event[name] = []
        return self.value(event)


def sanitize_lines(lines: list[str], home: str, user: str) -> tuple[list[str], Sanitizer]:
    """Sanitize each line. A line that isn't JSON is kept, as text, with the same rewriting."""
    sanitizer = Sanitizer(home=home, user=user)
    out = []
    for line in lines:
        stripped = line.rstrip("\n")
        if not stripped:
            out.append(stripped)
            continue
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            out.append(sanitizer.text(stripped))
            continue
        out.append(json.dumps(sanitizer.event(event), ensure_ascii=False, separators=(",", ":")))
    return out, sanitizer


def leftovers(lines: list[str], home: str, user: str) -> Iterator[str]:
    """What still identifies the machine, one line per finding, or nothing."""
    user_word = _user_pattern(user)
    home_path = _home_pattern(home)
    for n, line in enumerate(lines, 1):
        if home_path.search(line):
            yield f"line {n}: home path"
        if user_word.search(line):
            yield f"line {n}: user name"
        if any(not _FAKE_UUID.fullmatch(m.group(0)) for m in _UUID.finditer(line)):
            yield f"line {n}: session or message UUID"
        if any(not _FAKE_MESSAGE_ID.fullmatch(m.group(0)) for m in _MESSAGE_ID.finditer(line)):
            yield f"line {n}: message ID"
        if _EMAIL.search(line):
            yield f"line {n}: e-mail address"
        try:
            event = json.loads(line) if line else None
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "system":
            tools = event.get("tools") or []
            if not all(_kept_tool(t) for t in tools):
                yield f"line {n}: tool list"
            servers = event.get("mcp_servers") or []
            if any(not isinstance(s, dict) or s.get("name") != OWN_MCP_SERVER for s in servers):
                yield f"line {n}: MCP server list"
            if any(event.get(name) for name in SETUP_LISTS):
                yield f"line {n}: setup list"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("recording", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--home", required=True, help="the recording machine's home folder")
    parser.add_argument("--user", required=True, help="the recording machine's user name")
    args = parser.parse_args(argv)
    if len(args.user) < 3 or args.home.rstrip("/") in ("", "/"):
        parser.error("--home must be a folder and --user at least 3 characters")
    lines = args.recording.read_text(encoding="utf-8").splitlines()
    out, sanitizer = sanitize_lines(lines, args.home, args.user)
    found = list(leftovers(out, args.home, args.user))
    if found:
        for finding in found:
            print(f"FAIL: {finding}", file=sys.stderr)
        return 1
    args.out.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(
        f"sanitized {len(out)} lines: {len(sanitizer.ids)} IDs replaced, "
        f"{sanitizer.dropped} setup entries dropped"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
