"""``evalwright init`` and the global flags (FR-2). Every home is a ``short_tmp`` folder.

The platform and the terminal are injected, so a test does the same on Linux and macOS.
"""

import base64
import errno
import hashlib
import json
import logging
import os
import sqlite3
import stat
import subprocess
from collections.abc import Iterable
from contextlib import closing
from importlib.resources import files
from pathlib import Path

import pytest
import yaml
from claude_version import FORMS
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from evalwright import SCHEMA_VERSION
from evalwright.cli.main import build_parser, main
from evalwright.config.load import load, socket_path_ok
from evalwright.config.schema import validate
from evalwright.security import signing
from evalwright.security.tty import FakeTty, RealTty
from evalwright.store import db

FOLDERS = ["tasks", "evidence", "cache", "logs", "selftest", "evals", "reset-exports"]
ITEMS = [*(f"{name}/" for name in FOLDERS), "config.yaml", "evalwright.db"]
DEFAULTS = (files("evalwright.config") / "defaults.yaml").read_text(encoding="utf-8")
NO_VERSION = 'tested_version: "0.0.0"'
VERSION = "2.1.358"
CONFIG_CREATED = f"config.yaml: created, for Claude Code {VERSION}"
CONFIG_WITHOUT_VERSION = (
    "config.yaml: created, without a Claude Code version: "
    "install it, then set harness.claude_code.tested_version"
)
LIMIT = 107  # on Linux
PASSPHRASE = "fictitious pass\u00e9 phrase"
KEY_CREATED = "keys/user.key: created, public key written to config.yaml"
KEY_KEPT = "keys/user.key: already there, kept"


class CountingTty(FakeTty):
    """A fake terminal that counts its prompts."""

    def __init__(self, secrets: Iterable[str] = (), *, interactive: bool = True) -> None:
        super().__init__(secrets, interactive=interactive)
        self.prompts = 0

    def read_secret(self, prompt: str) -> str:
        self.prompts += 1
        return super().read_secret(prompt)


class RaisingTty(FakeTty):
    """A fake terminal where asking raises ``error``."""

    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self._error = error

    def read_secret(self, prompt: str) -> str:
        raise self._error


class FakeClaude:
    """A harness that only has a version, or raises an error in place of it. It counts the calls."""

    def __init__(self, answer: str | Exception = VERSION) -> None:
        self.calls = 0
        self._answer = answer

    def version(self) -> str:
        self.calls += 1
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


def _user() -> CountingTty:
    """A user who types the same passphrase twice."""
    return CountingTty([PASSPHRASE, PASSPHRASE])


def _main(
    *argv: str,
    tty: FakeTty | RealTty | None = None,
    platform: str = "linux",
    claude: FakeClaude | None = None,
) -> int:
    return main(
        argv,
        platform=platform,
        tty=_user() if tty is None else tty,
        harness=FakeClaude() if claude is None else claude,
    )


def _init(
    home: Path,
    *flags: str,
    tty: FakeTty | RealTty | None = None,
    platform: str = "linux",
    claude: FakeClaude | None = None,
) -> int:
    return _main("--home", str(home), *flags, "init", tty=tty, platform=platform, claude=claude)


def _config_before_the_key(home: Path, claude: FakeClaude) -> str:
    """The text of ``config.yaml`` after an ``init`` that has no terminal to make a key with."""
    assert _init(home, tty=FakeTty(interactive=False), claude=claude) == 5
    return (home / "config.yaml").read_bytes().decode()


def _tested_version(home: Path) -> str:
    return load(home).data["harness"]["claude_code"]["tested_version"]


def _signing(home: Path) -> dict[str, str]:
    return dict(load(home).data["signing"])


def _raw(public_key: str) -> bytes:
    assert public_key.startswith("ed25519:")
    return base64.b64decode(public_key.removeprefix("ed25519:"), validate=True)


def _assert_no_key(home: Path, capsys) -> str:
    """Nothing of a key is in ``home``. Returns the one line of error output."""
    assert not (home / "keys" / "user.key").exists()
    assert _signing(home) == {"key_store": "auto", "key_id": "", "public_key": ""}
    out, err = capsys.readouterr()
    assert "user.key" not in out
    assert len(err.splitlines()) == 1
    assert "Traceback" not in err
    return err


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _schema(path: Path) -> list[tuple]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall()


