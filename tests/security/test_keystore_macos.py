"""The macOS key store and ``init`` on darwin, against a fake ``security`` program.

Nothing here reaches a real keychain, so every test does the same on Linux and macOS.
"""

import base64
import dataclasses
import errno
import functools
import logging
import os
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from evalwright.cli import init as init_module
from evalwright.cli.main import main
from evalwright.config.load import load
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.security import signing
from evalwright.security.keystore import KeyStoreError
from evalwright.security.keystore_macos import MacKeychainKeyStore, run_security
from evalwright.security.tty import FakeTty, NoTerminalError

PAYLOAD = b'{"kind":"gate_decision","v":1}'
SEED = bytes(range(200, 232))  # fictitious, and not text
DENIED = 128
CREATED = "keychain item evalwright: created, public key written to config.yaml"
KEPT = "keychain item evalwright: already there, kept"


def _store(run, key_id: str = "", *, interactive: bool = True) -> MacKeychainKeyStore:
    return MacKeychainKeyStore(
        key_id, FakeTty(interactive=interactive), run=run, rand=lambda size: SEED[:size]
    )


def _raw(public_key: str) -> bytes:
    return base64.b64decode(public_key.removeprefix("ed25519:"), validate=True)


def _key_id(public_key: str) -> str:
    return signing.key_id(_raw(public_key))


def _forms(secret: bytes) -> list[bytes]:
    """The ways a secret could show up in text or bytes."""
    encoded = base64.b64encode(secret).rstrip(b"=")
    return [
        secret,
        repr(secret).encode(),
        secret.hex().encode(),
        secret.hex().upper().encode(),
        encoded,
        encoded.translate(bytes.maketrans(b"+/", b"-_")),
    ]


def _assert_no_secret(error: BaseException) -> None:
    for form in _forms(SEED):
        assert form not in f"{error} {error!r}".encode()


# The item


def test_create_stores_one_item_that_trusts_no_application(fake_security):
    public_key = _store(fake_security).create()
    assert public_key.startswith("ed25519:")
    [item] = fake_security.items
    assert (item.service, item.account) == ("evalwright", _key_id(public_key))
    assert item.keychain == "login.keychain-db"
    assert item.trusted == ("",)
    private = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(item.secret))
    assert private.public_key().public_bytes_raw() == _raw(public_key)
    [line] = [stdin.decode() for _, stdin in fake_security.calls if stdin]
    words = shlex.split(line)
    assert words[words.index("-T") + 1] == ""


def test_a_signature_verifies_for_its_payload_only(fake_security):
    store = _store(fake_security)
    public_key = store.create()
    signature = store.sign(PAYLOAD)
    assert signing.verify(public_key, PAYLOAD, signature) is True
    assert signing.verify(public_key, PAYLOAD + b" ", signature) is False


def test_a_new_instance_finds_the_key_by_its_id(fake_security):
    created = _store(fake_security).create()
    store = _store(fake_security, _key_id(created))
    assert store.exists() is True
    assert signing.verify(created, PAYLOAD, store.sign(PAYLOAD)) is True
    assert store.public_key() == created


def test_every_signature_reads_the_item_and_nothing_else_does(fake_security):
    store = _store(fake_security)
    store.create()
    store.exists()
    store.public_key()
    assert "read" not in fake_security.commands
    store.sign(PAYLOAD)
    store.sign(PAYLOAD)
    assert fake_security.commands.count("read") == 2


def test_create_draws_the_key_from_os_randomness_by_default(fake_security):
    created = [MacKeychainKeyStore("", FakeTty(), run=fake_security).create() for _ in range(2)]
    assert created[0] != created[1]
    assert len(fake_security.items) == 2


def test_delete_removes_the_item(fake_security):
    store = _store(fake_security)
    store.create()
    store.delete()
    assert fake_security.items == []
    assert store.exists() is False


# How the program is called


def test_no_call_uses_a_shell_or_has_the_key_in_an_argument(fake_security):
    store = _store(fake_security)
    created = store.create()
    store.sign(PAYLOAD)
    _store(fake_security, _key_id(created)).public_key()
    store.exists()
    store.delete()
    assert set(fake_security.commands) == {"add", "find", "read", "delete"}
    for argv, _ in fake_security.calls:
        assert type(argv) is list
        assert argv[0] == "/usr/bin/security"
        for argument in argv:
            assert not any(form in argument.encode() for form in _forms(SEED))


