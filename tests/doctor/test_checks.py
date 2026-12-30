"""The doctor's local base checks (FR-3). The tools, the key store and the platform are fakes."""

import os
import socket
import subprocess
from pathlib import Path

import pytest
from fake_tokens import FAKE_TOKENS
from task_daemon import serve

from evalwright.config.load import Config, load
from evalwright.core.clock import FakeClock
from evalwright.daemon.doctor import DaemonContext
from evalwright.doctor import checks
from evalwright.doctor.checks import CHECKS, CheckResult, DoctorContext, Status
from evalwright.security.keystore import KeyStoreError

SECRET = "fictitious secret text"
LIMITS = [("darwin", 103), ("linux", 107)]


class ExistsOnlyKeyStore:
    """A key store that only answers ``exists``, or raises there too if given an error."""

    def __init__(self, answer: bool | Exception) -> None:
        self._answer = answer

    def exists(self) -> bool:
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer

    def _refuse(self, *args: object) -> None:
        raise AssertionError("a check used the key")

    create = public_key = sign = _refuse


def _which(*found: str):
    return lambda name: f"/opt/example/bin/{name}" if name in found else None


def _run(argv: list[str], stdin: bytes):
    raise AssertionError(f"a check ran {argv}")


def _ctx(home: Path, **changes: object) -> DoctorContext:
    """A context in which every base check passes, if ``home`` is 0700, with ``changes``."""
    fields = {
        "config": None if "config" in changes else load(home),
        "home": home,
        "platform": "linux",
        "clock": FakeClock(1_000),
        "which": _which("uv", "git", "ssh"),
        "run": _run,
        "key_store": ExistsOnlyKeyStore(True),
        "python_version": (3, 13),
    }
    return DoctorContext(**fields | changes)


def _not_passed(result: CheckResult, name: str, status: Status = Status.FAIL) -> str:
    """The hint of a check that didn't pass, which is always one line."""
    assert (result.name, result.status) == (name, status)
    assert result.hint.strip()
    assert result.hint.isprintable()
    return result.hint