def _snapshot(home: Path) -> dict[str, tuple[int, bytes | None]]:
    """The mtime and bytes of everything in ``home``."""
    return {
        str(path.relative_to(home)): (
            path.stat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in home.rglob("*")
    }


def _error(capsys) -> str:
    """The one line a failure printed, with nothing on standard output."""
    out, err = capsys.readouterr()
    assert out == ""
    assert len(err.splitlines()) == 1
    assert "Traceback" not in err
    assert "Errno" not in err
    return err


def _home_with_socket_bytes(folder: Path, length: int) -> Path:
    """A home in ``folder`` whose default socket path is ``length`` bytes long."""
    home = folder / ("h" * (length - len(f"{folder}//evalwright.sock")))
    assert len(str(home / "evalwright.sock")) == length
    return home


def test_first_run_creates_every_item(short_tmp, capsys):
    home = short_tmp / "h"
    assert _init(home) == 0
    assert _mode(home) == 0o700
    assert all((home / name).is_dir() for name in FOLDERS)
    assert sorted(p.name for p in home.iterdir()) == sorted(
        ["keys", *(item.rstrip("/") for item in ITEMS)]
    )
    assert capsys.readouterr().out.splitlines() == [
        *(f"{item}: created" for item in [str(home), *(f"{name}/" for name in FOLDERS)]),
        CONFIG_CREATED,
        "evalwright.db: created",
        KEY_CREATED,
    ]


def test_written_config_is_the_valid_defaults_the_version_and_the_key(short_tmp):
    home = short_tmp / "h"
    assert _init(home) == 0
    text = (home / "config.yaml").read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    validate(doc)
    key = doc["signing"]
    assert key["key_store"] == "auto"
    assert text == DEFAULTS.replace(NO_VERSION, f'tested_version: "{VERSION}"').replace(
        'key_id: "", public_key: ""',
        f'key_id: "{key["key_id"]}", public_key: "{key["public_key"]}"',
    )
    assert not {"socket", "db"} & doc.keys()
    assert doc["harness"]["claude_code"]["tested_version"] == VERSION


# The last has a letter and a digit beyond ASCII, which the adapter's pattern takes too.
@pytest.mark.parametrize("version", [VERSION, "2.1.358-beta.1+x", "2.1.358-\u00e9\U0001d7d8"])
def test_a_new_config_gets_the_installed_version_and_no_other_change(short_tmp, capsys, version):
    home = short_tmp / "h"
    claude = FakeClaude(version)
    assert DEFAULTS.count(NO_VERSION) == 1
    text = _config_before_the_key(home, claude)
    assert text == DEFAULTS.replace(NO_VERSION, f'tested_version: "{version}"')
    assert _tested_version(home) == version
    assert claude.calls == 1
    out = capsys.readouterr().out.splitlines()
    assert f"config.yaml: created, for Claude Code {version}" in out


def test_without_a_version_the_config_is_the_defaults(short_tmp):
    claude = FakeClaude(RuntimeError("fictitious text"))
    assert _config_before_the_key(short_tmp / "h", claude) == DEFAULTS
    assert claude.calls == 1


@pytest.mark.parametrize("flags", [[], ["--debug"]], ids=["plain", "debug"])
def test_without_a_version_init_goes_on(short_tmp, capsys, flags):
    home = short_tmp / "h"
    assert _init(home, *flags, claude=FakeClaude(RuntimeError("fictitious text"))) == 0
    assert _tested_version(home) == "0.0.0"
    assert _signing(home)["key_id"]
    out, err = capsys.readouterr()
    assert out.splitlines()[-3:] == [CONFIG_WITHOUT_VERSION, "evalwright.db: created", KEY_CREATED]
    assert "fictitious text" not in out
    assert err == ""


def test_a_config_of_the_users_own_keeps_its_version(short_tmp):
    home = short_tmp / "h"
    home.mkdir(mode=0o700)
    (home / "config.yaml").write_text(DEFAULTS, encoding="utf-8")
    claude = FakeClaude()
    assert _config_before_the_key(home, claude) == DEFAULTS
    assert claude.calls == 0


@pytest.mark.parametrize(("printed", "version"), FORMS.values(), ids=FORMS)
def test_by_default_the_version_is_that_of_claude_on_path(
    short_tmp, monkeypatch, capsys, printed, version
):
    calls = []

    def run(argv, **options):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, printed.encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)
    home = short_tmp / "h"
    assert main(["--home", str(home), "init"], platform="linux", tty=_user()) == 0
    assert calls == [["claude", "--version"]]
    assert _tested_version(home) == version
    out = capsys.readouterr().out.splitlines()
    assert f"config.yaml: created, for Claude Code {version}" in out


