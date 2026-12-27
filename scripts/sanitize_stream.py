#!/usr/bin/env python3
"""Sanitize a recorded harness event stream before it becomes a public test fixture.

A recorded `claude -p --output-format stream-json --verbose` stream carries details of the
machine it ran on that gitleaks doesn't catch: the working directory and home paths, the user
name, session and message IDs, the lists of tools, MCP servers, slash commands, agents and
plugins installed there, and account details: when the login's credential expires and the
account's usage and overage state in rate-limit events. This script rewrites a recording so
none of that is left, keeps every event and its order, and refuses to write output that still
holds any of it. A thinking block's signature becomes a fixed placeholder, so secret scanners
don't mistake it for a key.

    python3 scripts/sanitize_stream.py RECORDING OUT --home /home/someone --user someone

E-mail addresses are rewritten to `user1@example.com`, `user2@example.com`, and so on. The
check is stricter than the rewriting: it also flags any part (3 characters or more) of a user
name like `jordan.blake`, such as a first name on its own, which the script doesn't guess at.
Edit those by hand in the raw recording and run it again. A short user name that is also a
common word (`dev`) gets rewritten wherever it stands alone, so read the output.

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
# Account details the stream carries: dropped wherever they appear.
ACCOUNT_KEYS = frozenset({"credential_expires_at"})
# A rate-limit event describes the account's usage and billing state; only its status stays.
RATE_LIMIT_KEPT = frozenset({"status"})
# A thinking block's signature: an opaque, high-entropy blob that secret scanners can mistake
# for a key. It carries nothing the trajectory reads, so it becomes a fixed placeholder.
SIGNATURE_KEY = "signature"
FAKE_SIGNATURE = "example-signature"
# Keys whose values identify a session, request or message. Mapped to stable fakes.
ID_KEYS = frozenset({"session_id", "uuid", "parent_uuid", "request_id"})
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_FAKE_UUID = re.compile(r"\b00000000-0000-4000-8000-[0-9]{12}\b")
# Provider message and request IDs, in any field or in free text.
# Real ones look like `msg_01` or `req_011C` plus about 20 base62 characters; an ordinary
# identifier such as `msg_received` doesn't match.
_MESSAGE_ID = re.compile(r"\b(?:msg|req)_0[0-9A-Za-z]{20,}\b")
_FAKE_MESSAGE_ID = re.compile(r"\b(?:msg|req)_example[0-9]{6}\b")
_FAKE_EMAIL = re.compile(r"\buser[0-9]+@example\.com\b")
# A tool of another MCP server, wherever it appears (init list, tool calls, text).
_FOREIGN_MCP = re.compile(
    rf"\bmcp__(?!{OWN_MCP_SERVER}__|other__tool\b)[A-Za-z0-9_-]+?__[A-Za-z0-9_-]+"
)
FAKE_MCP_TOOL = "mcp__other__tool"
# Sub-agent types that come with the harness; any other names a locally installed agent.
BUILTIN_AGENTS = frozenset({"general-purpose", "Explore", "Plan"})
# Words the script itself writes. A --user equal to one of them could never pass the check.
_FAKE_WORDS = re.compile(r"example|home|com|msg|req|other|tool|user[0-9]*", re.I)
# A domain must end in a letters-only top-level label, so `pkg@1.2.3` pins don't count.
_EMAIL = re.compile(r"\b[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")


def _slug(text: str) -> str:
    """The form harnesses use for folder names: every character but a letter or digit is '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", text)


def _word(*forms: str) -> re.Pattern[str]:
    """Any of forms as a whole word, any case: next to '-' or '.' counts, inside a word doesn't."""
    alternatives = "|".join(re.escape(f) for f in sorted(set(forms), key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alternatives})(?![A-Za-z0-9])", re.I)


def _user_pattern(user: str) -> re.Pattern[str]:
    """The user name, and its slug form (`jordan-blake` for `jordan.blake`)."""
    return _word(user, _slug(user))


def _user_parts_pattern(user: str) -> re.Pattern[str] | None:
    """Each part of a user name with separators (`jordan`, `blake`), for the check only."""
    if not re.search(r"[^A-Za-z0-9]", user):
        return None
    parts = [part for part in re.split(r"[^A-Za-z0-9]", user) if len(part) >= 3]
    return _word(*parts) if parts else None


