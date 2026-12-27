"""``evalwright version`` (FR-0)."""

import json
import subprocess
import sys

import pytest

import evalwright
from evalwright.cli.main import main


def test_version_prints_package_api_and_schema_versions(capsys):
    assert main(["version"]) == 0
    out = capsys.readouterr().out.strip()
    assert out == (
        f"evalwright {evalwright.__version__} "
        f"(api {evalwright.API_VERSION}, schema {evalwright.SCHEMA_VERSION})"
    )


def test_version_json(capsys):
    assert main(["--json", "version"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data == {
        "version": evalwright.__version__,
        "api": evalwright.API_VERSION,
        "schema_version": evalwright.SCHEMA_VERSION,
    }


def test_versions_are_the_designed_ones():
    assert evalwright.API_VERSION == 1
    assert evalwright.SCHEMA_VERSION == 1
    assert evalwright.__version__ == "0.0.1"


def test_no_command_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2


def test_unknown_command_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["nope"])
    assert exc.value.code == 2


def test_installed_entry_point_runs():
    done = subprocess.run(
        [sys.executable, "-m", "evalwright.cli.main", "version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.startswith(f"evalwright {evalwright.__version__} ")
