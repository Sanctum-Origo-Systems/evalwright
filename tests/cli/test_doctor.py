"""``evalwright doctor`` without ``--live`` (FR-3).

The tools, their output and the platform are fakes. Where a stand-in for ``claude`` must be on PATH,
the command runs in a process of its own, whose PATH has nothing but stand-ins.
"""

import json
import os
import select
import signal
import subprocess
import sys
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest
from fake_tokens import FAKE_TOKENS
from task_daemon import serve

from evalwright.cli import doctor
from evalwright.cli.main import main
from evalwright.daemon.doctor import DaemonContext
from evalwright.doctor.checks import CheckResult, Status
from evalwright.security.tty import FakeTty

BASE = [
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
]
HARNESS = ["harness_installed", "harness_version", "sandbox_prereqs", "selftest", "lease_stuck"]
TOOLS = ("uv", "git", "ssh", "claude", "bwrap", "socat")
INSTALLED = "1.2.3"
LIMIT = 107  # of a socket path on Linux
MAX_COLUMNS = 100
WAIT_SECONDS = 30
MARKER = "marker-39c7"
PASSPHRASE = "fictitious passphrase"
PID = 4321  # the daemon's, as the fakes have it
LAUNCHER = 'claude is a launcher or another build, see "Launchers" in SECURITY.md'

# Runs the command with a time limit, then the adapter's own ``version`` if asked to. With an
# ``up``, the limit of a program starts when it has made that file, or ended: a busy machine may
# take longer than the limit to start it.
IN_A_PROCESS = """\
import os, sys, time
from pathlib import Path
from evalwright.adapters.claude_code import ClaudeCode
from evalwright.cli import doctor
from evalwright.cli.main import main
from evalwright.core.clock import SystemClock

seconds, home, then, up = sys.argv[1:]
doctor.PROGRAM_SECONDS = float(seconds)
communicate = doctor._communicate

def communicate_once_up(process, *args):
    while up and process.poll() is None and not os.path.exists(up):
        time.sleep(0.01)
    return communicate(process, *args)

doctor._communicate = communicate_once_up
code = main(["doctor", "--home", home], platform="linux")
if then == "version":
    ClaudeCode(Path(home), os.environ, SystemClock()).version()
sys.exit(code)
"""


@pytest.fixture
def home(short_tmp, capsys):
    """A home that ``init`` made just before Claude Code was updated to ``INSTALLED``."""
    home = short_tmp / "h"
    tty = FakeTty([PASSPHRASE, PASSPHRASE])
    harness = SimpleNamespace(version=lambda: "1.2.2")
    assert main(["init", "--home", str(home)], platform="linux", tty=tty, harness=harness) == 0
    capsys.readouterr()
    return home


def _which(name):
    return f"/opt/example/bin/{name}" if name in TOOLS else None


def _run(argv, stdin):
    assert (argv, stdin) == (["/opt/example/bin/claude", "--version"], b"")
    return subprocess.CompletedProcess(argv, 0, f"{INSTALLED} (Claude Code)\n".encode(), b"")


def _main(*argv, **changes):
    return main(argv, **{"platform": "linux", "which": _which, "run": _run} | changes)


@pytest.fixture
def run(home, capsys):
    """Run ``doctor`` on the home. Returns its exit code and its lines on stdout."""

    def run(*flags, home=home, **changes):
        code = _main("doctor", "--home", str(home), *flags, **changes)
        out, err = capsys.readouterr()
        assert err == ""
        return code, out.splitlines()

    return run


def _columns(line):
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in line)


def _parsed(lines):
    """Each check's status word and hint by its name. The lines are in order and none is wide."""
    parsed = {}
    for line in lines:
        assert _columns(line) <= MAX_COLUMNS
        head, _, hint = line.partition(": ")
        status, name = head.split(" ")
        assert bool(hint.strip()) == (status != "PASS")
        parsed[name] = (status, hint)
    assert list(parsed) == BASE + HARNESS
    assert len(lines) == len(parsed)
    return parsed


def _inside(home, output=b""):
    """What the daemon's own checks look at: ``lsof`` prints ``output`` about its PID."""

    def lsof(argv, stdin):
        assert argv[argv.index("-p") + 1] == str(PID)
        return subprocess.CompletedProcess(argv, 0 if output else 1, output, b"")

    return DaemonContext(db_path=home / "evalwright.db", pid=PID, platform="darwin", run=lsof)


