"""``evalwright init`` and the global flags (FR-2). Every home is a ``short_tmp`` folder."""

import json
import os
import sqlite3
import stat
import sys
from contextlib import closing
from importlib.resources import files
from pathlib import Path

import pytest
import yaml

from evalwright import SCHEMA_VERSION
from evalwright.cli.main import build_parser, main
from evalwright.config.load import socket_path_ok
from evalwright.config.schema import validate
from evalwright.store import db

FOLDERS = ["tasks", "evidence", "cache", "logs", "selftest", "evals", "reset-exports"]
ITEMS = [*(f"{name}/" for name in FOLDERS), "config.yaml", "evalwright.db"]
DEFAULTS = (files("evalwright.config") / "defaults.yaml").read_text(encoding="utf-8")
LIMIT = {"darwin": 103, "linux": 107}[sys.platform]


def _init(home: Path, *flags: str) -> int:
    return main(["--home", str(home), *flags, "init"])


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
    assert sorted(p.name for p in home.iterdir()) == sorted(item.rstrip("/") for item in ITEMS)
    assert capsys.readouterr().out.splitlines() == [
        f"{item}: created" for item in [str(home), *ITEMS]
    ]


def test_written_config_is_the_valid_defaults(short_tmp):
    home = short_tmp / "h"
    assert _init(home) == 0
    doc = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    validate(doc)
    assert doc == yaml.safe_load(DEFAULTS)
    assert not {"socket", "db"} & doc.keys()
    assert doc["harness"]["claude_code"]["tested_version"] == "0.0.0"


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

    assert _init(home) == 0
    assert _snapshot(home) == before
    assert capsys.readouterr().out.splitlines() == [
        f"{item}: already there" for item in [str(home), *ITEMS]
    ]


def test_a_later_run_creates_only_what_is_missing(short_tmp, capsys):
    home = short_tmp / "h"
    assert _init(home) == 0
    (home / "logs").rmdir()
    (home / "evalwright.db").write_bytes(b"")  # as an interrupted first run may leave it
    capsys.readouterr()
    assert _init(home) == 0
    created = [x for x in capsys.readouterr().out.splitlines() if not x.endswith("already there")]
    assert created == ["logs/: created", "evalwright.db: created"]


def test_an_edited_config_is_kept_and_its_db_path_used(short_tmp, capsys):
    home = short_tmp / "h"
    home.mkdir(mode=0o700)
    config = home / "config.yaml"
    config.write_text(f"# mine\nbounds: {{ turn_cap: 12 }}\ndb: {short_tmp}/other.db\n")
    os.utime(config, ns=(10**18, 10**18))
    before = _snapshot(home)["config.yaml"]

    assert _init(home) == 0
    assert _snapshot(home)["config.yaml"] == before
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
    assert _error(capsys) == (
        f"evalwright: config: {socket_path_ok(Path(socket), sys.platform).hint}\n"
    )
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


@pytest.mark.parametrize("command", ["init", "version"])
def test_global_flags_parse_alike_before_and_after_the_command(command):
    flags = ["--home", "/x/h", "--debug", "--json"]
    before = build_parser().parse_args([*flags, command])
    after = build_parser().parse_args([command, *flags])
    split = build_parser().parse_args(["--home", "/x/h", "--json", command, "--debug"])
    assert before == after == split
    assert (before.home, before.debug, before.json) == (Path("/x/h"), True, True)


@pytest.mark.parametrize("command", ["init", "version"])
def test_global_flags_not_given(command, short_tmp, monkeypatch):
    monkeypatch.setenv("HOME", str(short_tmp))
    args = build_parser().parse_args([command])
    assert (args.home, args.debug, args.json) == (short_tmp / "evalwright", False, False)


def test_version_json_with_every_flag_around_it(capsys):
    assert main(["--json", "version", "--home", "/x/h", "--debug"]) == 0
    assert json.loads(capsys.readouterr().out)["schema_version"] == SCHEMA_VERSION


def test_home_after_the_command(short_tmp):
    assert main(["init", "--home", str(short_tmp / "h")]) == 0
    assert (short_tmp / "h" / "config.yaml").is_file()


def test_without_home_the_default_is_in_the_user_home(short_tmp, monkeypatch):
    monkeypatch.setenv("HOME", str(short_tmp))
    assert main(["init"]) == 0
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