def test_database_has_the_migrated_schema(short_tmp):
    home = short_tmp / "h"
    assert _init(home) == 0
    with closing(db.connect(short_tmp / "expected.db")) as conn:
        db.migrate(conn)
    assert _schema(home / "evalwright.db") == _schema(short_tmp / "expected.db")
    with closing(sqlite3.connect(home / "evalwright.db")) as conn:
        assert conn.execute("SELECT version FROM schema_version").fetchall() == [(SCHEMA_VERSION,)]


def test_second_run_changes_nothing(short_tmp, capsys):
    home = short_tmp / "h"
    assert _init(home) == 0
    # Old mtimes, so that a rewrite shows however coarse the file system's clock is.
    for path in home.rglob("*"):
        os.utime(path, ns=(10**18, 10**18))
    before = _snapshot(home)
    capsys.readouterr()

    tty, claude = _user(), FakeClaude("9.8.7")
    assert _init(home, tty=tty, claude=claude) == 0
    assert (tty.prompts, claude.calls) == (0, 0)
    assert _snapshot(home) == before
    assert capsys.readouterr().out.splitlines() == [
        *(f"{item}: already there" for item in [str(home), *ITEMS]),
        KEY_KEPT,
    ]


def test_a_later_run_creates_only_what_is_missing(short_tmp, capsys):
    home = short_tmp / "h"
    assert _init(home) == 0
    (home / "logs").rmdir()
    (home / "evalwright.db").write_bytes(b"")  # as an interrupted first run may leave it
    capsys.readouterr()
    assert _init(home) == 0
    created = [x for x in capsys.readouterr().out.splitlines() if "already there" not in x]
    assert created == ["logs/: created", "evalwright.db: created"]


def test_an_edited_config_only_gains_the_key_and_its_db_path_is_used(short_tmp, capsys):
    home = short_tmp / "h"
    home.mkdir(mode=0o700)
    config = home / "config.yaml"
    mine = f"# mine\nbounds: {{ turn_cap: 12 }}\ndb: {short_tmp}/other.db\n"
    config.write_text(mine)
    config.chmod(0o640)

    assert _init(home) == 0
    key = _signing(home)
    assert config.read_text() == (
        f'{mine}signing: {{ key_id: "{key["key_id"]}", public_key: "{key["public_key"]}" }}\n'
    )
    assert _mode(config) == 0o640
    assert _schema(short_tmp / "other.db")
    assert not (home / "evalwright.db").exists()
    lines = capsys.readouterr().out.splitlines()
    assert "config.yaml: already there" in lines
    assert f"{short_tmp}/other.db: created" in lines


def test_an_invalid_config_is_refused_and_kept(short_tmp, capsys):
    home = short_tmp / "h"
    home.mkdir()
    (home / "config.yaml").write_text("scheduler: { wokers: 2 }\n")
    before = _snapshot(home)
    assert _init(home) == 1
    error = _error(capsys)
    assert "scheduler.wokers" in error
    assert str(home) in error
    assert _snapshot(home) == before


def test_a_loose_home_is_tightened(short_tmp, capsys):
    home = short_tmp / "h"
    home.mkdir()
    home.chmod(0o755)
    assert _init(home) == 0
    assert _mode(home) == 0o700
    first = capsys.readouterr().out.splitlines()[0]
    assert first == f"{home}: already there, mode changed from 0755 to 0700"


