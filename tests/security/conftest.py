"""A fake of macOS's ``security`` program, so the keychain tests run on Linux too."""

import shlex
import subprocess
from dataclasses import dataclass

import pytest

NOT_FOUND = 44
DUPLICATE = 45


@dataclass(frozen=True)
class Item:
    """A generic-password item. ``trusted`` holds the value of each ``-T``, in order."""

    keychain: str
    service: str
    account: str
    secret: str
    trusted: tuple[str, ...]


class FakeSecurity:
    """Runs ``security`` commands against ``items``, and records each call in ``calls``.

    ``exits`` makes a command fail: its keys are ``add``, ``find`` (attributes only), ``read``
    (with ``-w``) and ``delete``, its values exit codes. A failure repeats its input and the
    item's secret on stderr, to show that callers don't pass them on. With ``quiet_session``,
    ``security -i`` exits 0 whatever its command did. A command line this fake doesn't know
    fails the test.
    """

    def __init__(self) -> None:
        self.items: list[Item] = []
        self.calls: list[tuple[list[str], bytes]] = []
        self.commands: list[str] = []  # by the names of ``exits``, in order
        self.exits: dict[str, int] = {}
        self.quiet_session = False

    def __call__(self, argv: list[str], stdin: bytes) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((argv, stdin))
        args = argv[1:]
        session = args == ["-i"]
        if session:
            [line] = stdin.decode().splitlines()
            args = shlex.split(line)
        code, out = self._command(args)
        err = stdin + "".join(item.secret for item in self.items).encode() if code else b""
        if session and self.quiet_session:
            code = 0
        return subprocess.CompletedProcess(argv, code, out, err)

    def _command(self, args: list[str]) -> tuple[int, bytes]:
        verb, *rest = args
        options: dict[str, list[str]] = {"-s": [], "-a": [], "-T": [], "-w": []}
        reads = verb == "find-generic-password" and "-w" in rest
        if reads:
            rest.remove("-w")  # here it takes no value
        while rest and rest[0].startswith("-"):
            options[rest[0]].append(rest[1])
            del rest[:2]
        [keychain] = rest
        [service], [account] = options["-s"], options["-a"]
        found = [
            item
            for item in self.items
            if (item.keychain, item.service, item.account) == (keychain, service, account)
        ]
        names = {
            "add-generic-password": "add",
            "find-generic-password": "read" if reads else "find",
            "delete-generic-password": "delete",
        }
        name = names[verb]
        self.commands.append(name)
        if name in self.exits:
            return self.exits[name], b""
        if name == "add":
            if found:
                return DUPLICATE, b""
            [secret] = options["-w"]
            self.items.append(Item(keychain, service, account, secret, tuple(options["-T"])))
            return 0, b""
        if not found:
            return NOT_FOUND, b""
        if name == "delete":
            self.items.remove(found[0])
        return 0, f"{found[0].secret}\n".encode() if reads else b"attributes\n"


@pytest.fixture
def fake_security() -> FakeSecurity:
    return FakeSecurity()