def _bind(path: Path, mode: int) -> None:
    """Leave a socket file with ``mode`` at ``path``."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(path))
    path.chmod(mode)


def test_the_checks_are_listed_in_order():
    assert list(CHECKS) == [
        "python",
        "uv",
        "source_tools",
        "home_mode",
        "socket_path",
        "config",
        "db_schema",
        "daemon",
        "no_inet_listener",
        "signing_key",
        "sweep_job",
        "harness_installed",
        "harness_version",
        "sandbox_prereqs",
        "selftest",
        "lease_stuck",
    ]


def test_a_healthy_home_passes_every_check_but_the_skipped_ones(short_tmp):
    (short_tmp / "config.yaml").write_text("harness: {claude_code: {tested_version: 1.2.3}}")
    version = subprocess.CompletedProcess([], 0, b"1.2.3 (Claude Code)\n", b"")
    tools = _which("uv", "git", "ssh", "claude", "bwrap", "socat")
    ctx = _ctx(short_tmp, which=tools, run=lambda argv, stdin: version)
    no_match = subprocess.CompletedProcess([], 1, b"", b"")
    inside = DaemonContext(
        db_path=short_tmp / "evalwright.db",
        pid=4321,
        platform="darwin",
        run=lambda argv, stdin: no_match,
    )
    with serve(short_tmp, doctor=inside):
        results = [check(ctx) for check in CHECKS.values()]
    assert [result.name for result in results] == list(CHECKS)
    skipped = [result.name for result in results if result.status == Status.SKIP]
    assert skipped == ["sweep_job", "selftest"]
    others = [result for result in results if result.name not in skipped]
    assert others == [CheckResult(result.name, Status.PASS, "") for result in others]


def test_the_statuses_are_the_four_words():
    assert [str(status) for status in Status] == ["pass", "fail", "skip", "warn"]


@pytest.mark.parametrize("version", [(3, 13), (3, 14), (4, 0)])
def test_python_passes_from_3_13(tmp_path, version):
    assert checks.python(_ctx(tmp_path, python_version=version)).status == Status.PASS


def test_python_fails_below_3_13(tmp_path):
    hint = _not_passed(checks.python(_ctx(tmp_path, python_version=(3, 12))), "python")
    assert "3.12" in hint
    assert "3.13" in hint


def test_python_looks_at_the_running_interpreter_by_default(tmp_path):
    ctx = DoctorContext(
        config=None,
        home=tmp_path,
        platform="linux",
        clock=FakeClock(1_000),
        which=_which(),
        run=_run,
        key_store=None,
    )
    assert checks.python(ctx).status == Status.PASS  # the package needs 3.13 itself


def test_uv_follows_the_injected_which(tmp_path):
    assert checks.uv(_ctx(tmp_path, which=_which("uv"))).status == Status.PASS
    assert "uv" in _not_passed(checks.uv(_ctx(tmp_path, which=_which("git", "ssh"))), "uv")


@pytest.mark.parametrize(
    ("found", "missing"),
    [(["git"], "ssh"), (["ssh"], "git"), ([], "git, ssh")],
)
def test_a_missing_source_tool_fails_only_with_a_gitlab_host(tmp_path, found, missing):
    without_host = checks.source_tools(_ctx(tmp_path, which=_which(*found)))
    (tmp_path / "config.yaml").write_text("drivers: {gitlab: {hosts: [git.example.com]}}")
    with_host = checks.source_tools(_ctx(tmp_path, which=_which(*found)))
    for result, status in [(without_host, Status.WARN), (with_host, Status.FAIL)]:
        hint = _not_passed(result, "source_tools", status)
        assert f"not on PATH: {missing}: " in hint


def test_a_missing_source_tool_fails_without_a_config(tmp_path):
    result = checks.source_tools(_ctx(tmp_path, config=None, which=_which("git")))
    assert "ssh" in _not_passed(result, "source_tools")


def test_a_private_home_passes_without_a_socket_and_with_a_private_one(short_tmp):
    short_tmp.chmod(0o700)
    assert checks.home_mode(_ctx(short_tmp)).status == Status.PASS
    _bind(short_tmp / "evalwright.sock", 0o600)
    assert checks.home_mode(_ctx(short_tmp)).status == Status.PASS


@pytest.mark.parametrize("mode", [0o755, 0o710, 0o701, 0o500, 0o1700])
def test_a_home_with_another_mode_fails(short_tmp, mode):
    home = short_tmp / "the home"
    home.mkdir()
    home.chmod(mode)
    hint = _not_passed(checks.home_mode(_ctx(home)), "home_mode")
    assert hint == f"{home} has mode {mode:04o}, not 0700: run chmod 00700 '{home}'"


@pytest.mark.parametrize("mode", [0o644, 0o660, 0o400])
@pytest.mark.parametrize("name", ["home/evalwright.sock", "other.sock"])
def test_a_socket_with_another_mode_fails(short_tmp, name, mode):
    home, path = short_tmp / "home", short_tmp / name
    home.mkdir(mode=0o700)
    if path.parent != home:
        (home / "config.yaml").write_text(f"socket: {path}")
    _bind(path, mode)
    hint = _not_passed(checks.home_mode(_ctx(home)), "home_mode")
    assert hint == f"{path} has mode {mode:04o}, not 0600: run chmod 00600 {path}"


def test_a_folder_in_the_place_of_the_socket_gets_no_chmod(short_tmp):
    home, folder = short_tmp / "home", short_tmp / "folder"
    home.mkdir(mode=0o700)
    folder.mkdir(mode=0o700)
    (home / "config.yaml").write_text(f"socket: {folder}")
    hint = _not_passed(checks.home_mode(_ctx(home)), "home_mode")
    assert f"{folder} exists and is not a socket" in hint
    assert "chmod" not in hint


@pytest.mark.parametrize("place", ["file", "link to a socket", "dangling link"])
def test_what_is_not_a_socket_fails_whatever_its_mode(short_tmp, place):
    path = short_tmp / "evalwright.sock"
    if place == "file":
        path.touch()
        path.chmod(0o600)
    else:
        path.symlink_to(short_tmp / "real.sock")
    if place == "link to a socket":
        _bind(short_tmp / "real.sock", 0o600)
    hint = _not_passed(checks.home_mode(_ctx(short_tmp)), "home_mode")
    assert f"{path} exists and is not a socket" in hint
    assert "chmod" not in hint


def test_a_home_that_is_a_link_to_a_private_folder_passes(short_tmp):
    (short_tmp / "real").mkdir(mode=0o700)
    home = short_tmp / "home"
    home.symlink_to(short_tmp / "real")
    assert checks.home_mode(_ctx(home)).status == Status.PASS


def test_a_missing_home_fails_and_names_init(tmp_path):
    hint = _not_passed(checks.home_mode(_ctx(tmp_path / "none")), "home_mode")
    assert str(tmp_path / "none") in hint
    assert "evalwright init" in hint


def test_a_socket_that_cannot_be_looked_at_fails(short_tmp):
    (short_tmp / "file").touch()
    (short_tmp / "config.yaml").write_text(f"socket: {short_tmp}/file/evalwright.sock")
    assert "Not a directory" in _not_passed(checks.home_mode(_ctx(short_tmp)), "home_mode")


def test_a_line_break_in_the_home_stays_on_one_line(tmp_path):
    home = tmp_path / "two\nlines"
    home.mkdir()
    home.chmod(0o755)
    assert "two\\nlines" in _not_passed(checks.home_mode(_ctx(home)), "home_mode")


def _home_with_socket_bytes(length: int) -> Path:
    """A home, which needn't exist, whose default socket path is ``length`` bytes long."""
    home = Path("/" + "h" * (length - len("//evalwright.sock")))
    assert len(os.fsencode(home / "evalwright.sock")) == length
    return home


