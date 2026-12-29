"""A run, ``init`` and ``doctor`` read the same version from what ``claude --version`` prints.

A build with another form of that text joins by adding a line to ``FORMS``. The guard lets no test
start a program called ``claude``, so ``claude_version.py`` does it in a process of its own, whose
PATH has nothing but a stand-in.
"""

import json
import subprocess
import sys

import claude_version
import pytest
from claude_version import FORMS

WAIT_SECONDS = 60


@pytest.fixture
def read(short_tmp):
    """What each of the three makes of a ``claude`` that prints the given text."""

    def read(printed: str) -> dict[str, str | None]:
        text, log, tools = (short_tmp / name for name in ("text", "log", "bin"))
        text.write_text(printed)
        tools.mkdir()
        claude = tools / "claude"
        claude.write_text(f"#!/bin/sh\necho \"$# $*\" >> '{log}'\n/bin/cat '{text}'\n")
        claude.chmod(0o755)
        done = subprocess.run(
            [sys.executable, claude_version.__file__, str(short_tmp / "h")],
            env={"PATH": str(tools), "HOME": str(short_tmp)},
            capture_output=True,
            text=True,
            timeout=WAIT_SECONDS,
        )
        assert (done.returncode, done.stderr) == (0, "")
        assert log.read_text().splitlines() == ["1 --version"] * 3  # the count, then the arguments
        return json.loads(done.stdout)

    return read


@pytest.mark.parametrize("form", FORMS.values(), ids=FORMS)
def test_all_three_read_the_version_that_a_real_build_prints(read, form):
    doctor = "pass" if form == FORMS["public"] else "launcher"
    assert read(form.printed) == {"run": form.version, "init": form.version, "doctor": doctor}


def test_none_of_them_takes_a_number_from_a_line_before_the_version(read):
    printed = f"Node 18.0.0 is deprecated\n{FORMS['public'].printed}"
    assert read(printed) == {"run": None, "init": "0.0.0", "doctor": "fail"}