def test_a_fresh_home_without_a_daemon_fails_only_the_daemon_check(run):
    code, lines = run()
    assert code == 1
    parsed = _parsed(lines)
    by_status = {}
    for name, (status, _) in parsed.items():
        by_status.setdefault(status, []).append(name)
    assert by_status == {
        "PASS": [
            *("python", "uv", "source_tools", "home_mode", "socket_path", "config"),
            *("signing_key", "harness_installed", "sandbox_prereqs"),
        ],
        "SKIP": ["db_schema", "no_inet_listener", "sweep_job", "selftest", "lease_stuck"],
        "FAIL": ["daemon"],
        "WARN": ["harness_version"],
    }
    assert "evalwright daemon --foreground" in parsed["daemon"][1]
    assert "PASS python" in lines


def test_a_running_daemon_passes_and_a_warning_does_not_change_the_exit_code(home, run):
    (home / "config.local.yaml").write_text("harness: {claude_code: {tested_version: 9.8.7}}")
    with serve(home, doctor=_inside(home)):
        code, lines = run()
    assert code == 0
    parsed = _parsed(lines)
    for name in ("daemon", "db_schema", "no_inet_listener", "lease_stuck"):
        assert f"PASS {name}" in lines
    status, hint = parsed["harness_version"]
    assert status == "WARN"
    assert INSTALLED in hint
    assert "9.8.7" in hint
    assert {status for status, _ in parsed.values()} == {"PASS", "SKIP", "WARN"}


def test_an_inet_socket_of_the_daemon_fails(home, run):
    socket_line = b"python 4321 example 7u IPv4 0x1 0t0 TCP 127.0.0.1:8080 (LISTEN)\n"
    with serve(home, doctor=_inside(home, socket_line)):
        code, lines = run()
    assert code == 1
    parsed = _parsed(lines)
    assert parsed["daemon"] == ("PASS", "")
    status, hint = parsed["no_inet_listener"]
    assert status == "FAIL"
    assert "TCP or UDP socket" in hint


def test_a_home_that_others_can_read_fails(home, run):
    home.chmod(0o755)
    code, lines = run()
    assert code == 1
    status, hint = _parsed(lines)["home_mode"]
    assert status == "FAIL"
    assert "has mode 0755, not 0700: run chmod 00700 " in hint


@pytest.mark.parametrize(
    "name",
    ["h" * 200, "h " * 100, "\u8a9e" * 60, "h\n" * 100],
    ids=["one word", "many words", "wide characters", "escapes"],
)
def test_a_too_long_socket_path_still_shows_its_length_and_the_limit(home, run, name):
    path = f"{home}/{name}"
    (home / "config.local.yaml").write_text(json.dumps({"socket": path}))
    code, lines = run()
    assert code == 1
    status, hint = _parsed(lines)["socket_path"]
    assert status == "FAIL"
    assert f" is {len(path.encode())} bytes, over the limit of {LIMIT}: set socket: " in hint


@pytest.mark.parametrize("length", [LIMIT + 1, 317])
def test_a_home_with_a_too_long_socket_path_gets_a_line_too(short_tmp, run, length):
    home = short_tmp / ("h" * (length - len(f"{short_tmp}//evalwright.sock")))
    code, lines = run(home=home)  # the longer one is longer than a file name may be
    assert code == 1
    status, hint = _parsed(lines)["socket_path"]
    assert status == "FAIL"
    assert f" is {length} bytes, over the limit of {LIMIT}: set socket: " in hint


def test_a_hint_that_is_too_long_is_cut_but_whole_in_json(home, run):
    key = "k" * 150
    (home / "config.yaml").write_text(f"{key}: 1")
    code, lines = run()
    assert code == 1
    [line] = [line for line in lines if line.startswith("FAIL config: ")]
    assert len(line) == MAX_COLUMNS
    assert line.endswith("k...")
    _parsed(lines)
    code, [text] = run("--json", "--only", "config")
    assert code == 1
    [result] = json.loads(text)["results"]
    assert key in result["hint"]
    assert str(home) in result["hint"]


def _shown(hint, *paths):
    return doctor._line(CheckResult("uv", Status.FAIL, hint), paths)


