"""The doctor's checks of the harness (FR-3). The tools, their output and the platform are fakes."""

import subprocess
from pathlib import Path

import pytest
from claude_version import FORMS

from evalwright.classes import loader
from evalwright.classes.loader import ClassSpec
from evalwright.config.load import load
from evalwright.core.clock import FakeClock
from evalwright.doctor import checks
from evalwright.doctor.checks import CHECKS, CheckResult, DoctorContext, Status

SECRET = "fictitious secret text"
CLAUDE = "/opt/example/bin/claude"
LAUNCHER = 'claude is a launcher or another build, see "Launchers" in SECURITY.md'
HARNESS_CHECKS = ["harness_installed", "harness_version", "sandbox_prereqs", "selftest"]

# Not one of the shipped classes: they are all parsed-only.
NEEDS_SANDBOX = ClassSpec(("Read", "Bash(python3:*)"), 5, 45, "Run it.", parsed_only=False)


def _which(*found: str):
    return lambda name: f"/opt/example/bin/{name}" if name in found else None


def _refuse(argv: list[str], stdin: bytes):
    raise AssertionError(f"a check ran {argv}")


def _ctx(home: Path, **changes: object) -> DoctorContext:
    """A context on Linux with no tool installed, with ``changes``."""
    fields = {
        "config": None if "config" in changes else load(home),
        "home": home,
        "platform": "linux",
        "clock": FakeClock(1_000),
        "which": _which(),
        "run": _refuse,
        "key_store": None,
    }
    return DoctorContext(**fields | changes)


def _not_passed(result: CheckResult, name: str, status: Status) -> str:
    """The hint of a check that didn't pass, which is always one line."""
    assert (result.name, result.status) == (name, status)
    assert result.hint.strip()
    assert result.hint.isprintable()
    return result.hint


def test_the_harness_checks_come_last_in_order_and_go_by_their_names(tmp_path):
    assert list(CHECKS)[-5:] == [*HARNESS_CHECKS, "lease_stuck"]  # the daemon's own check
    for name in HARNESS_CHECKS:
        assert CHECKS[name] is getattr(checks, name)
        assert CHECKS[name](_ctx(tmp_path)).name == name


# harness_installed


def test_harness_installed_follows_the_injected_which(tmp_path):
    found = checks.harness_installed(_ctx(tmp_path, which=_which("claude")))
    assert found == CheckResult("harness_installed", Status.PASS, "")
    missing = checks.harness_installed(_ctx(tmp_path, which=_which("bwrap", "socat")))
    assert "claude" in _not_passed(missing, "harness_installed", Status.FAIL)


def _installed(home: Path, claude: Path) -> CheckResult:
    return checks.harness_installed(_ctx(home, which={"claude": str(claude)}.get))


@pytest.mark.parametrize("links", [0, 1, 2])
@pytest.mark.parametrize(
    ("content", "status", "hint"),
    [
        (b"#!/bin/sh\nexec /opt/example/claude\n", Status.WARN, LAUNCHER),
        (b"#!", Status.WARN, LAUNCHER),
        (b"\x7fELF #!/bin/sh\n", Status.PASS, ""),
        (b"#", Status.PASS, ""),
        (b"", Status.PASS, ""),
    ],
    ids=["script", "only the mark", "program", "one byte", "empty"],
)
def test_a_script_is_a_warning_and_a_link_alone_is_none(tmp_path, links, content, status, hint):
    claude = tmp_path / "program"
    claude.write_bytes(content)
    for number in range(links):
        link = tmp_path / f"link{number}"
        link.symlink_to(claude)
        claude = link
    assert _installed(tmp_path, claude) == CheckResult("harness_installed", status, hint)


def test_a_claude_that_cannot_be_read_passes(tmp_path):
    # Not a file without the permission: root could read it.
    for claude in (tmp_path, tmp_path / "none"):
        assert _installed(tmp_path, claude) == CheckResult("harness_installed", Status.PASS, "")


# harness_version

PUBLIC_VERSION = FORMS["public"].printed.encode()
NAMED_VERSION = FORMS["name-first"].printed.encode()