def test_the_real_runner_uses_no_shell_and_captures_everything(capfd):
    script = "import sys; print(sys.argv[1], sys.stdin.read()); sys.exit('failed')"
    done = run_security([sys.executable, "-c", script, "$HOME; echo x"], b"typed")
    assert (done.returncode, done.stdout, done.stderr) == (1, b"$HOME; echo x typed\n", b"failed\n")
    assert capfd.readouterr() == ("", "")


# Failures


def test_a_refused_write_raises_and_makes_no_key(fake_security):
    fake_security.exits = {"add": 36}
    store = _store(fake_security)
    with pytest.raises(KeyStoreError, match="no signing key made.*36") as caught:
        store.create()
    _assert_no_secret(caught.value)
    assert store.exists() is False


def test_a_write_that_fails_with_exit_0_raises_too(fake_security):
    fake_security.exits = {"add": 36}
    fake_security.quiet_session = True
    store = _store(fake_security)
    with pytest.raises(KeyStoreError, match="did not store it") as caught:
        store.create()
    _assert_no_secret(caught.value)
    assert store.exists() is False


def test_a_denied_dialog_raises(fake_security):
    store = _store(fake_security)
    created = store.create()
    fake_security.exits = {"read": DENIED}
    for use in (store.sign, lambda _: _store(fake_security, _key_id(created)).public_key()):
        with pytest.raises(KeyStoreError, match="choose Allow") as caught:
            use(PAYLOAD)
        _assert_no_secret(caught.value)


def test_a_missing_item_is_not_found(fake_security):
    store = _store(fake_security)
    store.create()
    fake_security.items.clear()
    with pytest.raises(EvalwrightError) as caught:
        store.sign(PAYLOAD)
    assert caught.value.code is ErrorCode.NOT_FOUND
    _assert_no_secret(caught.value)


def test_using_the_key_before_create_is_not_found_and_calls_nothing(fake_security):
    store = _store(fake_security)
    for use in (store.public_key, lambda: store.sign(PAYLOAD)):
        with pytest.raises(EvalwrightError) as caught:
            use()
        assert caught.value.code is ErrorCode.NOT_FOUND
    assert fake_security.calls == []


def test_a_second_create_is_an_invalid_state_and_adds_nothing(fake_security):
    store = _store(fake_security)
    store.create()
    with pytest.raises(EvalwrightError) as caught:
        store.create()
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert fake_security.commands.count("add") == 1


def test_a_failed_lookup_is_not_taken_for_a_missing_key(fake_security):
    store = _store(fake_security)
    store.create()
    fake_security.exits = {"find": 36}
    for use in (store.exists, store.create):
        with pytest.raises(KeyStoreError, match="cannot look up"):
            use()
    assert fake_security.commands.count("add") == 1


@pytest.mark.parametrize(
    "secret", ["", "not hex", "\u00e9", SEED.hex()[2:], SEED[::-1].hex()], ids=ascii
)
def test_an_item_that_is_not_the_key_signs_nothing(fake_security, secret):
    store = _store(fake_security)
    store.create()
    fake_security.items[0] = dataclasses.replace(fake_security.items[0], secret=secret)
    with pytest.raises(KeyStoreError, match="does not hold that signing key") as caught:
        store.sign(PAYLOAD)
    assert not secret or secret not in str(caught.value)


def test_a_failed_delete_names_the_item(fake_security):
    store = _store(fake_security)
    created = store.create()
    fake_security.exits = {"delete": 36}
    with pytest.raises(KeyStoreError, match=_key_id(created)) as caught:
        store.delete()
    _assert_no_secret(caught.value)


def test_without_a_terminal_the_key_is_neither_made_nor_used(fake_security):
    with pytest.raises(NoTerminalError):
        _store(fake_security, interactive=False).create()
    assert fake_security.calls == []
    created = _store(fake_security).create()
    with pytest.raises(NoTerminalError):
        _store(fake_security, _key_id(created), interactive=False).sign(PAYLOAD)
    assert "read" not in fake_security.commands


