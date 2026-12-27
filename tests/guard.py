"""Test guard (BT-18): no test reaches a model, a source host, the network or a keychain.

Tests use fakes and recorded runs. Spawning a guarded program or opening an internet socket
fails the test, unless the test is marked ``live`` (run by hand, never in CI). Unix sockets
stay allowed: the daemon's API is one. ``conftest.py`` installs ``no_live_calls`` for every
test.
"""

import os
import shlex
import socket
import subprocess
from collections.abc import Iterator

import pytest

GUARDED_PROGRAMS = frozenset({"claude", "gh", "glab", "security", "secret-tool"})
_INET_FAMILIES = (socket.AF_INET, socket.AF_INET6)


class GuardError(AssertionError):
    """A test tried something only a ``live`` test may do."""


def guarded_program(command: object, shell: bool = False) -> str | None:
    """The guarded program a command would start, or None.

    ``command`` is what subprocess or os would get: a sequence of arguments, a path, or with
    ``shell`` a command line, whose words are each checked.
    """
    if isinstance(command, (str, bytes, os.PathLike)):
        text = os.fsdecode(command)
        words = shlex.split(text, posix=True) if shell else [text]
    else:
        args = list(command)
        words = [os.fsdecode(args[0])] if args else []
    for word in words:
        name = os.path.basename(word)
        if name in GUARDED_PROGRAMS:
            return name
    return None


def _refuse_program(name: str) -> None:
    raise GuardError(f"test tried to start {name!r}: mark it `live` or use a fake")


def no_live_calls(request: pytest.FixtureRequest) -> Iterator[None]:
    if request.node.get_closest_marker("live"):
        yield
        return

    mp = pytest.MonkeyPatch()
    real_popen_init = subprocess.Popen.__init__
    real_system = os.system
    real_spawn = os.posix_spawn
    real_spawnp = os.posix_spawnp
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def popen_init(self, args, *rest, **kwargs):
        name = guarded_program(args, shell=kwargs.get("shell", False))
        if name:
            _refuse_program(name)
        return real_popen_init(self, args, *rest, **kwargs)

    def system(command):
        name = guarded_program(command, shell=True)
        if name:
            _refuse_program(name)
        return real_system(command)

    def spawn(path, argv, *rest, **kwargs):
        name = guarded_program(path) or guarded_program(argv)
        if name:
            _refuse_program(name)
        return real_spawn(path, argv, *rest, **kwargs)

    def spawnp(path, argv, *rest, **kwargs):
        name = guarded_program(path) or guarded_program(argv)
        if name:
            _refuse_program(name)
        return real_spawnp(path, argv, *rest, **kwargs)

    def connect(self, address):
        if self.family in _INET_FAMILIES:
            raise GuardError(f"test opened a network connection to {address!r}: mark it `live`")
        return real_connect(self, address)

    def connect_ex(self, address):
        if self.family in _INET_FAMILIES:
            raise GuardError(f"test opened a network connection to {address!r}: mark it `live`")
        return real_connect_ex(self, address)

    mp.setattr(subprocess.Popen, "__init__", popen_init)
    mp.setattr(os, "system", system)
    mp.setattr(os, "posix_spawn", spawn)
    mp.setattr(os, "posix_spawnp", spawnp)
    mp.setattr(socket.socket, "connect", connect)
    mp.setattr(socket.socket, "connect_ex", connect_ex)
    try:
        yield
    finally:
        mp.undo()