def _version(
    home: Path, answer: tuple[int, bytes] | Exception, tested: str = "2.1.358"
) -> CheckResult:
    """The result if ``claude --version`` gives ``answer`` and the tested version is ``tested``."""
    (home / "config.yaml").write_text(f"harness: {{claude_code: {{tested_version: {tested}}}}}")
    calls = []

    def run(argv: list[str], stdin: bytes) -> subprocess.CompletedProcess[bytes]:
        calls.append((argv, stdin))
        if isinstance(answer, Exception):
            raise answer
        code, stdout = answer
        return subprocess.CompletedProcess(argv, code, stdout, SECRET.encode())

    result = checks.harness_version(_ctx(home, which=_which("claude"), run=run))
    assert calls == [([CLAUDE, "--version"], b"")]
    return result


@pytest.mark.parametrize(("printed", "version"), [FORMS["public"], ("2.1.358", "2.1.358")])
def test_the_tested_version_passes(tmp_path, printed, version):
    result = _version(tmp_path, (0, printed.encode()), tested=version)
    assert result == CheckResult("harness_version", Status.PASS, "")


@pytest.mark.parametrize(
    ("printed", "version"),
    [
        FORMS["name-first"],
        ("claude 2.1.358\n", "2.1.358"),
        ("2.1.358 (Example Build)\n", "2.1.358"),
        ("2.1.358 (Claude Code)\nExample Build\n", "2.1.358"),
    ],
)
def test_the_tested_version_in_another_form_is_a_warning(tmp_path, printed, version):
    result = _version(tmp_path, (0, printed.encode()), tested=version)
    assert result == CheckResult("harness_version", Status.WARN, LAUNCHER)


@pytest.mark.parametrize("installed", ["2.1.359", "2.1.35", "2.1.3580", "1.0.0", "2.1.358-beta.1"])
def test_another_version_is_a_warning_that_names_both(tmp_path, installed):
    result = _version(tmp_path, (0, f"{installed} (Claude Code)\n".encode()))
    hint = _not_passed(result, "harness_version", Status.WARN)
    assert f"claude is {installed}, " in hint
    assert "tested version is 2.1.358:" in hint


@pytest.mark.parametrize("tested", ["0.0.0", "9.9.9.1235"])
def test_a_version_after_the_name_is_named_alone_if_another_was_tested(tmp_path, tested):
    result = _version(tmp_path, (0, NAMED_VERSION), tested=tested)
    hint = _not_passed(result, "harness_version", Status.WARN)
    assert "claude is 9.9.9.1234, " in hint
    assert f"tested version is {tested}:" in hint
    assert "Example Build" not in hint


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ((1, PUBLIC_VERSION), "ended with 1"),
        ((-9, PUBLIC_VERSION), "ended with -9"),
        (FileNotFoundError(2, SECRET), "FileNotFoundError"),
        (PermissionError(13, SECRET), "PermissionError"),
        (OSError(8, SECRET), "OSError"),
        (subprocess.TimeoutExpired(SECRET, 30, b"2.1.358"), "TimeoutExpired"),
        (TimeoutError(SECRET), "TimeoutError"),
        ((0, b""), "printed no version"),
        ((0, SECRET.encode()), "printed no version"),
        ((0, b"2.1 (Claude Code)\n"), "printed no version"),
        ((0, SECRET.encode() + b" 2.1.358\n"), "printed no version"),
        ((0, b"2.1.358 \xff\n"), "printed no version"),
    ],
)
def test_without_a_readable_version_it_fails(tmp_path, answer, problem):
    hint = _not_passed(_version(tmp_path, answer), "harness_version", Status.FAIL)
    assert f"claude --version {problem}" in hint or f"({problem})" in hint
    assert "install Claude Code again" in hint
    assert SECRET not in hint


def test_harness_version_fails_without_claude_and_runs_nothing(tmp_path):
    hint = _not_passed(checks.harness_version(_ctx(tmp_path)), "harness_version", Status.FAIL)
    assert "claude isn't on PATH" in hint