def _with_default_socket(platform: str, length: int) -> DoctorContext:
    home = _home_with_socket_bytes(length)
    return _ctx(home, platform=platform)


def _with_socket(home: Path, platform: str, path: str) -> DoctorContext:
    (home / "config.yaml").write_text(f"socket: {path}", encoding="utf-8")
    return _ctx(home, platform=platform)


def _assert_too_long(ctx: DoctorContext, path: str, limit: int) -> None:
    """The check fails, and its hint names the path, its length, the limit and the fix."""
    hint = _not_passed(checks.socket_path(ctx), "socket_path")
    for part in (path, f"{limit + 1} bytes", f"limit of {limit}", "socket:", "config.yaml"):
        assert part in hint


@pytest.mark.parametrize(("platform", "limit"), LIMITS)
def test_the_default_socket_path_may_be_as_long_as_the_limit(platform, limit):
    assert checks.socket_path(_with_default_socket(platform, limit)).status == Status.PASS
    ctx = _with_default_socket(platform, limit + 1)
    _assert_too_long(ctx, f"{ctx.home}/evalwright.sock", limit)


@pytest.mark.parametrize(("platform", "limit"), LIMITS)
def test_a_socket_path_from_the_config_is_measured_in_bytes(tmp_path, platform, limit):
    fits = "/" + "s" * (limit - 1)
    assert checks.socket_path(_with_socket(tmp_path, platform, fits)).status == Status.PASS
    non_ascii = "/" + "s" * (limit - 2) + "\u00e9"
    assert len(non_ascii) == limit
    for path in (f"{fits}s", non_ascii):
        _assert_too_long(_with_socket(tmp_path, platform, path), path, limit)


@pytest.mark.parametrize(("platform", "limit"), LIMITS)
def test_a_home_too_long_to_look_inside_still_gets_its_length(platform, limit):
    home = Path("/" + "h" * 300)  # longer than a file name may be, so its config can't load
    hint = _not_passed(
        checks.socket_path(_ctx(home, config=None, platform=platform)), "socket_path"
    )
    for part in (f"{home}/evalwright.sock is 317 bytes", f"limit of {limit}", "socket:"):
        assert part in hint


