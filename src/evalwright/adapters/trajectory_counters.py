"""The ``retry`` lines and the summary of a trajectory (SPEC.md#trajectory-format).

Two calls are the same when their tool's name and their full input are equal. A line's ``args``
can't tell, being redacted and cut, so the functions here also take the calls themselves: one for
each ``tool_call`` and ``subagent`` line, in the order of the lines. A call holds what must never
be stored or logged, so nothing of it gets into what they return.
"""

import json
import os.path
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from itertools import groupby

from evalwright.adapters.base import UNAVAILABLE

type Call = tuple[str | None, object]  # the tool's name and its unchanged input

_LOOP_LENGTH = 3


def add_retries(
    events: Iterable[Mapping[str, object]], calls: Iterable[Call]
) -> list[Mapping[str, object]]:
    """The events with a ``retry`` before each call whose last result was an error, renumbered."""
    remaining = iter(calls)
    made: dict[object, str | None] = {}  # call ID -> what was called
    failed: dict[str, object] = {}  # what was called -> the ID of the call that failed last
    lines: list[Mapping[str, object]] = []
    for event in events:
        call_id = event.get("call_id")
        if event["type"] in ("tool_call", "subagent"):
            identity = _identity(next(remaining))
            if identity in failed:
                retry = {"type": "retry", "call_id": call_id, "of": failed[identity]}
                lines.append({"v": event["v"], "seq": 0, "t_ms": event["t_ms"], **retry})
            if call_id != UNAVAILABLE:
                made[call_id] = identity
        elif event["type"] == "tool_result" and (identity := made.get(call_id)) is not None:
            if event["status"] == "error":
                failed[identity] = call_id
            else:
                failed.pop(identity, None)
        lines.append(event)
    return [{**line, "seq": seq} for seq, line in enumerate(lines, 1)]


def summarize(
    events: Sequence[Mapping[str, object]], calls: Sequence[Call], *, source: str, complete: int
) -> dict[str, object]:
    """The ``trajectory`` object of SPEC.md#workerfinish. ``events`` has its retries already.

    ``tool_calls`` leaves out the calls that start a sub-agent, which ``subagents`` counts.
    """
    types = Counter(event["type"] for event in events)
    ended = [event["t_ms"] for event in events if event["type"] == "result"] if complete else []
    return {
        "schema": 1,
        "source": source,
        "complete": complete,
        "turns": types["turn_start"],
        "tool_calls": types["tool_call"],
        "tool_errors": sum(
            event["type"] == "tool_result" and event["status"] == "error" for event in events
        ),
        "retries": types["retry"],
        "refusals": types["refusal"],
        "repeated_reads": _repeated_reads(calls),
        "loops": _loops(calls),
        "caps_hit": "turns" if types["cap_hit"] else None,
        "tests_before_done": None,  # no list of test commands gets here
        "subagents": types["subagent"],
        "unknown_events": types["unknown"],
        "wall_ms": ended[-1] if ended and ended[-1] != UNAVAILABLE else None,
    }


def _repeated_reads(calls: Iterable[Call]) -> int:
    """How often a path was read again with no write in between, whatever the calls' results."""
    count = 0
    read: set[str] = set()  # paths read since the last write to them
    for tool, given in calls:
        path = given.get("file_path") if isinstance(given, dict) else None
        if tool not in ("Read", "Write", "Edit") or not isinstance(path, str) or not path:
            continue
        path = os.path.normpath(path)
        if tool != "Read":
            read.discard(path)
        elif path in read:
            count += 1
        else:
            read.add(path)
    return count


def _loops(calls: Iterable[Call]) -> int:
    """How many runs of 3 or more same calls there are, in the order of the stream."""
    runs = groupby(map(_identity, calls))
    return sum(what is not None and len(list(run)) >= _LOOP_LENGTH for what, run in runs)


def _identity(call: Call) -> str | None:
    """Equal for two calls that are the same. None for one that's the same as no other."""
    tool, given = call
    if tool is None or not isinstance(given, dict):
        return None
    try:
        # Unlike ==, JSON text keeps true and 1 apart.
        return json.dumps([tool, given], sort_keys=True)
    except RecursionError:  # nested too deeply to compare
        return None