def test_harness_version_fails_without_a_config(tmp_path):
    result = checks.harness_version(_ctx(tmp_path, config=None, which=_which("claude")))
    assert "config" in _not_passed(result, "harness_version", Status.FAIL)


# sandbox_prereqs

MISSING = [
    (["bwrap"], ["socat"]),
    (["socat"], ["bwrap"]),
    ([], ["bwrap", "socat"]),
]


def _prereqs(home: Path, *found: str, **changes: object) -> CheckResult:
    return checks.sandbox_prereqs(_ctx(home, which=_which(*found), **changes))


def _assert_names(result: CheckResult, status: Status, missing: list[str]) -> None:
    hint = _not_passed(result, "sandbox_prereqs", status)
    assert [tool for tool in ("bwrap", "socat") if tool in hint] == missing


@pytest.mark.parametrize(("found", "missing"), MISSING)
def test_a_missing_tool_fails_only_if_an_enabled_class_needs_the_sandbox(
    tmp_path, monkeypatch, found, missing
):
    _assert_names(_prereqs(tmp_path, *found), Status.WARN, missing)
    monkeypatch.setitem(loader._BUILT_IN, "test_only", NEEDS_SANDBOX)
    _assert_names(_prereqs(tmp_path, *found), Status.FAIL, missing)


def test_with_both_tools_it_passes_whatever_is_enabled(tmp_path, monkeypatch):
    passed = CheckResult("sandbox_prereqs", Status.PASS, "")
    assert _prereqs(tmp_path, "bwrap", "socat") == passed
    monkeypatch.setitem(loader._BUILT_IN, "test_only", NEEDS_SANDBOX)
    assert _prereqs(tmp_path, "bwrap", "socat") == passed


@pytest.mark.parametrize(
    ("endpoint_classes", "status"),
    [
        (["[research]"], Status.WARN),
        (["[mr_review]"], Status.FAIL),
        (["[research]", "[mr_review]"], Status.FAIL),
        ([], Status.WARN),
    ],
)
def test_a_class_counts_only_if_an_endpoint_runs_it(
    tmp_path, monkeypatch, endpoint_classes, status
):
    monkeypatch.setitem(loader._BUILT_IN, "mr_review", NEEDS_SANDBOX)
    endpoints = ", ".join(
        f"{{id: e{number}, harness: claude_code, auth: subscription_login, labels: [public], "
        f"classes: {classes}}}"
        for number, classes in enumerate(endpoint_classes)
    )
    (tmp_path / "config.yaml").write_text(f"endpoints: [{endpoints}]")
    _assert_names(_prereqs(tmp_path, "bwrap"), status, ["socat"])


def test_without_a_config_every_class_counts(tmp_path, monkeypatch):
    _assert_names(_prereqs(tmp_path, "bwrap", config=None), Status.WARN, ["socat"])
    monkeypatch.setitem(loader._BUILT_IN, "test_only", NEEDS_SANDBOX)
    _assert_names(_prereqs(tmp_path, "bwrap", config=None), Status.FAIL, ["socat"])


def test_macos_skips_it_even_if_a_class_needs_the_sandbox(tmp_path, monkeypatch):
    monkeypatch.setitem(loader._BUILT_IN, "test_only", NEEDS_SANDBOX)
    result = _prereqs(tmp_path, platform="darwin")
    assert "macOS" in _not_passed(result, "sandbox_prereqs", Status.SKIP)


# selftest


def test_selftest_is_skipped_and_names_the_live_doctor(tmp_path):
    hint = _not_passed(checks.selftest(_ctx(tmp_path)), "selftest", Status.SKIP)
    assert "evalwright doctor --live" in hint


@pytest.mark.parametrize("name", ["harness_installed", "harness_version", "sandbox_prereqs"])
def test_a_harness_check_that_raises_fails_instead(tmp_path, name):
    def which(tool: str) -> str:
        raise PermissionError(13, SECRET)

    hint = _not_passed(CHECKS[name](_ctx(tmp_path, which=which)), name, Status.FAIL)
    assert "PermissionError" in hint
    assert SECRET not in hint