def test_a_line_that_fits_exactly_is_not_changed():
    path = "/opt/" + "p" * (MAX_COLUMNS - len("FAIL uv: /opt/ is wrong"))
    line = _shown(f"{path} is wrong", path)
    assert line == f"FAIL uv: {path} is wrong"
    assert len(line) == MAX_COLUMNS


def test_a_path_is_shortened_in_its_middle_and_only_as_far_as_needed():
    path = "/opt/" + "p" * 60 + "/end"
    line = _shown(f"{path} is wrong: remove {path}", path)
    assert len(line) == MAX_COLUMNS
    assert line.startswith("FAIL uv: /op...")
    assert "p/end is wrong: remove /opt/ppp" in line
    assert line.endswith("ppp/end")


def test_a_config_that_is_nested_too_deeply_fails_its_check_and_not_the_command(home, run):
    (home / "config.yaml").write_text("a: " + "{a: " * 5000)
    code, lines = run()
    assert code == 1
    assert _parsed(lines)["config"][0] == "FAIL"
    code, [text] = run("--json")
    assert code == 1
    results = {result["name"]: result for result in json.loads(text)["results"]}
    assert list(results) == BASE + HARNESS
    assert results["config"]["status"] == "fail"
    assert "RecursionError" in results["config"]["hint"]


def test_json_lists_every_check_wherever_the_flag_is(home, capsys, run):
    text_code, lines = run()
    outputs = []
    for argv in (["--json", "doctor"], ["doctor", "--json"]):
        assert _main(*argv, "--home", str(home)) == text_code == 1
        outputs.append(capsys.readouterr().out)
    assert outputs[0] == outputs[1]
    results = json.loads(outputs[0])["results"]
    assert [result["name"] for result in results] == BASE + HARNESS
    for result, (status, hint) in zip(results, _parsed(lines).values(), strict=True):
        assert set(result) == {"name", "status", "hint"}
        assert result["status"].upper() == status
        assert bool(result["hint"]) == bool(hint)


@pytest.mark.parametrize(
    ("text", "code", "status"), [("", 0, "pass"), ("wokers: 2", 1, "fail")], ids=["valid", "not"]
)
def test_only_runs_just_that_check(home, run, monkeypatch, text, code, status):
    def refuse(ctx):
        raise AssertionError("another check ran")

    checks = {name: refuse for name in doctor.CHECKS} | {"config": doctor.CHECKS["config"]}
    monkeypatch.setattr(doctor, "CHECKS", checks)
    (home / "config.local.yaml").write_text(text)
    found, [line] = run("--only", "config")
    assert found == code
    assert line.split(":")[0] == f"{status.upper()} config"
    assert ("wokers" in line) == (code == 1)
    found, [text] = run("--only", "config", "--json")
    assert found == code
    [result] = json.loads(text)["results"]
    assert (result["name"], result["status"]) == ("config", status)
    assert ("wokers" in result["hint"]) == (code == 1)


@pytest.mark.parametrize(
    ("flags", "named"),
    [
        (["--only", "no_such_check"], "no_such_check"),
        (["--json", "--only", "no_such_check"], "no_such_check"),
        (["--only", ""], "no check is named"),
        (["--live", "--only", "config"], "--only"),
    ],
)
def test_arguments_that_make_no_sense_are_a_usage_error(home, capsys, flags, named):
    assert _main("doctor", "--home", str(home), *flags) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert named in err
    assert len(err.splitlines()) == 1


def test_no_token_is_printed_even_in_part(home, run, capsys):
    token = dict(FAKE_TOKENS)["github"]
    config = {"harness": {"claude_code": {"tested_version": token}}}
    (home / "config.local.yaml").write_text(json.dumps(config))
    _, lines = run()
    _, [text] = run("--json")
    assert "[REDACTED]" in _parsed(lines)["harness_version"][1]
    assert _main("doctor", "--home", str(home), "--only", token) == 2
    for output in ("\n".join(lines), text, capsys.readouterr().err):
        assert token[:8] not in output


def test_on_macos_the_keychain_is_asked_through_the_same_run(home, run):
    asked = []

    def security(argv, stdin):
        asked.append(argv[:2])
        raise subprocess.TimeoutExpired(argv, 10)

    code, [line] = run("--only", "signing_key", platform="darwin", run=security)
    assert (code, asked) == (1, [["/usr/bin/security", "find-generic-password"]])
    assert line.startswith("FAIL signing_key: ")
    (home / "config.local.yaml").write_text("wokers: 2")
    code, [line] = run("--only", "signing_key", platform="darwin")
    assert code == 1
    assert "the config can't be loaded" in line