def test_a_too_long_home_creates_nothing(short_tmp, capsys):
    home = _home_with_socket_bytes(short_tmp, 120)
    assert _init(home) == 1
    error = _error(capsys)
    assert str(home / "evalwright.sock") in error
    assert "120 bytes" in error
    assert f"limit of {LIMIT}" in error
    assert "set socket: in config.yaml to a shorter path" in error
    assert list(short_tmp.iterdir()) == []


def test_a_home_too_long_for_the_file_system_gets_the_same_error(short_tmp, capsys):
    assert _init(short_tmp / ("h" * 300)) == 1
    assert "set socket: in config.yaml to a shorter path" in _error(capsys)


def test_a_too_long_socket_in_config_is_refused(short_tmp, capsys):
    home = short_tmp / "h"
    home.mkdir()
    socket = f"{short_tmp}/{'s' * 120}"
    (home / "config.yaml").write_text(f"socket: {socket}\n")
    before = _snapshot(home)
    assert _init(home) == 1
    assert _error(capsys) == f"evalwright: config: {socket_path_ok(Path(socket), 'linux').hint}\n"
    assert _snapshot(home) == before


def test_a_short_socket_in_config_allows_a_long_home(short_tmp):
    home = _home_with_socket_bytes(short_tmp, 120)
    home.mkdir()
    (home / "config.yaml").write_text(f"socket: {short_tmp}/s.sock\n")
    assert _init(home) == 0


def test_a_home_that_is_a_file_is_one_line(short_tmp, capsys):
    (short_tmp / "h").write_text("")
    assert _init(short_tmp / "h") == 1
    assert str(short_tmp / "h") in _error(capsys)


def _damage(home: Path) -> None:
    home.mkdir()
    (home / "evalwright.db").write_text("not a database, but long enough to be read as one" * 9)


def test_a_broken_database_is_one_line(short_tmp, capsys):
    _damage(short_tmp / "h")
    assert _init(short_tmp / "h") == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1
    assert f"{short_tmp}/h/evalwright.db" in err


def test_a_newer_database_is_one_line(short_tmp, capsys):
    home = short_tmp / "h"
    assert _init(home) == 0
    with closing(sqlite3.connect(home / "evalwright.db")) as conn, conn:
        conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION + 1,))
    capsys.readouterr()
    assert _init(home) == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1
    assert "upgrade evalwright" in err


def test_debug_shows_the_stack_trace(short_tmp, capsys):
    _damage(short_tmp / "h")
    assert _init(short_tmp / "h", "--debug") == 1
    err = capsys.readouterr().err
    assert "Traceback" in err
    assert err.splitlines()[-1].startswith("evalwright: cannot set up the database")


def test_a_line_break_in_the_home_stays_on_one_line(short_tmp, capsys):
    assert _init(short_tmp / "a\nb") == 0
    assert capsys.readouterr().out.splitlines()[0] == f"{short_tmp}/a\\nb: created"


# The signing key


def test_the_key_file_and_the_config_name_the_same_key(short_tmp):
    home = short_tmp / "h"
    assert _init(home) == 0
    path = home / "keys" / "user.key"
    assert _mode(path) == 0o600
    key = _signing(home)
    assert key["key_store"] == "auto"
    assert len(_raw(key["public_key"])) == 32
    assert key["key_id"] == signing.key_id(_raw(key["public_key"]))
    assert key["key_id"] == json.loads(path.read_bytes())["key_id"]


def test_an_existing_key_needs_no_terminal(short_tmp, capsys):
    home = short_tmp / "h"
    assert _init(home) == 0
    before = _snapshot(home)
    capsys.readouterr()
    assert _init(home, tty=FakeTty(interactive=False)) == 0
    assert _snapshot(home) == before
    out, err = capsys.readouterr()
    assert [line for line in out.splitlines() if "kept" in line] == [KEY_KEPT]
    assert err == ""


