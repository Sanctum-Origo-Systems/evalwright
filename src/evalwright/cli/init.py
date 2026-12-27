"""``evalwright init``: set up the home folder (SPEC.md#home-folder), changing nothing twice."""

import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing
from importlib.resources import files
from pathlib import Path

from evalwright.config.load import Config, load, socket_path_ok
from evalwright.config.schema import ConfigError
from evalwright.store import db

HOME_MODE = 0o700
FOLDERS = ("tasks", "evidence", "cache", "logs", "selftest", "evals", "reset-exports")

_CREATED = "created"
_THERE = "already there"


class InitError(Exception):
    """``init`` can't go on. The message says what failed, then how to fix it."""


def init_home(home: Path, platform: str) -> Iterator[str]:
    """Create what is missing in ``home``, an absolute path, and yield a report line per item.

    The config and the socket path are checked first, so a refusal by either changes nothing on
    disk. ``platform`` is a ``sys.platform`` value.
    """
    if not os.path.exists(home):
        # With no config yet, the socket is the default one. Checked before load, which gets a
        # raw OSError from a home so long that the system can't look inside it.
        _check_socket(Config(home=home, data={}), platform)
    try:
        config = load(home)
    except ConfigError as error:
        raise InitError(
            f"{error}: fix config.yaml or config.local.yaml in {home}, then run init again"
        ) from error
    _check_socket(config, platform)

    yield f"{home}: {_make_home(home)}"
    for name in FOLDERS:
        yield f"{name}/: {_make_folder(home / name)}"
    yield f"config.yaml: {_write_config(home / 'config.yaml')}"
    path = config.db_path()
    shown = path.relative_to(home) if path.is_relative_to(home) else path
    yield f"{shown}: {_make_database(path)}"


def _check_socket(config: Config, platform: str) -> None:
    check = socket_path_ok(config.socket_path(), platform)
    if not check.ok:
        raise InitError(f"config: {check.hint}")


def _make_home(home: Path) -> str:
    if not home.is_dir():
        home.mkdir(mode=HOME_MODE, parents=True)
        return _CREATED
    mode = stat.S_IMODE(home.stat().st_mode)
    if not mode & (stat.S_IRWXG | stat.S_IRWXO):
        return _THERE
    home.chmod(HOME_MODE)
    return f"{_THERE}, mode changed from {mode:04o} to {HOME_MODE:04o}"


def _make_folder(path: Path) -> str:
    if path.is_dir():
        return _THERE
    path.mkdir()
    return _CREATED


def _write_config(path: Path) -> str:
    if path.exists():
        return _THERE
    defaults = (files("evalwright.config") / "defaults.yaml").read_bytes()
    with path.open("xb") as file:  # x: never overwrites, even a file made since the check
        file.write(defaults)
    return _CREATED


def _make_database(path: Path) -> str:
    try:
        with closing(db.connect(path)) as conn:
            # SQLite's own counter of schema changes: 0 until the first table is made.
            [is_set_up] = conn.execute("PRAGMA schema_version").fetchone()
            db.migrate(conn)
    except sqlite3.Error as error:
        raise InitError(
            f"cannot set up the database {path}: {error}: check that file and its folder"
        ) from error
    return _THERE if is_set_up else _CREATED
