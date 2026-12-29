"""The ``Tty`` contract, and what the real and the fake terminal add to it.

A pseudo-terminal stands in for ``/dev/tty``, so no test needs or touches a real terminal.
"""

import errno
import io
import logging
import os
import select
import sys
import termios
import threading
from collections.abc import Callable, Iterator

import pytest

from evalwright.security.tty import FakeTty, RealTty, Tty

PROMPT = "Passphrase: "
SECRET = "fictitious pass\u00e9 "
_SECONDS = 15  # how long the user waits for output before typing anyway, so no test can hang


class Terminal:
    """A pseudo-terminal and the user in front of it."""

    def __init__(self) -> None:
        self._user, self._device = os.openpty()
        self.path = os.ttyname(self._device)
        self.screen = b""
        self.echo_at_prompt: list[bool] = []
        self._unread = b""
        self._typist: threading.Thread | None = None

    def echo(self) -> bool:
        return bool(termios.tcgetattr(self._device)[3] & termios.ECHO)

    def will_type(self, *answers: bytes) -> None:
        """Type one answer at each prompt, from another thread."""
        self._typist = threading.Thread(target=self._type, args=(answers,), daemon=True)
        self._typist.start()

    def finish(self) -> None:
        """Wait until the user has seen all output."""
        if self._typist is not None:
            self._typist.join()

    def close(self) -> None:
        self.finish()
        os.close(self._user)
        os.close(self._device)

    def _type(self, answers: tuple[bytes, ...]) -> None:
        for answer in answers:
            self._see(PROMPT.encode())
            self.echo_at_prompt.append(self.echo())
            os.write(self._user, answer)
            self._see(b"\r\n")

    def _see(self, text: bytes) -> None:
        while text not in self._unread:
            if not select.select([self._user], [], [], _SECONDS)[0]:
                break
            self._unread += os.read(self._user, 1024)
        before, found, self._unread = self._unread.partition(text)
        self.screen += before + found


class FakeStdin(io.StringIO):
    def __init__(self, text: str = "", *, tty: bool) -> None:
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@pytest.fixture
def terminal() -> Iterator[Terminal]:
    terminal = Terminal()
    yield terminal
    terminal.close()


# The contract. Each factory returns a terminal whose user gives these secrets.


def _real(terminal: Terminal, secrets: list[str]) -> Tty:
    terminal.will_type(*(f"{secret}\n".encode() for secret in secrets), b"\x04")
    return RealTty(terminal.path)


def _fake(terminal: Terminal, secrets: list[str]) -> Tty:
    return FakeTty(secrets)


@pytest.fixture(params=[_real, _fake], ids=["RealTty", "FakeTty"])
def make_tty(
    request: pytest.FixtureRequest, terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> Callable[[list[str]], Tty]:
    monkeypatch.setattr(sys, "stdin", FakeStdin(tty=True))
    return lambda secrets: request.param(terminal, secrets)


def test_read_secret_returns_each_answer_in_order_then_raises_at_the_end(make_tty):
    tty = make_tty([SECRET, "", "second"])
    assert [tty.read_secret(PROMPT) for _ in range(3)] == [SECRET, "", "second"]
    with pytest.raises(EOFError):
        tty.read_secret(PROMPT)


def test_a_terminal_with_a_user_is_interactive(make_tty):
    tty = make_tty([])
    assert tty.is_interactive() is True
    with pytest.raises(EOFError):
        tty.read_secret(PROMPT)


# RealTty


def test_not_interactive_when_stdin_is_not_a_tty(terminal, monkeypatch):
    monkeypatch.setattr(sys, "stdin", FakeStdin(tty=False))
    assert RealTty(terminal.path).is_interactive() is False


def test_not_interactive_when_stdin_is_closed_or_missing(terminal, monkeypatch):
    stdin = FakeStdin(tty=True)
    stdin.close()
    for gone in (stdin, None):
        monkeypatch.setattr(sys, "stdin", gone)
        assert RealTty(terminal.path).is_interactive() is False


def test_not_interactive_when_dev_tty_does_not_open(monkeypatch):
    opened = []

    def no_terminal(path, flags):
        opened.append(path)
        raise OSError(errno.ENXIO, "No such device or address")

    monkeypatch.setattr(sys, "stdin", FakeStdin(tty=True))
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", no_terminal)
        interactive = RealTty().is_interactive()
    assert interactive is False
    assert opened == ["/dev/tty"]


def test_read_secret_uses_the_terminal_only_and_never_shows_the_value(
    terminal, monkeypatch, capfd, caplog
):
    caplog.set_level(logging.DEBUG)
    stdin = FakeStdin("from stdin\n", tty=True)
    monkeypatch.setattr(sys, "stdin", stdin)
    terminal.will_type(f"{SECRET}\n".encode())

    assert RealTty(terminal.path).read_secret(PROMPT) == SECRET

    terminal.finish()
    assert stdin.tell() == 0
    assert terminal.echo_at_prompt == [False]
    assert terminal.echo() is True
    assert terminal.screen == f"{PROMPT}\r\n".encode()
    assert capfd.readouterr() == ("", "")
    assert caplog.text == ""


def test_read_secret_does_not_fall_back_to_stdin(tmp_path, monkeypatch):
    stdin = FakeStdin("from stdin\n", tty=True)
    monkeypatch.setattr(sys, "stdin", stdin)
    with pytest.raises(OSError):
        RealTty(str(tmp_path / "missing")).read_secret(PROMPT)
    assert stdin.tell() == 0


def test_input_that_is_not_utf8_is_refused_without_quoting_it(terminal):
    terminal.will_type(b"abc\xff\n")
    with pytest.raises(ValueError) as caught:
        RealTty(terminal.path).read_secret(PROMPT)
    assert str(caught.value) == "the terminal input is not UTF-8"
    assert caught.value.__suppress_context__ is True


# FakeTty


def test_a_fake_can_be_not_interactive():
    assert FakeTty(interactive=False).is_interactive() is False


def test_a_fake_returns_its_secrets_in_order():
    tty = FakeTty(["first", "second"])
    assert [tty.read_secret(PROMPT), tty.read_secret(PROMPT)] == ["first", "second"]