def test_a_kept_key_that_config_does_not_know_is_reported(short_tmp, capsys):
    home = short_tmp / "h"
    assert _init(home) == 0
    key = (home / "keys" / "user.key").read_bytes()
    (home / "config.yaml").unlink()
    capsys.readouterr()
    assert _init(home, tty=FakeTty(interactive=False)) == 0
    [line] = [line for line in capsys.readouterr().out.splitlines() if "kept" in line]
    assert "config has no signing.public_key: move the key away" in line
    assert (home / "keys" / "user.key").read_bytes() == key


def test_a_new_key_without_a_terminal_exits_5(short_tmp, capsys):
    home = short_tmp / "h"
    tty = CountingTty([PASSPHRASE] * 2, interactive=False)
    assert _init(home, tty=tty) == 5
    assert "terminal" in _assert_no_key(home, capsys)
    assert tty.prompts == 0


def test_a_terminal_that_does_not_open_exits_5(short_tmp, capsys):
    home = short_tmp / "h"
    tty = RaisingTty(OSError(errno.ENXIO, "No such device or address", "/dev/tty"))
    assert _init(home, tty=tty) == 5
    assert "terminal" in _assert_no_key(home, capsys)


@pytest.mark.parametrize(
    "answers", [[PASSPHRASE, "another phrase"] * 3, [""] * 3], ids=["mismatched", "empty"]
)
def test_three_refused_passphrases_exit_1(short_tmp, capsys, answers):
    home = short_tmp / "h"
    tty = CountingTty([*answers, PASSPHRASE, PASSPHRASE])
    assert _init(home, tty=tty) == 1
    assert "no key made" in _assert_no_key(home, capsys)
    assert tty.prompts == len(answers)


@pytest.mark.parametrize(
    ("error", "said"),
    [(KeyboardInterrupt(), "cancelled"), (EOFError(), "no passphrase was given")],
    ids=["Ctrl-C", "Ctrl-D"],
)
def test_leaving_the_prompt_exits_1(short_tmp, capsys, error, said):
    home = short_tmp / "h"
    assert _init(home, tty=RaisingTty(error)) == 1
    assert said in _assert_no_key(home, capsys)


def test_a_key_can_be_made_after_a_failed_run(short_tmp):
    home = short_tmp / "h"
    assert _init(home, tty=RaisingTty(KeyboardInterrupt())) == 1
    assert _init(home) == 0
    assert _signing(home)["key_id"]


def test_no_secret_reaches_the_output_the_logs_or_the_config(short_tmp, capfd, caplog):
    caplog.set_level(logging.DEBUG)
    home = short_tmp / "h"
    assert _init(home) == 0
    document = json.loads((home / "keys" / "user.key").read_bytes())
    salt, nonce, ct = (base64.b64decode(document[name]) for name in ("salt", "nonce", "ct"))
    cipher = AESGCM(
        hashlib.scrypt(PASSPHRASE.encode(), salt=salt, n=2**15, r=8, p=1, dklen=32, maxmem=2**26)
    )
    private = cipher.decrypt(nonce, ct, None)
    logged = [f"{record.getMessage()} {vars(record)!r}" for record in caplog.records]
    config = (home / "config.yaml").read_text(encoding="utf-8")
    seen = "\n".join([*capfd.readouterr(), caplog.text, *logged, config]).encode()
    encoded = base64.b64encode(private).rstrip(b"=")
    for secret in (PASSPHRASE.encode(), private, private.hex().encode(), encoded):
        assert secret not in seen


# The key in a config the user wrote


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "signing: {{ key_id: {id}, public_key: {key} }}\n"),
        ("notes: {}  # x", "notes: {}  # x\nsigning: {{ key_id: {id}, public_key: {key} }}\n"),
        (
            "signing: { key_store: auto } # x\nversion: 1\n",
            "signing: { key_id: {id}, public_key: {key}, key_store: auto } # x\nversion: 1\n",
        ),
        (
            "# \u00e9\r\nsigning:\r\n  # x\r\n  public_key: ''  # y\r\nversion: 1\r\n",
            "# \u00e9\r\nsigning:\r\n  # x\r\n  key_id: {id}\n"
            "  public_key: {key}  # y\r\nversion: 1\r\n",
        ),
        (
            "signing:\n  public_key: ed25519:old\n  key_id: old\n",
            "signing:\n  public_key: {key}\n  key_id: {id}\n",
        ),
    ],
    ids=["empty", "no signing", "flow", "block", "an older key"],
)
def test_the_key_goes_into_any_usual_layout(short_tmp, text, expected):
    config = short_tmp / "config.yaml"
    config.write_bytes(text.encode())
    assert _init(short_tmp) == 0
    key = _signing(short_tmp)
    assert key["key_id"] == signing.key_id(_raw(key["public_key"]))
    expected = expected.replace("{{", "{").replace("}}", "}")
    for name, value in (("{id}", key["key_id"]), ("{key}", key["public_key"])):
        expected = expected.replace(name, f'"{value}"')
    assert config.read_bytes().decode() == expected