# The programs that the checks run


@pytest.fixture
def tools(short_tmp):
    """A folder with a program of each name, all of which only exit but for what a test writes."""
    folder = short_tmp / "bin"
    folder.mkdir()
    for name in TOOLS:
        _program(folder / name, "exit 0")
    return folder


def _program(path, text):
    path.write_text(f"#!/bin/sh\n{text}\n")
    path.chmod(0o755)


def _doctor_process(home, tools, *, seconds, then="", up="", **env):
    return subprocess.run(
        [sys.executable, "-c", IN_A_PROCESS, str(seconds), str(home), then, str(up)],
        env={"PATH": str(tools), "HOME": str(home), **env},
        input="from the terminal\n",
        capture_output=True,
        text=True,
        timeout=WAIT_SECONDS,
    )


@pytest.fixture
def held(short_tmp):
    """A pipe with a name, and a function that waits until no process has it open for writing.

    That function returns what was written.
    """
    path = short_tmp / "held"
    os.mkfifo(path)
    reader = os.open(path, os.O_RDONLY | os.O_NONBLOCK)

    def until_closed():
        written = b""
        while True:
            readable, _, _ = select.select([reader], [], [], WAIT_SECONDS)
            assert readable, "a process is still there"
            piece = os.read(reader, 100)
            if not piece:
                return written
            written += piece

    until_closed.path = path
    yield until_closed
    os.close(reader)


def test_a_program_may_take_ten_seconds():
    assert doctor.PROGRAM_SECONDS == 10


def test_a_claude_that_hangs_fails_its_check_and_leaves_no_process(home, tools, held):
    up = home / "up"
    _program(
        tools / "claude",
        f"exec 3> '{held.path}'\n/bin/sleep 60 &\necho started >&3\n: > '{up}'\nwait",
    )
    done = _doctor_process(home, tools, seconds=1, up=up)
    assert (done.returncode, done.stderr) == (1, "")
    parsed = _parsed(done.stdout.splitlines())
    status, hint = parsed["harness_version"]
    assert status == "FAIL"
    assert "TimeoutExpired" in hint
    assert parsed["harness_installed"] == ("WARN", LAUNCHER)  # the stand-in is a script
    assert held() == b"started\n"


def test_claude_gets_the_environment_of_the_adapter_and_no_input(home, tools):
    log = tools / "log"
    _program(
        tools / "claude",
        f"{{ /usr/bin/env; /bin/cat; echo end; }} >> '{log}'\necho '{INSTALLED} (Claude Code)'",
    )
    done = _doctor_process(
        home, tools, seconds=WAIT_SECONDS, then="version", LANG="C.UTF-8", EXAMPLE_MARKER=MARKER
    )
    assert (done.returncode, done.stderr) == (1, "")
    assert _parsed(done.stdout.splitlines())["harness_version"][0] == "WARN"
    from_doctor, from_adapter, rest = log.read_text().split("end\n")
    assert rest == ""
    assert sorted(from_doctor.splitlines()) == sorted(from_adapter.splitlines())
    assert f"PATH={tools}" in from_doctor.splitlines()
    assert MARKER not in from_doctor
    assert "from the terminal" not in from_doctor


def test_a_launcher_is_two_warnings_that_do_not_change_the_exit_code(home, tools, short_tmp):
    real, user = short_tmp / "real", short_tmp / "user"
    user.mkdir()
    printed = "claude 9.9.9.1234 (Example Build, channel stable)"
    _program(real, f"echo \"$*\" > '{user}/args'\necho '{printed}'")
    _program(
        tools / "claude",
        '/bin/mkdir -p "$HOME/.example-editor"\n'
        'echo "{}" > "$HOME/.example-editor/settings.json"\n'
        f"exec '{real}' --settings '{{}}' \"$@\"",
    )
    (home / "config.local.yaml").write_text("harness: {claude_code: {tested_version: 9.9.9.1234}}")
    with serve(home, doctor=_inside(home)):
        done = _doctor_process(home, tools, seconds=WAIT_SECONDS, HOME=str(user))
    assert (done.returncode, done.stderr) == (0, "")
    parsed = _parsed(done.stdout.splitlines())
    warned = {name: hint for name, (status, hint) in parsed.items() if status == "WARN"}
    assert warned == dict.fromkeys(["harness_installed", "harness_version"], LAUNCHER)
    assert "Example Build" not in done.stdout
    # The stand-in did what the real launcher does.
    assert (user / ".example-editor/settings.json").read_text() == "{}\n"
    assert (user / "args").read_text() == "--settings {} --version\n"


