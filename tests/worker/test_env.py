"""The harness gets an allowlisted environment and nothing else."""

from pathlib import Path

import pytest

from evalwright.worker.env import build_env

WORK = Path("/example/tasks/t1/work")
CACHE = Path("/example/cache")
COMPUTED = {"TMPDIR": "/example/tasks/t1/work/tmp", "XDG_CACHE_HOME": "/example/cache"}
BASE = {"PATH": "/example/bin", "HOME": "/example/home", "LANG": "C.UTF-8"}
ENDPOINT = {"EXAMPLE_BASE_URL": "http://endpoint.invalid"}
BLOCKED = ["SSH_AUTH_SOCK", "GH_TOKEN", "GITHUB_TOKEN", "GITLAB_TOKEN"]


def test_only_the_allowlist_and_the_endpoint_variables_are_passed():
    parent = BASE | dict.fromkeys(BLOCKED, "fake") | {"UNRELATED": "x"}
    assert build_env(parent, WORK, CACHE, ENDPOINT) == {
        "PATH": "/example/bin",
        "HOME": "/example/home",
        "LANG": "C.UTF-8",
        "TMPDIR": "/example/tasks/t1/work/tmp",
        "XDG_CACHE_HOME": "/example/cache",
        "EXAMPLE_BASE_URL": "http://endpoint.invalid",
    }


def test_the_temporary_and_cache_folders_are_strings_from_the_given_paths(tmp_path):
    work_dir, cache_dir = tmp_path / "work", tmp_path / "cache"
    env = build_env(BASE, work_dir, cache_dir, ENDPOINT)
    assert env["TMPDIR"] == str(work_dir / "tmp")
    assert env["XDG_CACHE_HOME"] == str(cache_dir)
    assert all(type(item) is str for pair in env.items() for item in pair)


@pytest.mark.parametrize("name", BLOCKED)
def test_a_blocked_name_in_the_endpoint_variables_is_dropped(name):
    env = build_env(BASE, WORK, CACHE, ENDPOINT | {name: "fake"})
    assert env == BASE | COMPUTED | ENDPOINT


@pytest.mark.parametrize("name", BASE)
def test_a_name_missing_from_the_parent_is_missing_from_the_result(name):
    parent = {key: value for key, value in BASE.items() if key != name}
    assert build_env(parent, WORK, CACHE, {}) == parent | COMPUTED


def test_an_empty_parent_leaves_only_the_computed_names():
    assert build_env({}, WORK, CACHE, {}) == COMPUTED


def test_endpoint_variables_do_not_override_the_computed_names():
    endpoint = {"TMPDIR": "/elsewhere/tmp", "XDG_CACHE_HOME": "/elsewhere/cache"}
    assert build_env(BASE, WORK, CACHE, endpoint) == BASE | COMPUTED


def test_an_endpoint_variable_wins_over_the_parents():
    env = build_env(BASE, WORK, CACHE, {"LANG": "en_US.UTF-8"})
    assert env == BASE | COMPUTED | {"LANG": "en_US.UTF-8"}


def test_the_process_environment_is_not_read(monkeypatch):
    monkeypatch.setenv("LANG", "from-the-process")
    monkeypatch.setenv("EVALWRIGHT_TEST_ONLY", "from-the-process")
    parent = {"PATH": BASE["PATH"], "HOME": BASE["HOME"]}
    assert build_env(parent, WORK, CACHE, ENDPOINT) == parent | COMPUTED | ENDPOINT


def test_the_inputs_are_unchanged_and_no_folder_is_created(tmp_path):
    parent = BASE | {"GH_TOKEN": "fake"}
    endpoint = ENDPOINT | {"GH_TOKEN": "fake", "TMPDIR": "/elsewhere/tmp"}
    parent_before, endpoint_before = dict(parent), dict(endpoint)
    work_dir, cache_dir = tmp_path / "work", tmp_path / "cache"
    work_dir.mkdir()
    build_env(parent, work_dir, cache_dir, endpoint)
    assert parent == parent_before
    assert endpoint == endpoint_before
    assert not (work_dir / "tmp").exists()
    assert not cache_dir.exists()