def test_no_secret_reaches_the_output_the_logs_or_the_store(fake_security, capfd, caplog):
    caplog.set_level(logging.DEBUG)
    store = _store(fake_security)
    store.create()
    store.sign(PAYLOAD)
    fake_security.exits = {"read": DENIED}
    with pytest.raises(KeyStoreError) as denied:
        store.sign(PAYLOAD)
    fake_security.exits = {"add": 36}
    with pytest.raises(KeyStoreError) as refused:
        _store(fake_security).create()

    out, err = capfd.readouterr()
    logged = [f"{record.getMessage()} {vars(record)!r}" for record in caplog.records]
    kept = [repr(value) for name, value in vars(store).items() if name != "_run"]
    errors = [f"{caught.value} {caught.value!r}" for caught in (denied, refused)]
    seen = "\n".join([out, err, caplog.text, *logged, *kept, *errors]).encode()
    for form in _forms(SEED):
        assert form not in seen


# init


@pytest.fixture
def init(fake_security, monkeypatch, short_tmp):
    """Run ``init`` on ``short_tmp/h`` with the keychain store on the fake ``security``."""
    store = functools.partial(MacKeychainKeyStore, run=fake_security)
    monkeypatch.setattr(init_module, "MacKeychainKeyStore", store)

    def run(platform: str = "darwin", tty: FakeTty | None = None) -> int:
        argv = ["--home", str(short_tmp / "h"), "init"]
        harness = SimpleNamespace(version=lambda: "1.2.3")
        return main(argv, platform=platform, tty=tty or FakeTty(), harness=harness)

    return run


def _signing(home: Path) -> dict[str, str]:
    return dict(load(home).data["signing"])


def test_init_on_darwin_puts_the_key_in_the_keychain(init, fake_security, short_tmp, capsys):
    assert init() == 0
    key = _signing(short_tmp / "h")
    assert key["key_store"] == "auto"
    assert key["key_id"] == _key_id(key["public_key"])
    [item] = fake_security.items
    assert item.account == key["key_id"]
    store = _store(fake_security, key["key_id"])
    assert signing.verify(key["public_key"], PAYLOAD, store.sign(PAYLOAD)) is True
    assert not (short_tmp / "h" / "keys").exists()
    out, err = capsys.readouterr()
    assert (out.splitlines()[-1], err) == (CREATED, "")
    config = (short_tmp / "h" / "config.yaml").read_text(encoding="utf-8")
    assert item.secret not in out + config


def test_init_on_linux_puts_the_key_in_a_file(init, fake_security, short_tmp):
    assert init("linux", FakeTty(["fictitious passphrase"] * 2)) == 0
    assert (short_tmp / "h" / "keys" / "user.key").is_file()
    assert _signing(short_tmp / "h")["key_id"]
    assert fake_security.calls == []


@pytest.mark.parametrize("interactive", [True, False])
def test_a_second_init_on_darwin_keeps_the_key(init, fake_security, short_tmp, capsys, interactive):
    assert init() == 0
    config = (short_tmp / "h" / "config.yaml").read_bytes()
    capsys.readouterr()
    assert init(tty=FakeTty(interactive=interactive)) == 0
    assert capsys.readouterr().out.splitlines()[-1] == KEPT
    assert (short_tmp / "h" / "config.yaml").read_bytes() == config
    assert fake_security.commands.count("add") == 1
    assert "read" not in fake_security.commands  # so no dialog


def _assert_no_key(home: Path, capsys) -> str:
    """Config has no key. Returns the one line of error output."""
    assert _signing(home) == {"key_store": "auto", "key_id": "", "public_key": ""}
    out, err = capsys.readouterr()
    assert "keychain item" not in out
    [line] = err.splitlines()
    return line


def test_init_on_darwin_without_a_terminal_exits_5(init, fake_security, short_tmp, capsys):
    assert init(tty=FakeTty(interactive=False)) == 5
    assert "terminal" in _assert_no_key(short_tmp / "h", capsys)
    assert "add" not in fake_security.commands
    assert fake_security.items == []


def test_init_on_darwin_reports_a_refused_write(init, fake_security, short_tmp, capsys):
    fake_security.exits = {"add": 36}
    assert init() == 1
    assert "no signing key made" in _assert_no_key(short_tmp / "h", capsys)


def test_a_config_that_cannot_be_written_leaves_no_item(
    init, fake_security, short_tmp, capsys, monkeypatch
):
    def refuse(source, target):
        raise PermissionError(errno.EACCES, "Permission denied", str(target))

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", refuse)
        assert init() == 1
    assert "config.yaml: Permission denied" in _assert_no_key(short_tmp / "h", capsys)
    assert "add" in fake_security.commands
    assert fake_security.items == []
