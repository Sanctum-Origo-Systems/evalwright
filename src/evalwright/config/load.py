"""Load the layered config (SPEC.md#config), and check that a socket path fits the platform."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from types import MappingProxyType

import yaml

from evalwright.config.schema import ConfigError, validate
from evalwright.core.types import Check

# The longest Unix socket path in bytes, by ``sys.platform``, without the terminating NUL.
_SOCKET_PATH_LIMITS = {"darwin": 103, "linux": 107}


@dataclass(frozen=True)
class Config:
    """The merged config of one home folder, read-only at every level."""

    home: Path
    # The merged document, with lists as tuples. Not in the repr: an endpoint's env may be private.
    data: Mapping[str, object] = field(repr=False)

    def socket_path(self) -> Path:
        return Path(self.data.get("socket", self.home / "evalwright.sock"))

    def db_path(self) -> Path:
        return Path(self.data.get("db", self.home / "evalwright.db"))


def _read(path: Path) -> dict:
    """The mapping in a config file, which is empty if the file is missing or has no content."""
    try:
        text = path.read_bytes()
    except FileNotFoundError:
        return {}
    try:
        layer = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError) as error:  # ValueError: a date such as 2026-13-01
        mark = getattr(error, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark else ""
        # `from None`: the parser's own message quotes the file, which may be private.
        raise ConfigError(f"config: {path.name} is not valid YAML{where}") from None
    if layer is None:
        return {}
    if not isinstance(layer, dict):
        raise ConfigError(f"config: {path.name} must be a mapping")
    return layer


def _merge(base: dict, override: dict) -> dict:
    """``base`` with ``override`` on top: mappings merge key by key, anything else is replaced."""
    merged = dict(base)
    for key, value in override.items():
        below = merged.get(key)
        both = isinstance(below, dict) and isinstance(value, dict)
        merged[key] = _merge(below, value) if both else value
    return merged


def _read_only(value: object) -> object:
    if isinstance(value, dict):
        return MappingProxyType({key: _read_only(element) for key, element in value.items()})
    if isinstance(value, list):
        return tuple(_read_only(element) for element in value)
    return value


def load(home: Path) -> Config:
    """Merge the built-in defaults, ``config.yaml`` and ``config.local.yaml``; the last one wins.

    Raises ``ConfigError`` if a file isn't a YAML mapping or the merged document breaks the schema.
    """
    defaults = files("evalwright.config") / "defaults.yaml"
    doc = yaml.safe_load(defaults.read_text(encoding="utf-8"))
    for name in ("config.yaml", "config.local.yaml"):
        doc = _merge(doc, _read(home / name))
    validate(doc)
    return Config(home=home, data=_read_only(doc))


def socket_path_ok(path: Path, platform: str) -> Check:
    """Whether a Unix socket path fits ``platform``, a ``sys.platform`` value. Binds nothing."""
    limit = _SOCKET_PATH_LIMITS[platform]
    # surrogateescape: a file name that isn't UTF-8 counts as the bytes it has on disk.
    length = len(str(path).encode("utf-8", "surrogateescape"))
    if length <= limit:
        return Check(True, "socket_path", "")
    return Check(
        False,
        "socket_path",
        f"{path} is {length} bytes, over the limit of {limit}: "
        "set socket: in config.yaml to a shorter path",
    )