def test_a_short_socket_path_in_the_config_makes_up_for_a_long_home():
    home = _home_with_socket_bytes(200)
    ctx = _ctx(home, config=Config(home, {"socket": "/tmp/example.sock"}))
    assert checks.socket_path(ctx).status == Status.PASS


@pytest.mark.parametrize("name", ["home_mode", "socket_path"])
def test_a_check_of_the_socket_fails_without_a_config(short_tmp, name):
    assert "config" in _not_passed(CHECKS[name](_ctx(short_tmp, config=None)), name)


def test_config_passes_for_a_valid_file(tmp_path):
    (tmp_path / "config.yaml").write_text("notes: {enabled: true}")
    assert checks.config(_ctx(tmp_path)).status == Status.PASS


@pytest.mark.parametrize("name", ["config.yaml", "config.local.yaml"])
@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("scheduler: {wokers: 2}", "unknown key 'scheduler.wokers'"),
        ("scheduler: {workers: none}", "scheduler.workers must be"),
        ("notes: [", "is not valid YAML"),
    ],
)
def test_config_fails_for_an_invalid_file(tmp_path, name, text, problem):
    (tmp_path / name).write_text(text)
    # The context has no config, as when the caller could not load it either.
    assert problem in _not_passed(checks.config(_ctx(tmp_path, config=None)), "config")


def test_config_looks_at_the_files_not_at_the_loaded_config(tmp_path):
    ctx = _ctx(tmp_path)
    (tmp_path / "config.yaml").write_text("wokers: 2")
    assert str(tmp_path) in _not_passed(checks.config(ctx), "config")


def test_config_fails_without_the_message_of_an_unexpected_error(tmp_path, monkeypatch):
    def broken(home: Path) -> Config:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(checks, "load", broken)
    assert SECRET not in _not_passed(checks.config(_ctx(tmp_path, config=None)), "config")


def test_config_does_not_show_a_token_in_the_place_of_a_key(tmp_path):
    token = dict(FAKE_TOKENS)["github"]
    (tmp_path / "config.yaml").write_text(f"{token}: 1")
    assert token not in _not_passed(checks.config(_ctx(tmp_path, config=None)), "config")


def test_signing_key_only_asks_whether_there_is_one(tmp_path):
    there = _ctx(tmp_path, key_store=ExistsOnlyKeyStore(True))
    assert checks.signing_key(there) == CheckResult("signing_key", Status.PASS, "")
    missing = _ctx(tmp_path, key_store=ExistsOnlyKeyStore(False))
    assert "evalwright init" in _not_passed(checks.signing_key(missing), "signing_key")


@pytest.mark.parametrize("error", [RuntimeError(SECRET), OSError(5, SECRET)])
def test_signing_key_fails_without_the_message_of_an_error(tmp_path, error):
    ctx = _ctx(tmp_path, key_store=ExistsOnlyKeyStore(error))
    assert SECRET not in _not_passed(checks.signing_key(ctx), "signing_key")


def test_signing_key_says_what_to_do_about_a_locked_keychain(tmp_path):
    ctx = _ctx(tmp_path, key_store=ExistsOnlyKeyStore(KeyStoreError(SECRET)))
    hint = _not_passed(checks.signing_key(ctx), "signing_key")
    assert "unlock the login keychain" in hint
    assert SECRET not in hint


def test_signing_key_fails_without_a_key_store(tmp_path):
    hint = _not_passed(checks.signing_key(_ctx(tmp_path, key_store=None)), "signing_key")
    assert "config" in hint


def test_sweep_job_is_skipped_and_says_who_sweeps(tmp_path):
    hint = _not_passed(checks.sweep_job(_ctx(tmp_path)), "sweep_job", Status.SKIP)
    assert "the daemon runs the daily sweep" in hint
    assert "logs/daemon.log" in hint


@pytest.mark.parametrize("name", ["uv", "source_tools"])
def test_a_check_that_raises_fails_instead(tmp_path, name):
    def which(tool: str) -> str:
        raise PermissionError(13, SECRET)

    hint = _not_passed(CHECKS[name](_ctx(tmp_path, which=which)), name)
    assert "PermissionError" in hint
    assert SECRET not in hint