@pytest.mark.parametrize(
    "content",
    [b"{ version: 1 }\n", "version: 1\n".encode("utf-16")],
    ids=["one flow mapping", "UTF-16"],
)
def test_a_config_that_cannot_take_the_key_is_refused_before_asking(short_tmp, capsys, content):
    config = short_tmp / "config.yaml"
    config.write_bytes(content)
    tty = _user()
    assert _init(short_tmp, tty=tty) == 1
    assert f"cannot add the signing key to {config}" in _assert_no_key(short_tmp, capsys)
    assert tty.prompts == 0
    assert config.read_bytes() == content


def test_a_config_that_cannot_be_written_leaves_no_key(short_tmp, capsys, monkeypatch):
    home = short_tmp / "h"

    def refuse(source, target):
        raise PermissionError(errno.EACCES, "Permission denied", str(target))

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", refuse)
        assert _init(home) == 1
    assert f"{home}/config.yaml: Permission denied" in _assert_no_key(home, capsys)
    assert not [p.name for p in home.iterdir() if p.name.startswith(".")]


def test_a_symlinked_config_stays_a_symlink(short_tmp):
    home = short_tmp / "h"
    home.mkdir()
    (short_tmp / "mine.yaml").write_text("version: 1\n")
    (home / "config.yaml").symlink_to(short_tmp / "mine.yaml")
    assert _init(home) == 0
    assert (home / "config.yaml").is_symlink()
    assert _signing(home)["key_id"] in (short_tmp / "mine.yaml").read_text()


@pytest.mark.parametrize("command", ["init", "version"])
def test_global_flags_parse_alike_before_and_after_the_command(command):
    flags = ["--home", "/x/h", "--debug", "--json"]
    before = build_parser().parse_args([*flags, command])
    after = build_parser().parse_args([command, *flags])
    split = build_parser().parse_args(["--home", "/x/h", "--json", command, "--debug"])
    assert before == after == split
    assert (before.home, before.debug, before.json) == (Path("/x/h"), True, True)


@pytest.mark.parametrize("command", ["init", "version"])
def test_global_flags_not_given(command):
    args = build_parser().parse_args([command])
    assert (args.home, args.debug, args.json) == (None, False, False)


def test_version_json_with_every_flag_around_it(capsys):
    assert main(["--json", "version", "--home", "/x/h", "--debug"]) == 0
    assert json.loads(capsys.readouterr().out)["schema_version"] == SCHEMA_VERSION


@pytest.mark.parametrize("after", [False, True], ids=["before", "after"])
def test_home_before_or_after_the_command(short_tmp, monkeypatch, after):
    monkeypatch.setenv("HOME", str(short_tmp / "user"))
    flag = ["--home", str(short_tmp / "h")]
    assert _main(*(["init", *flag] if after else [*flag, "init"])) == 0
    assert [p.name for p in short_tmp.iterdir()] == ["h"]
    assert (short_tmp / "h" / "keys" / "user.key").is_file()
    assert _signing(short_tmp / "h")["key_id"]


def test_without_home_the_default_is_in_the_user_home(short_tmp, monkeypatch):
    monkeypatch.setenv("HOME", str(short_tmp))
    assert _main("init") == 0
    assert [p.name for p in short_tmp.iterdir()] == ["evalwright"]
    assert (short_tmp / "evalwright" / "config.yaml").is_file()


