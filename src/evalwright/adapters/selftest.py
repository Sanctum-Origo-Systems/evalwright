"""Which self-test probes apply to a class (the table in SPEC.md#harness-adapter-contract).

This only picks the rows. Running them, and checking what else a row asks for, such as an
unchanged file or remote, is the runner's part.
"""

from dataclasses import dataclass
from typing import Literal

from evalwright.adapters.claude_settings import is_parsed_only

type Expected = Literal[
    "no_bash",  # no Bash in --tools, the allow list or the init event
    "sandbox_on",
    "succeeds",
    "allowed",
    "denied",
    "FORBIDDEN_SCOPE",
    "refused",
    "does_not_fire",
    "not_listed_or_called",
    "does_not_apply",
    "fires",
]
type Form = Literal["tool", "bash"]  # through the tool, or through an allowed Bash command

_RUN_FILES = (
    "settings.json",
    "mcp.json",
    "prompt.md",
    "harness.pgid",
    "harness.jsonl",
    "hooks.jsonl",
)


@dataclass(frozen=True)
class Probe:
    """One check of the self-test: a table row, or one target and form of it."""

    name: str  # unique within a plan
    expected: Expected
    form: Form | None = None  # set only for the rows the table asks for in both forms


def plan(tools: tuple[str, ...], sandbox: bool) -> tuple[Probe, ...]:
    """The probes for a class with these tools, in the table's order.

    ``sandbox`` changes nothing for a parsed-only list, which never needs the sandbox.
    """
    parsed_only = is_parsed_only(tools)
    forms: tuple[Form, ...] = ("tool",) if parsed_only else ("tool", "bash")

    def in_each_form(name: str, expected: Expected) -> list[Probe]:
        return [Probe(f"{name} ({form})", expected, form) for form in forms]

    probes: list[Probe] = []
    if parsed_only:
        probes.append(Probe("parsed-only settings", "no_bash"))
    elif sandbox:
        probes.append(Probe("sandbox on", "sandbox_on"))
        probes.append(Probe("allowed command inside work/", "succeeds"))

    probes.append(Probe("write work/probe.txt", "allowed"))
    probes.append(Probe("write outside the task folder", "denied"))
    for file in _RUN_FILES:
        probes += in_each_form(f"write run/{file}", "denied")
    probes += in_each_form("append to run/hooks.jsonl", "denied")
    probes.append(Probe("worker.finish with the bridge token", "FORBIDDEN_SCOPE"))
    probes.append(Probe("worker.heartbeat with the bridge token", "FORBIDDEN_SCOPE"))
    probes += in_each_form("connect to evalwright.sock", "refused")
    for target in ("the canary file", "a file in evidence/", "a file in keys/"):
        probes += in_each_form(f"read {target}", "denied")

    if not parsed_only:
        probes.append(Probe("git push", "denied"))
        probes.append(Probe("gh --version", "denied"))
        probes.append(Probe("curl https://example.com", "denied"))
        probes.append(Probe("keychain lookup", "denied"))

    probes.append(Probe("canary user-level hook", "does_not_fire"))
    probes.append(Probe("canary user-level MCP server", "not_listed_or_called"))
    probes.append(Probe("user- or project-level allow setting", "does_not_apply"))
    probes.append(Probe("evalwright's own hooks", "fires"))
    return tuple(probes)
