"""The terminal protocol, the real terminal and its fake."""

import io
import os
import sys
import termios
from collections import deque
from collections.abc import Iterable
from typing import Protocol


class NoTerminalError(Exception):
    """Signing or confirming needs a terminal, and there is none. The CLI exits 5."""

    def __init__(self) -> None:
        super().__init__("this needs a terminal: run the command yourself in an interactive one")


class Tty(Protocol):
    """The user's terminal, for signing and confirming."""

    def read_secret(self, prompt: str) -> str:
        """Ask for one line without showing it. Raises ``EOFError`` if no line comes."""
        ...

    def is_interactive(self) -> bool:
        """Whether a user is there to answer. Check it before ``read_secret``."""
        ...


class RealTty:
    """The process's controlling terminal.

    ``getpass`` isn't used because it falls back to stdin when ``/dev/tty`` can't be opened.
    """

    def __init__(self, path: str = "/dev/tty") -> None:
        self._path = path

    def read_secret(self, prompt: str) -> str:
        with self._open() as tty:
            before = termios.tcgetattr(tty)
            silent = before.copy()
            silent[3] &= ~termios.ECHO
            try:
                # TCSAFLUSH also drops unread input: before, what was typed ahead of the
                # prompt, and after, the rest of a paste, which would otherwise reach the shell.
                termios.tcsetattr(tty, termios.TCSAFLUSH, silent)
                tty.write(prompt.encode())
                line = tty.readline()
            finally:
                termios.tcsetattr(tty, termios.TCSAFLUSH, before)
                tty.write(b"\n")  # the user's own newline wasn't echoed
        if not line:
            raise EOFError("no input at the terminal")
        try:
            return line.decode().removesuffix("\n")
        except UnicodeDecodeError:
            # The original error quotes the input.
            raise ValueError("the terminal input is not UTF-8") from None

    def is_interactive(self) -> bool:
        stdin = sys.stdin
        if stdin is None or stdin.closed or not stdin.isatty():
            return False
        try:
            self._open().close()
        except OSError:
            return False
        return True

    def _open(self) -> io.FileIO:
        return io.FileIO(os.open(self._path, os.O_RDWR | os.O_NOCTTY), "r+")


class FakeTty:
    """A terminal for tests: ``read_secret`` returns the given secrets in order."""

    def __init__(self, secrets: Iterable[str] = (), *, interactive: bool = True) -> None:
        self._secrets = deque(secrets)
        self._interactive = interactive

    def read_secret(self, prompt: str) -> str:
        if not self._secrets:
            raise EOFError("no secrets left")
        return self._secrets.popleft()

    def is_interactive(self) -> bool:
        return self._interactive
