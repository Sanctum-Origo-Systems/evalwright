"""The harness gets an allowlisted environment and nothing else."""

from pathlib import Path

import pytest

from evalwright.worker.env import build_env

WORK = Path("/example/tasks/t1/work")
CACHE = Path("/example/cache")
ALWAYS_SET = {
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
}
COMPUTED = {
    "TMPDIR": "/example/tasks/t1/work/tmp",
    "CLAUDE_CODE_TMPDIR": "/example/tasks/t1/work/tmp",
    "XDG_CACHE_HOME": "/example/cache",
    **ALWAYS_SET,
}
BASE = {"PATH": "/example/bin", "HOME": "/example/home", "LANG": "C.UTF-8"}
ENDPOINT = {"EXAMPLE_BASE_URL": "http://endpoint.invalid"}
REFUSED_UPPER = [
    # At least one name for each refused prefix.
    "GH_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_TOKEN",
    "GITLAB_TOKEN",
    "GLAB_CONFIG_DIR",
    "LD_PRELOAD",
    "DYLD_INSERT_LIBRARIES",
    "GIT_SSH_COMMAND",
    "EVALWRIGHT_HOME",
    # Every name refused exactly.
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
    "GPG_AGENT_INFO",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "PYTHONHOME",
    "NODE_OPTIONS",
    "BASH_ENV",
    "ENV",
    "PERL5OPT",
    "RUBYOPT",
    "PATH",
    "HOME",
    "LANG",
    "TMPDIR",
    "CLAUDE_CODE_TMPDIR",
    "XDG_CACHE_HOME",
    *ALWAYS_SET,
]
REFUSED = REFUSED_UPPER + [name.lower() for name in REFUSED_UPPER]


def test_only_the_allowlist_and_the_endpoint_variables_are_passed():
    parent = dict.fromkeys(REFUSED, "fake") | {"UNRELATED": "x"} | BASE
    assert build_env(parent, WORK, CACHE, {}) == BASE | COMPUTED
    assert build_env(parent, WORK, CACHE, ENDPOINT) == {
        "PATH": "/example/bin",
        "HOME": "/example/home",
        "LANG": "C.UTF-8",
        "TMPDIR": "/example/tasks/t1/work/tmp",
        "XDG_CACHE_HOME": "/example/cache",
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_TMPDIR": "/example/tasks/t1/work/tmp",
        "EXAMPLE_BASE_URL": "http://endpoint.invalid",
    }


def test_the_temporary_and_cache_folders_are_strings_from_the_given_paths(tmp_path):
    work_dir, cache_dir = tmp_path / "work", tmp_path / "cache"
    env = build_env(BASE, work_dir, cache_dir, ENDPOINT)
    assert env["TMPDIR"] == str(work_dir / "tmp")
    assert env["CLAUDE_CODE_TMPDIR"] == env["TMPDIR"]
    assert env["XDG_CACHE_HOME"] == str(cache_dir)
    assert all(type(item) is str for pair in env.items() for item in pair)


@pytest.mark.parametrize("name", REFUSED)
def test_a_refused_endpoint_variable_raises_with_its_name_and_not_its_value(name):
    parent, endpoint = dict(BASE), ENDPOINT | {name: "fake-value"}
    parent_before, endpoint_before = dict(parent), dict(endpoint)
    with pytest.raises(ValueError) as caught:
        build_env(parent, WORK, CACHE, endpoint)
    assert name in str(caught.value).split()
    assert "fake-value" not in str(caught.value)
    assert parent == parent_before
    assert endpoint == endpoint_before


def test_the_parent_cannot_change_what_is_always_set():
    parent = BASE | dict.fromkeys([*ALWAYS_SET, "CLAUDE_CODE_TMPDIR"], "0")
    assert build_env(parent, WORK, CACHE, {}) == BASE | COMPUTED


@pytest.mark.parametrize("name", [*ALWAYS_SET, *(name.lower() for name in ALWAYS_SET)])
def test_an_endpoint_may_not_name_what_is_always_set_even_with_the_same_value(name):
    with pytest.raises(ValueError) as caught:
        build_env(BASE, WORK, CACHE, {name: "1"})
    assert name in str(caught.value).split()
    assert "1" not in str(caught.value)


def test_other_endpoint_variables_pass_unchanged():
    # A prefix only counts at the start of a name, and an exact name only as a whole.
    endpoint = {
        "FOX_ENDPOINT_URL": "http://endpoint.invalid",
        "FOX_API_KEY": "fake",
        "FOX_GITHUB_MODE": "On",
        "ENVIRONMENT": "x",
        "fox_model": "Mixed-Case",
    }
    assert build_env(BASE, WORK, CACHE, endpoint) == BASE | COMPUTED | endpoint


@pytest.mark.parametrize("name", BASE)
def test_a_name_missing_from_the_parent_is_missing_from_the_result(name):
    parent = {key: value for key, value in BASE.items() if key != name}
    assert build_env(parent, WORK, CACHE, {}) == parent | COMPUTED


def test_an_empty_parent_leaves_only_the_computed_names():
    assert build_env({}, WORK, CACHE, {}) == COMPUTED


def test_the_process_environment_is_not_read(monkeypatch):
    monkeypatch.setenv("LANG", "from-the-process")
    monkeypatch.setenv("EVALWRIGHT_TEST_ONLY", "from-the-process")
    parent = {"PATH": BASE["PATH"], "HOME": BASE["HOME"]}
    assert build_env(parent, WORK, CACHE, ENDPOINT) == parent | COMPUTED | ENDPOINT


def test_the_inputs_are_unchanged_and_no_folder_is_created(tmp_path):
    parent, endpoint = BASE | {"GH_TOKEN": "fake"}, dict(ENDPOINT)
    parent_before, endpoint_before = dict(parent), dict(endpoint)
    work_dir, cache_dir = tmp_path / "work", tmp_path / "cache"
    work_dir.mkdir()
    build_env(parent, work_dir, cache_dir, endpoint)
    assert parent == parent_before
    assert endpoint == endpoint_before
    assert not (work_dir / "tmp").exists()
    assert not cache_dir.exists()
