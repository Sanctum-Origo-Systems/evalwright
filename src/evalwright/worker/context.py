"""The bytes the daemon gives a new worker on stdin: its attempt's context and the socket path.

They hold the runner token, so they must never be logged, and no error raised here quotes them.
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import fields
from pathlib import Path

from evalwright.adapters.base import RunSpec
from evalwright.worker.runner import AttemptContext


def write_context(ctx: AttemptContext, socket_path: Path) -> bytes:
    """The bytes that ``read_context`` reads. The evalwright home is in them as ``ctx.home``."""
    return json.dumps({"attempt": ctx, "socket_path": socket_path}, default=_plain).encode()


def read_context(data: bytes) -> tuple[AttemptContext, Path]:
    """The attempt's context and the socket path, equal to what ``write_context`` was given.

    Raises ``ValueError`` if ``data`` is cut off, isn't JSON, or has a missing, unknown or wrongly
    typed field. The message names the field and holds nothing from ``data``.
    """
    top = _object("the worker's input", _parse(data), ("attempt", "socket_path"))
    ctx = _build(AttemptContext, "attempt", top["attempt"])
    return ctx, _path("socket_path", top["socket_path"])


def _plain(value: object) -> object:
    """What JSON has no type for, as something it has."""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, AttemptContext | RunSpec):
        return {field.name: getattr(value, field.name) for field in fields(value)}
    if isinstance(value, Mapping):  # one that isn't a dict
        return dict(value)
    raise TypeError(f"a {type(value).__name__} can't be sent to the worker")


def _parse(data: bytes) -> object:
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):  # RecursionError: nested too deeply
        pass
    # Raised out here: the original error holds all of the data, and `from None` only hides it.
    raise ValueError("the worker's input is not valid JSON")


def _build[T](cls: type[T], name: str, value: object) -> T:
    """An instance of a dataclass, with every field checked by its declared type."""
    types = {field.name: field.type for field in fields(cls)}
    sent = _object(name, value, tuple(types))
    return cls(**{key: _READERS[types[key]](f"{name}.{key}", sent[key]) for key in types})


# Each of these returns the value of a field with its original type, and otherwise raises.


def _invalid(name: str, expected: str) -> ValueError:
    return ValueError(f"{name} is not {expected}")


def _object(name: str, value: object, keys: tuple[str, ...]) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _invalid(name, "an object")
    for key in keys:
        if key not in value:
            raise ValueError(f"{name} has no {key}")
    if len(value) > len(keys):
        raise ValueError(f"{name} has an unknown field")  # not named: it's text from the input
    return value


def _string(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise _invalid(name, "a string")
    return value


def _path(name: str, value: object) -> Path:
    return Path(_string(name, value))


def _optional_path(name: str, value: object) -> Path | None:
    return None if value is None else _path(name, value)


def _integer(name: str, value: object) -> int:
    if type(value) is not int:  # not isinstance(): in Python True is an int
        raise _invalid(name, "an integer")
    return value


def _boolean(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise _invalid(name, "a boolean")
    return value


def _strings(name: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise _invalid(name, "a list of strings")
    return tuple(value)


def _string_map(name: str, value: object) -> dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(item, str) for item in value.values()):
        raise _invalid(name, "an object of strings")
    return value


def _run_spec(name: str, value: object) -> RunSpec:
    return _build(RunSpec, name, value)


# By the type a field is declared with in ``AttemptContext`` or ``RunSpec``.
_READERS: dict[object, Callable[[str, object], object]] = {
    str: _string,
    Path: _path,
    Path | None: _optional_path,
    int: _integer,
    bool: _boolean,
    tuple[str, ...]: _strings,
    Mapping[str, str]: _string_map,
    RunSpec: _run_spec,
}
