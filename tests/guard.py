"""Test guard (BT-18): no test reaches a model, a source host, the network or a keychain.

Tests use fakes and recorded runs. Spawning a guarded program or opening an internet socket
fails the test, unless the test is marked ``live`` (run by hand, never in CI). Unix sockets
stay allowed: the daemon's API is one. ``conftest.py`` installs ``no_live_calls`` for every
test.
"""

import os
import re
import socket
import subprocess
from collections.abc import Iterator

import pytest

GUARDED_PROGRAMS = frozenset({"claude", "gh", "glab", "security", "secret-tool"})
_INET_FAMILIES = (socket.AF_INET, socket.AF_INET6)
# Programs that run another program given after their own options.
_WRAPPERS = frozenset(
    {
        "env",
        "time",
        "nice",
        "nohup",
        "timeout",
        "stdbuf",
        "xargs",
        "sudo",
        "doas",
        "exec",
        "command",
        "caffeinate",
    }
)
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
_SHELL_SPLIT = re.compile(r"[\s;&|()<>`$'\"\\{}]+")


class GuardError(AssertionError):
    """A test tried something only a ``live`` test may do."""


def _name(word: object) -> str:
    return os.path.basename(os.fsdecode(word))


def _shell_words(line: str) -> list[str]:
    """Every word of a shell line, split at blanks and shell operators.

    Deliberately coarse: any word that names a guarded program counts, wherever it sits.
    """
    return [word for word in _SHELL_SPLIT.split(line) if word]


def _argv_programs(args: list[str]) -> list[str]:
    """The program names an argument vector would start, through wrappers and ``sh -c``."""
    names: list[str] = []
    while args:
        name = _name(args[0])
        names.append(name)
        rest = args[1:]
        if name in _SHELLS:
            for i, arg in enumerate(rest):
                if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
                    if i + 1 < len(rest):
                        names.extend(_name(w) for w in _shell_words(rest[i + 1]))
                    break
            return names
        if name not in _WRAPPERS:
            return names
        # Skip the wrapper's options, NAME=value assignments and numbers to find what it runs.
        while rest and (rest[0].startswith("-") or "=" in rest[0] or rest[0].isdigit()):
            rest = rest[1:]
        args = rest
    return names


def guarded_program(command: object, shell: bool = False, executable: object = None) -> str | None:
    """The guarded program a command would start, or None.

    ``command`` is what subprocess or os would get: a sequence of arguments, a path, or with
    ``shell`` a command line, whose words are each checked. ``executable`` is Popen's
    keyword of that name. A shell started with ``-c``, and a wrapper such as ``env`` or
    ``time``, are looked through.
    """
    names: list[str] = []
    if executable is not None:
        names.append(_name(executable))
    if isinstance(command, (str, bytes, os.PathLike)):
        text = os.fsdecode(command)
        if shell:
            names.extend(_name(w) for w in _shell_words(text))
        else:
            names.append(_name(text))
    else:
        names.extend(_argv_programs([os.fsdecode(a) for a in command]))
    for name in names:
        if name in GUARDED_PROGRAMS:
            return name
    return None


def _refuse_program(name: str) -> None:
    raise GuardError(f"test tried to start {name!r}: mark it `live` or use a fake")


# os functions that replace or start a process from (path or file, argv, ...). The ``l``
# variants (execl, spawnlp, ...) call these, so patching these covers them too.
_OS_LAUNCHERS = ("execv", "execve", "execvp", "execvpe", "spawnv", "spawnve", "spawnvp", "spawnvpe")


def _guarded_launcher(real):
    is_spawn = real.__name__.startswith("spawn")

    def launcher(*args, **kwargs):
        # spawn* take a mode first: (mode, file, args, ...). exec* take (file, args, ...).
        file, argv = (args[1], args[2]) if is_spawn else (args[0], args[1])
        name = guarded_program(file) or guarded_program(argv)
        if name:
            _refuse_program(name)
        return real(*args, **kwargs)

    return launcher


def no_live_calls(request: pytest.FixtureRequest) -> Iterator[None]:
    if request.node.get_closest_marker("live"):
        yield
        return

    mp = pytest.MonkeyPatch()
    real_popen_init = subprocess.Popen.__init__
    real_system = os.system
    real_spawn = os.posix_spawn
    real_spawnp = os.posix_spawnp
    real_os = {name: getattr(os, name) for name in _OS_LAUNCHERS if hasattr(os, name)}
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def popen_init(self, args, *rest, **kwargs):
        name = guarded_program(
            args, shell=kwargs.get("shell", False), executable=kwargs.get("executable")
        )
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
    for name, real in real_os.items():
        mp.setattr(os, name, _guarded_launcher(real))
    mp.setattr(socket.socket, "connect", connect)
    mp.setattr(socket.socket, "connect_ex", connect_ex)
    try:
        yield
    finally:
        mp.undo()
