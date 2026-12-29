"""What ``claude --version`` prints, and a process that reads it in evalwright's three ways.

``python claude_version.py <home>`` does what a new user does, with the ``claude`` that is on its
PATH: it asks for the version as a run does, makes ``<home>`` with ``init``, then runs the doctor's
check of the version. It prints one JSON object: ``run`` is the version, or null if ``version()``
raised ``RuntimeError``, ``init`` is the ``tested_version`` in the new config, and ``doctor`` is
the status of ``harness_version``, or ``launcher`` if it warns of one: then the version is the
tested one, but not printed as Claude Code prints it.

It is run by path, so it imports nothing else from ``tests``.
"""

import io
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import NamedTuple

from evalwright.adapters.claude_code import ClaudeCode
from evalwright.cli.main import main
from evalwright.config.load import load
from evalwright.core.clock import SystemClock
from evalwright.security.tty import FakeTty


class Form(NamedTuple):
    printed: str
    version: str


# What real builds print. One that isn't public has made-up names and numbers in the same shape.
FORMS = {
    "public": Form("2.1.358 (Claude Code)\n", "2.1.358"),
    "name-first": Form("claude 9.9.9.1234 (Example Build, channel stable)\n", "9.9.9.1234"),
}

PASSPHRASE = "fictitious passphrase"


def _run(home: Path) -> str | None:
    try:
        return ClaudeCode(home, os.environ, SystemClock()).version()
    except RuntimeError:
        return None


def _init(home: Path) -> str:
    tty = FakeTty([PASSPHRASE, PASSPHRASE])
    with redirect_stdout(io.StringIO()):
        code = main(["init", "--home", str(home)], platform="linux", tty=tty)
    assert code == 0
    return load(home).data["harness"]["claude_code"]["tested_version"]


def _doctor(home: Path) -> str:
    argv = ["doctor", "--home", str(home), "--only", "harness_version", "--json"]
    with redirect_stdout(io.StringIO()) as out:
        main(argv, platform="linux")
    [result] = json.loads(out.getvalue())["results"]
    if result["status"] == "warn" and result["hint"].startswith("claude is a launcher "):
        return "launcher"
    return result["status"]


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    print(json.dumps({"run": _run(folder), "init": _init(folder), "doctor": _doctor(folder)}))