def test_a_link_to_a_link_to_a_program_is_no_launcher(home, run, short_tmp):
    program, link, claude = (short_tmp / name for name in ("program", "link", "claude"))
    program.write_bytes(b"\x7fELF")
    link.symlink_to(program)
    claude.symlink_to(link)
    (home / "config.local.yaml").write_text("harness: {claude_code: {tested_version: 2.1.358}}")

    def which(name):
        return str(claude) if name == "claude" else _which(name)

    def version(argv, stdin):
        assert argv == [str(claude), "--version"]
        return subprocess.CompletedProcess(argv, 0, b"2.1.358 (Claude Code)\n", b"")

    with serve(home, doctor=_inside(home)):
        code, lines = run(which=which, run=version)
    assert code == 0
    parsed = _parsed(lines)
    assert parsed["harness_installed"] == parsed["harness_version"] == ("PASS", "")


def _run_python(script, stdin=b"", *, seconds=WAIT_SECONDS):
    env = {"EXAMPLE_NAME": "value"}
    return doctor.run_program([sys.executable, "-c", script], stdin, env=env, seconds=seconds)


def test_a_program_has_a_session_of_its_own_and_only_the_given_input_and_variables():
    script = (
        "import os, sys; print(os.getsid(0) == os.getpid(), os.environ['EXAMPLE_NAME'], "
        "'PATH' in os.environ, sys.stdin.read()); print('problem', file=sys.stderr); sys.exit(3)"
    )
    done = _run_python(script, b"text")
    assert done.returncode == 3
    assert (done.stdout, done.stderr) == (b"True value False text\n", b"problem\n")


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_program_that_prints_far_too_much_is_an_error(stream):
    # Not without end: if the limit were gone, that would fill the memory.
    script = f"import sys\nfor _ in range(64): sys.{stream}.buffer.write(bytes(1_000_000))"
    with pytest.raises(subprocess.SubprocessError) as raised:
        _run_python(script)
    assert not isinstance(raised.value, subprocess.TimeoutExpired)


def test_the_limit_is_for_stdout_and_stderr_together():
    half = doctor.MAX_OUTPUT // 2
    script = "import sys; sys.stdout.write('o' * {}); sys.stderr.write('e' * {})"
    done = _run_python(script.format(half, half))
    assert (done.stdout, done.stderr) == (b"o" * half, b"e" * half)
    with pytest.raises(subprocess.SubprocessError):
        _run_python(script.format(half, half + 1))


def test_a_program_gets_a_long_input_whole_but_need_not_read_it():
    text = bytes(range(256)) * 2000  # more than a pipe holds
    script = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
    assert _run_python(script, text).stdout == text
    assert _run_python("print('done')", text).stdout == b"done\n"


def test_a_program_that_closes_its_output_and_goes_on_is_out_of_time_too():
    with pytest.raises(subprocess.TimeoutExpired):
        doctor.run_program(
            ["/bin/sh", "-c", "exec /bin/sleep 60 > /dev/null 2>&1"], b"", env={}, seconds=0.5
        )


def test_what_a_program_leaves_behind_is_ended_too(held):
    done = doctor.run_program(
        ["/bin/sh", "-c", f"exec 3> '{held.path}'; /bin/sleep 60 > /dev/null 2>&1 & echo done"],
        b"",
        env={},
        seconds=WAIT_SECONDS,
    )
    assert (done.returncode, done.stdout) == (0, b"done\n")
    held()


def test_an_interrupt_ends_the_program(monkeypatch):
    started = []

    def interrupted(process, *args, **options):
        started.append(process)
        raise KeyboardInterrupt

    monkeypatch.setattr(doctor, "_communicate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        doctor.run_program(["/bin/sleep", "60"], b"", env={}, seconds=WAIT_SECONDS)
    [process] = started
    assert process.returncode == -signal.SIGKILL


def test_a_program_that_is_not_there_is_an_os_error(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        doctor.run_program([str(tmp_path / "none")], b"", env={}, seconds=WAIT_SECONDS)