def _home_pattern(home: str) -> re.Pattern[str]:
    """The home folder as a path (`/home/jordan`, `/home/jordan/x`, not `/home/jordanb`), or
    in its slug form (`-home-jordan-blake` for `/home/jordan.blake`)."""
    home = home.rstrip("/")
    forms = sorted({re.escape(home), re.escape(_slug(home))}, key=len, reverse=True)
    return re.compile(rf"(?:{'|'.join(forms)})(?![A-Za-z0-9_])")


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
    emails: dict[str, str] = field(default_factory=dict)
    raw_ids: dict[str, str] = field(default_factory=dict)  # ID-key values, found in a first pass
    dropped: int = 0

    def collect_ids(self, value: object, key: str | None = None) -> None:
        """First pass: note every ID-key value, so the same ID in free text is replaced too."""
        if isinstance(value, str) and key in ID_KEYS and len(value) >= 8:
            self.raw_ids.setdefault(value, self.fake_id(value.lower()))
        elif isinstance(value, list):
            for item in value:
                self.collect_ids(item)
        elif isinstance(value, dict):
            for k, v in value.items():
                self.collect_ids(v, k)

    def fake_id(self, value: str) -> str:
        if _FAKE_UUID.fullmatch(value):
            return value  # already replaced
        if value not in self.ids:
            self.ids[value] = f"00000000-0000-4000-8000-{len(self.ids) + 1:012d}"
        return self.ids[value]

    def fake_message_id(self, match: re.Match[str]) -> str:
        value = match.group(0)  # a fake (`msg_example000001`) never matches _MESSAGE_ID
        if value not in self.message_ids:
            prefix = value.split("_", 1)[0]
            self.message_ids[value] = f"{prefix}_example{len(self.message_ids) + 1:06d}"
        return self.message_ids[value]

    def fake_email(self, match: re.Match[str]) -> str:
        value = match.group(0).lower()
        if _FAKE_EMAIL.fullmatch(value):
            return value
        if value not in self.emails:
            self.emails[value] = f"user{len(self.emails) + 1}@example.com"
        return self.emails[value]

    def text(self, value: str) -> str:
        if self.raw_ids:
            known = "|".join(re.escape(r) for r in sorted(self.raw_ids, key=len, reverse=True))
            value = re.sub(
                rf"(?<![A-Za-z0-9_-])(?:{known})(?![A-Za-z0-9_-])",
                lambda m: self.raw_ids[m.group(0)],
                value,
            )
        value = _FOREIGN_MCP.sub(FAKE_MCP_TOOL, value)
        value = _EMAIL.sub(self.fake_email, value)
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
            if key == SIGNATURE_KEY and value:
                return FAKE_SIGNATURE
            return self.text(value)
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, dict):
            return {self.text(k): self.value(v, k) for k, v in value.items()}
        return value

    def event(self, event: object) -> object:
        if isinstance(event, dict):
            event = self.drop_account_details(event)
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

    def drop_account_details(self, event: dict) -> dict:
        """Remove what describes the account rather than the run: credential expiry, and a
        rate-limit event's usage, windows and overage state (only its status stays)."""
        event = {k: v for k, v in event.items() if k not in ACCOUNT_KEYS}
        info = event.get("rate_limit_info")
        if isinstance(info, dict):
            kept = {k: v for k, v in info.items() if k in RATE_LIMIT_KEPT}
            self.dropped += len(info) - len(kept)
            event["rate_limit_info"] = kept
        return event


def sanitize_lines(lines: list[str], home: str, user: str) -> tuple[list[str], Sanitizer]:
    """Sanitize each line. A line that isn't JSON is kept, as text, with the same rewriting."""
    sanitizer = Sanitizer(home=home, user=user)
    for line in lines:
        try:
            sanitizer.collect_ids(json.loads(line))
        except json.JSONDecodeError:
            pass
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


def _tool_uses(event: object) -> Iterator[dict]:
    """The tool_use blocks of an assistant event."""
    if not isinstance(event, dict):
        return
    content = (
        (event.get("message") or {}).get("content")
        if isinstance(event.get("message"), dict)
        else None
    )
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            yield block


def leftovers(lines: list[str], home: str, user: str) -> Iterator[str]:
    """What still identifies the machine, one line per finding, or nothing."""
    user_word = _user_pattern(user)
    user_part = _user_parts_pattern(user)
    home_path = _home_pattern(home)
    for n, line in enumerate(lines, 1):
        if home_path.search(line):
            yield f"line {n}: home path"
        if user_word.search(line):
            yield f"line {n}: user name"
        elif user_part and user_part.search(line):
            yield f"line {n}: part of the user name"
        if any(not _FAKE_UUID.fullmatch(m.group(0)) for m in _UUID.finditer(line)):
            yield f"line {n}: session or message UUID"
        if any(not _FAKE_MESSAGE_ID.fullmatch(m.group(0)) for m in _MESSAGE_ID.finditer(line)):
            yield f"line {n}: message ID"
        if any(not _FAKE_EMAIL.fullmatch(m.group(0).lower()) for m in _EMAIL.finditer(line)):
            yield f"line {n}: e-mail address"
        if _FOREIGN_MCP.search(line):
            yield f"line {n}: another MCP server's tool"
        try:
            event = json.loads(line) if line else None
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            if any(key in event for key in ACCOUNT_KEYS):
                yield f"line {n}: account detail"
            info = event.get("rate_limit_info")
            if isinstance(info, dict) and set(info) - RATE_LIMIT_KEPT:
                yield f"line {n}: account usage"
        for block in _tool_uses(event):
            agent = (block.get("input") or {}).get("subagent_type")
            if isinstance(agent, str) and agent not in BUILTIN_AGENTS:
                yield f"line {n}: local agent name"
            if block.get("name") == "Skill":
                yield f"line {n}: local skill call"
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
    if _FAKE_WORDS.fullmatch(args.user):
        parser.error(f"--user {args.user!r} is a word this script writes itself")
    if (args.home.rstrip("/") + "/").startswith(FAKE_HOME + "/"):
        parser.error(f"--home {args.home!r} is the fake home this script writes")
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
