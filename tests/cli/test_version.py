"""``evalwright version`` (FR-0)."""

import json
import subprocess
import sys
from importlib.metadata import entry_points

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


@pytest.mark.parametrize("argv", [["--json", "version"], ["version", "--json"]])
def test_version_json(capsys, argv):
    assert main(argv) == 0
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


def test_console_script_is_evalwright_only(capsys):
    scripts = [ep for ep in entry_points(group="console_scripts") if ep.dist.name == "evalwright"]
    assert [(ep.name, ep.value) for ep in scripts] == [("evalwright", "evalwright.cli.main:main")]
    assert scripts[0].load()(["version"]) == 0
    assert capsys.readouterr().out.startswith(f"evalwright {evalwright.__version__} ")


def test_module_runs_as_a_script():
    done = subprocess.run(
        [sys.executable, "-m", "evalwright.cli.main", "version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.startswith(f"evalwright {evalwright.__version__} ")