def test_a_relative_home_is_made_absolute(short_tmp, monkeypatch):
    monkeypatch.chdir(short_tmp)
    assert build_parser().parse_args(["--home", "h", "init"]).home == short_tmp.resolve() / "h"


def test_an_empty_home_is_a_usage_error(short_tmp, monkeypatch, capsys):
    monkeypatch.chdir(short_tmp)  # what an empty path would otherwise mean
    with pytest.raises(SystemExit) as exc:
        main(["--home", "", "init"])
    assert exc.value.code == 2
    assert list(short_tmp.iterdir()) == []


# The home that EVALWRIGHT_HOME names

WRONG_HOMES = ["", "rel/home", "./x", "~nobody-here/x"]
WRONG_HOME_LINE = (
    "evalwright: EVALWRIGHT_HOME is empty or not an absolute path: correct or unset it\n"
)


@pytest.fixture
def user_home(short_tmp, monkeypatch):
    """An empty folder that is the user's home and the current folder."""
    folder = short_tmp / "user"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.chdir(folder)
    return folder


@pytest.mark.parametrize("command", ["status", "init", "doctor"])
@pytest.mark.parametrize(
    ("variable", "flag", "expected"),
    [
        ("{tmp}/v", None, "v"),
        (None, "{tmp}/f", "f"),
        ("{tmp}/v", "{tmp}/f", "f"),
        (None, None, "user/evalwright"),
        ("~/.evalwright", None, "user/.evalwright"),
        *((wrong, "{tmp}/f", "f") for wrong in WRONG_HOMES),
    ],
    ids=["variable", "flag", "both", "neither", "tilde", *(f"flag, {x!r}" for x in WRONG_HOMES)],
)
def test_the_flag_comes_before_the_variable_and_that_before_the_default(
    short_tmp, user_home, monkeypatch, capsys, command, variable, flag, expected
):
    home = short_tmp / expected
    if variable is not None:
        monkeypatch.setenv("EVALWRIGHT_HOME", variable.format(tmp=short_tmp))
    flags = [] if flag is None else ["--home", flag.format(tmp=short_tmp)]
    if command == "status":
        assert _main(*flags, "status") == 3
        assert f"no daemon is running on {home}/evalwright.sock: " in _error(capsys)
        assert [*short_tmp.rglob("*")] == [user_home]
    elif command == "init":
        assert _main(*flags, "init") == 0
        assert [*short_tmp.rglob("config.yaml")] == [home / "config.yaml"]
        assert capsys.readouterr().out.splitlines()[0] == f"{home}: created"
    else:
        home.mkdir(mode=0o700)  # the only home there is, so the check fails for any other
        assert _main(*flags, "doctor", "--only", "home_mode") == 0
        assert capsys.readouterr() == ("PASS home_mode\n", "")


@pytest.mark.parametrize("value", WRONG_HOMES)
@pytest.mark.parametrize(
    "argv", [["status"], ["init"], ["doctor"], ["daemon", "--foreground"]], ids=lambda x: x[0]
)
def test_a_wrong_value_of_the_variable_is_a_usage_error(
    short_tmp, user_home, monkeypatch, capsys, argv, value
):
    monkeypatch.setenv("EVALWRIGHT_HOME", value)
    tty, claude = _user(), FakeClaude()
    assert _main(*argv, tty=tty, claude=claude) == 2
    assert capsys.readouterr() == ("", WRONG_HOME_LINE)
    assert (tty.prompts, claude.calls) == (0, 0)
    assert [*short_tmp.rglob("*")] == [user_home]


@pytest.mark.parametrize("argv", [["--help"], ["status", "--help"]], ids=["top", "command"])
@pytest.mark.parametrize("value", [*WRONG_HOMES, "/x/h"])
def test_help_works_with_any_value_and_names_the_variable(monkeypatch, capsys, argv, value):
    monkeypatch.setenv("EVALWRIGHT_HOME", value)
    monkeypatch.setenv("COLUMNS", "200")  # so that no text is wrapped
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 0
    out, err = capsys.readouterr()
    assert "the evalwright home folder (default: EVALWRIGHT_HOME, or else ~/evalwright)\n" in out
    assert err == ""
