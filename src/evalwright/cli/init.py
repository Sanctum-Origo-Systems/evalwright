"""``evalwright init``: set up the home folder (SPEC.md#home-folder), changing nothing twice."""

import base64
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing
from importlib.resources import files
from pathlib import Path

import yaml

from evalwright.config.load import Config, load, socket_path_ok
from evalwright.config.schema import ConfigError
from evalwright.security import signing
from evalwright.security.keystore import KeyStore
from evalwright.security.keystore_linux import KEY_FILE, LinuxFileKeyStore
from evalwright.security.keystore_macos import SERVICE, MacKeychainKeyStore
from evalwright.security.tty import Tty
from evalwright.store import db

HOME_MODE = 0o700
FOLDERS = ("tasks", "evidence", "cache", "logs", "selftest", "evals", "reset-exports")

_CREATED = "created"
_THERE = "already there"
_NO_VERSION = b'tested_version: "0.0.0"'  # as defaults.yaml has it


class InitError(Exception):
    """``init`` can't go on. The message says what failed, then how to fix it."""


def init_home(
    home: Path, platform: str, tty: Tty, harness_version: Callable[[], str]
) -> Iterator[str]:
    """Create what is missing in ``home``, an absolute path, and yield a report line per item.

    The config and the socket path are checked first, so a refusal by either changes nothing on
    disk. The signing key comes last, so if it can't be made the rest is still set up.
    ``platform`` is a ``sys.platform`` value. A new key needs an interactive ``tty``: on Linux
    its passphrase is read from there. ``harness_version`` returns the installed version of Claude
    Code, or raises ``RuntimeError``. It's called once, and only for a new ``config.yaml``.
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
    yield f"config.yaml: {_write_config(home / 'config.yaml', harness_version)}"
    path = config.db_path()
    shown = path.relative_to(home) if path.is_relative_to(home) else path
    yield f"{shown}: {_make_database(path)}"
    name, store, discard = _key_store(config, platform, tty)
    yield f"{name}: {_make_key(config, store, discard)}"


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


def _write_config(path: Path, harness_version: Callable[[], str]) -> str:
    """Write the defaults to ``path``, with the version if there is one, unless it exists."""
    if path.exists():
        return _THERE
    text = (files("evalwright.config") / "defaults.yaml").read_bytes()
    try:
        version = harness_version()
    except RuntimeError:
        report = (
            f"{_CREATED}, without a Claude Code version: install it, "
            "then set harness.claude_code.tested_version"
        )
    else:
        value = json.dumps(version, ensure_ascii=False)  # a JSON string is YAML
        text = text.replace(_NO_VERSION, f"tested_version: {value}".encode())
        report = f"{_CREATED}, for Claude Code {version}"
    with path.open("xb") as file:  # x: never overwrites, even a file made since the check
        file.write(text)
    return report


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


def _key_store(config: Config, platform: str, tty: Tty) -> tuple[str, KeyStore, Callable[[], None]]:
    """What the report calls the platform's key, its store, and what removes a key just made."""
    if platform == "darwin":
        keychain = MacKeychainKeyStore(config.data["signing"]["key_id"], tty)
        return f"keychain item {SERVICE}", keychain, keychain.delete
    return KEY_FILE, LinuxFileKeyStore(config.home, tty), (config.home / KEY_FILE).unlink


def _make_key(config: Config, store: KeyStore, discard: Callable[[], None]) -> str:
    """Make the signing key and put its public half in ``config.yaml``: both or neither."""
    if store.exists():
        if config.data["signing"]["public_key"]:
            return f"{_THERE}, kept"
        # Getting the public key back takes the passphrase, which a later run never asks for.
        return (
            f"{_THERE}, kept, but config has no signing.public_key: "
            "move the key away and run init again to make a new one"
        )
    path = config.home / "config.yaml"
    _with_key(path, "", "")  # a file that can't take the key is refused before the prompt
    public_key = store.create()
    try:
        raw = base64.b64decode(public_key.removeprefix("ed25519:"), validate=True)
        _replace(path, _with_key(path, signing.key_id(raw), public_key))
    except BaseException:
        discard()  # made just now and never used; a key file would block a retry
        raise
    return f"{_CREATED}, public key written to config.yaml"


def _with_key(path: Path, key_id: str, public_key: str) -> str:
    """The text of the config file at ``path`` with the key in ``signing``, the rest untouched.

    PyYAML can't write a file back with its comments and layout. So this edits the text, then
    checks that the result reads as intended.
    """
    values = {"key_id": key_id, "public_key": public_key}
    try:
        text = path.read_bytes().decode("utf-8")
        before = yaml.safe_load(text) or {}
        edited = _edit_signing(text, values)
        done = yaml.safe_load(edited) == before | {"signing": before.get("signing", {}) | values}
    except (yaml.YAMLError, ValueError):  # ValueError: not UTF-8
        done = False
    if not done:
        raise InitError(
            f"cannot add the signing key to {path}: write it as UTF-8 with one top-level key "
            "per line and no signing key, then run init again"
        )
    return edited


def _edit_signing(text: str, values: dict[str, str]) -> str:
    """``text`` with ``values`` in its ``signing`` mapping. Only right for the usual layouts."""
    items = {key: json.dumps(value) for key, value in values.items()}  # a JSON string is YAML
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    top = {key.value: value for key, value in root.value} if root else {}
    if "signing" not in top:
        gap = "" if not text or text.endswith("\n") else "\n"
        flow = ", ".join(f"{key}: {value}" for key, value in items.items())
        return f"{text}{gap}signing: {{ {flow} }}\n"
    node = top["signing"]
    present = {key.value: value for key, value in node.value}
    edits = []  # (start, end, new text)
    for key, value in items.items():
        if key in present:
            edits.append((present[key].start_mark.index, present[key].end_mark.index, value))
        elif node.flow_style:
            inside = node.start_mark.index + 1
            edits.append((inside, inside, f" {key}: {value},"))
        else:
            first = node.value[0][0].start_mark
            edits.append((first.index, first.index, f"{key}: {value}\n{' ' * first.column}"))
    for start, end, new in sorted(edits, reverse=True):  # from the end, so no position shifts
        text = text[:start] + new + text[end:]
    return text


def _replace(path: Path, text: str) -> None:
    """Replace a file's text in one step, so a failure leaves the old text whole."""
    target = Path(os.path.realpath(path))  # a symlink stays one
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with open(fd, "w", encoding="utf-8", newline="") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        shutil.copymode(target, name)
        os.replace(name, target)
    except BaseException:
        os.unlink(name)
        raise
