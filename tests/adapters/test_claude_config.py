"""Claude Code run preparation (SPEC.md#claude-code-adapter). Nothing here starts a process."""

import stat
from dataclasses import replace
from pathlib import Path

import pytest

from evalwright.adapters import claude_config
from evalwright.adapters.base import RunSpec
from evalwright.adapters.claude_code import command
from evalwright.adapters.claude_config import launch_command, launch_env, write_run_files
from evalwright.adapters.claude_settings import render_settings
from evalwright.worker.env import build_env

HOME = Path("/srv/evalwright")
PARSED_ONLY = ("Read", "Glob", "Grep", "Write", "Edit")
WITH_BASH = (*PARSED_ONLY, "Bash(ls)")
PARENT_ENV = {"PATH": "/example/bin", "HOME": "/example/home", "EXAMPLE_OTHER": "not passed on"}
ENDPOINT_ENV = {"EXAMPLE_BASE_URL": "http://endpoint.invalid"}
RUN_FILES = ["prompt.md", "settings.json"]

each_run_file = pytest.mark.parametrize("name", RUN_FILES)


@pytest.fixture
def run(run_spec: RunSpec) -> RunSpec:
    """A run whose ``run/`` folder exists, as the caller leaves it."""
    (run_spec.task_dir / "run").mkdir(parents=True)
    return replace(run_spec, endpoint_env=ENDPOINT_ENV)


def _files(run: RunSpec) -> list[str]:
    return sorted(path.name for path in (run.task_dir / "run").iterdir())


@pytest.mark.parametrize(
    ("tools", "sandbox"),
    [(PARSED_ONLY, False), (WITH_BASH, True), (WITH_BASH, False)],
    ids=["parsed-only", "bash-sandbox-on", "bash-sandbox-off"],
)
def test_the_settings_file_is_exactly_what_render_settings_gives(run, tools, sandbox):
    write_run_files(replace(run, allowed_tools=tools, sandbox=sandbox), HOME)
    written = (run.task_dir / "run/settings.json").read_bytes()
    assert written == render_settings(run.task_dir, HOME, tools, sandbox)


def test_the_existing_functions_get_the_run_and_their_results_are_used_unchanged(run, monkeypatch):
    calls = []
    settings = b"\x00 not even JSON\r\n"
    argv = ["fake-harness", "", "--fake flag"]
    env = {"FAKE": "environment"}

    def fake(name, result):
        def call(*args):
            calls.append((name, *args))
            return result

        monkeypatch.setattr(claude_config, name, call)

    fake("render_settings", settings)
    fake("command", argv)
    fake("build_env", env)

    write_run_files(run, HOME)
    assert (run.task_dir / "run/settings.json").read_bytes() == settings
    assert launch_command(run)[4:] == argv
    assert launch_env(run, HOME, PARENT_ENV) == env
    assert calls == [
        ("render_settings", run.task_dir, HOME, run.allowed_tools, run.sandbox),
        ("command", run, run.task_dir / "run/prompt.md"),
        ("build_env", PARENT_ENV, run.task_dir / "work", HOME / "cache", ENDPOINT_ENV),
    ]


def test_the_command_is_the_launcher_then_the_harness_command(run):
    write_run_files(run, HOME)
    argv = launch_command(run)
    assert argv[:4] == ["evalwright", "launch", str(run.task_dir / "run/harness.pgid"), "--"]
    assert argv[4:] == command(run, run.task_dir / "run/prompt.md")


def test_the_environment_is_what_build_env_gives(run):
    expected = build_env(PARENT_ENV, run.task_dir / "work", HOME / "cache", ENDPOINT_ENV)
    assert launch_env(run, HOME, PARENT_ENV) == expected


def test_a_prompt_with_shell_characters_stays_one_unchanged_argument(run):
    prompt = "Say \"hi\" and 'bye'.\n\n$(touch planted) `id` $HOME; true\r\nPrüfe es ✅\n"
    run = replace(run, prompt=prompt)
    write_run_files(run, HOME)
    assert (run.task_dir / "run/prompt.md").read_bytes() == prompt.encode("utf-8")
    argv = launch_command(run)
    assert argv[argv.index("-p") + 1] == prompt


@pytest.mark.parametrize(
    "prompt",
    ["", "-secret words", "secret".ljust(100_001, "x"), "secret!" + "é" * 49_997],
    ids=["empty", "leading-dash", "too-long", "too-long-only-in-bytes"],
)
def test_a_prompt_that_cannot_be_an_argument_is_refused_before_any_write(run, prompt):
    with pytest.raises(ValueError, match="^the prompt ") as caught:
        write_run_files(replace(run, prompt=prompt), HOME)
    assert "secret" not in str(caught.value)
    assert _files(run) == []


@pytest.mark.parametrize("prompt", ["x" * 100_000, "é" * 50_000], ids=["ascii", "non-ascii"])
def test_a_prompt_of_exactly_the_limit_works(run, prompt):
    write_run_files(replace(run, prompt=prompt), HOME)
    assert (run.task_dir / "run/prompt.md").read_bytes() == prompt.encode("utf-8")


def test_an_existing_mcp_config_is_left_alone(run):
    content = b"not JSON: nothing here reads it"
    run.mcp_config.write_bytes(content)
    before = run.mcp_config.stat()
    write_run_files(run, HOME)
    launch_command(run)
    after = run.mcp_config.stat()
    assert run.mcp_config.read_bytes() == content
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_only_the_two_files_are_created(run):
    write_run_files(run, HOME)
    launch_command(run)
    assert _files(run) == RUN_FILES


@each_run_file
def test_a_planted_symlink_is_replaced_and_its_target_unchanged(run, tmp_path, name):
    target = tmp_path / "target"
    target.write_text("keep me")
    path = run.task_dir / "run" / name
    path.symlink_to(target)
    write_run_files(run, HOME)
    assert not path.is_symlink()
    assert path.is_file()
    assert target.read_text() == "keep me"


@each_run_file
def test_a_dangling_symlink_is_replaced_and_its_target_not_created(run, tmp_path, name):
    path = run.task_dir / "run" / name
    path.symlink_to(tmp_path / "absent")
    write_run_files(run, HOME)
    assert not path.is_symlink()
    assert not (tmp_path / "absent").exists()


@each_run_file
def test_a_file_is_private_whether_new_or_replacing_an_open_one(run, name):
    path = run.task_dir / "run" / name
    write_run_files(run, HOME)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.chmod(0o644)
    write_run_files(run, HOME)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("text", ["curl", "WebFetch", "--max-turns", "SSH_AUTH_SOCK"])
def test_the_module_holds_no_policy_of_its_own(text):
    assert text not in Path(claude_config.__file__).read_text(encoding="utf-8")
