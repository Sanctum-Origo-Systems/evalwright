"""The Linux key store's own behavior, beyond the ``KeyStore`` contract."""

import base64
import errno
import hashlib
import json
import logging
import os
import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from evalwright.cli import main as cli
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.security import signing
from evalwright.security.keystore import KeyStoreError
from evalwright.security.keystore_linux import LinuxFileKeyStore
from evalwright.security.tty import FakeTty, NoTerminalError, RealTty

PASSPHRASE = "fictitious pass\u00e9 phrase"
WRONG = "another fictitious phrase"
PAYLOAD = b'{"kind":"gate_decision","v":1}'


class CountingTty(FakeTty):
    """A fake terminal that records every prompt."""

    def __init__(self, *secrets: str, interactive: bool = True) -> None:
        super().__init__(secrets, interactive=interactive)
        self.prompts: list[str] = []

    def read_secret(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return super().read_secret(prompt)


def _key_file(home: Path) -> Path:
    return home / "keys" / "user.key"


def _create(home: Path) -> str:
    return LinuxFileKeyStore(home, FakeTty([PASSPHRASE, PASSPHRASE])).create()


def _sign(store: LinuxFileKeyStore) -> bytes:
    return store.sign(PAYLOAD)


USES = pytest.mark.parametrize(
    "use", [_sign, LinuxFileKeyStore.public_key], ids=["sign", "public_key"]
)


def _state(home: Path) -> tuple[bytes, int]:
    path = _key_file(home)
    return path.read_bytes(), stat.S_IMODE(path.stat().st_mode)


def _raw(public_key: str) -> bytes:
    return base64.b64decode(public_key.removeprefix("ed25519:"), validate=True)


def _public_raw(private: bytes) -> bytes:
    return Ed25519PrivateKey.from_private_bytes(private).public_key().public_bytes_raw()


@pytest.fixture
def cli_exit(monkeypatch, capsys):
    """The exit code of a command that fails with the given error, which must print one line."""

    def run(error: Exception) -> int:
        def fail(home, platform, tty, harness_version):
            raise error

        monkeypatch.setattr(cli, "init_home", fail)
        capsys.readouterr()
        code = cli.main(["init"])
        assert capsys.readouterr() == ("", f"evalwright: {error}\n")
        return code

    return run


# Round trip


def test_exists_turns_true_with_create_and_never_prompts(short_tmp):
    tty = CountingTty(PASSPHRASE, PASSPHRASE)
    store = LinuxFileKeyStore(short_tmp, tty)
    assert store.exists() is False
    assert tty.prompts == []
    store.create()
    assert len(tty.prompts) == 2
    assert store.exists() is True
    assert len(tty.prompts) == 2


def test_a_signature_verifies_for_its_payload_only(short_tmp):
    store = LinuxFileKeyStore(short_tmp, FakeTty([PASSPHRASE] * 3))
    public_key = store.create()
    signature = store.sign(PAYLOAD)
    assert signing.verify(public_key, PAYLOAD, signature) is True
    assert signing.verify(public_key, PAYLOAD + b" ", signature) is False


def test_a_new_instance_signs_and_derives_the_same_public_key(short_tmp):
    created = _create(short_tmp)
    signature = LinuxFileKeyStore(short_tmp, FakeTty([PASSPHRASE])).sign(PAYLOAD)
    assert signing.verify(created, PAYLOAD, signature) is True
    tty = CountingTty(PASSPHRASE)
    store = LinuxFileKeyStore(short_tmp, tty)
    assert [store.public_key(), store.public_key()] == [created, created]
    assert len(tty.prompts) == 1


def test_every_signature_asks_for_the_passphrase(short_tmp):
    tty = CountingTty(*[PASSPHRASE] * 4)
    store = LinuxFileKeyStore(short_tmp, tty)
    store.create()
    store.sign(PAYLOAD)
    store.sign(PAYLOAD)
    assert len(tty.prompts) == 4


@USES
def test_using_the_key_before_create_is_not_found_and_asks_nothing(short_tmp, use):
    tty = CountingTty(PASSPHRASE)
    with pytest.raises(EvalwrightError) as caught:
        use(LinuxFileKeyStore(short_tmp, tty))
    assert caught.value.code is ErrorCode.NOT_FOUND
    assert tty.prompts == []


# The key file


def test_the_key_file_is_private_and_holds_exactly_the_designed_fields(short_tmp):
    public_key = _create(short_tmp)
    text, mode = _state(short_tmp)
    assert mode == 0o600
    assert stat.S_IMODE(_key_file(short_tmp).parent.stat().st_mode) == 0o700
    document = json.loads(text)
    assert set(document) == {"v", "salt", "nonce", "ct", "key_id"}
    assert document["v"] == 1
    assert document["key_id"] == signing.key_id(_raw(public_key))
    assert len(base64.b64decode(document["salt"], validate=True)) == 16
    assert len(base64.b64decode(document["nonce"], validate=True)) == 12


def test_the_file_decrypts_with_the_designed_cipher_and_parameters(short_tmp):
    public_key = _create(short_tmp)
    document = json.loads(_state(short_tmp)[0])
    salt, nonce, ct = (
        base64.b64decode(document[name], validate=True) for name in ("salt", "nonce", "ct")
    )
    key = hashlib.scrypt(PASSPHRASE.encode(), salt=salt, n=2**15, r=8, p=1, dklen=32, maxmem=2**26)
    assert _public_raw(AESGCM(key).decrypt(nonce, ct, None)) == _raw(public_key)


def test_two_keys_share_nothing(short_tmp):
    documents = []
    for name in ("one", "two"):
        (short_tmp / name).mkdir()
        _create(short_tmp / name)
        documents.append(json.loads(_state(short_tmp / name)[0]))
    one, two = documents
    for field in ("salt", "nonce", "ct", "key_id"):
        assert one[field] != two[field]


def test_create_refuses_to_overwrite_and_asks_nothing(short_tmp):
    _create(short_tmp)
    before = _state(short_tmp)
    tty = CountingTty(PASSPHRASE, PASSPHRASE)
    with pytest.raises(EvalwrightError) as caught:
        LinuxFileKeyStore(short_tmp, tty).create()
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert tty.prompts == []
    assert _state(short_tmp) == before


def test_create_keeps_a_key_made_while_it_was_asking(short_tmp):
    made = []

    class SlowTty(FakeTty):
        def read_secret(self, prompt: str) -> str:
            if not made:
                _create(short_tmp)
                made.append(_state(short_tmp))
            return super().read_secret(prompt)

    with pytest.raises(EvalwrightError) as caught:
        LinuxFileKeyStore(short_tmp, SlowTty([PASSPHRASE, PASSPHRASE])).create()
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert made == [_state(short_tmp)]


def test_a_failed_write_leaves_no_key_file(short_tmp, monkeypatch):
    def full_disk(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", full_disk)
        with pytest.raises(OSError) as caught:
            _create(short_tmp)
    assert caught.value.errno == errno.ENOSPC
    assert not _key_file(short_tmp).exists()


@pytest.mark.parametrize(
    "damage",
    [
        lambda document: b"",
        lambda document: b"\xff",
        lambda document: b"[]",
        lambda document: json.dumps(document | {"v": 2}).encode(),
        lambda document: json.dumps(document | {"salt": "?"}).encode(),
        lambda document: json.dumps(document | {"nonce": None}).encode(),
        lambda document: json.dumps({"v": 1}).encode(),
        lambda document: json.dumps(document | {"nonce": "AAAA"}).encode(),
        lambda document: json.dumps(document | {"salt": ""}).encode(),
    ],
    ids=[
        "empty",
        "not UTF-8",
        "a list",
        "version 2",
        "not base64",
        "null",
        "missing fields",
        "3-byte nonce",
        "empty salt",
    ],
)
def test_a_damaged_file_exits_1_before_the_prompt(short_tmp, damage, cli_exit):
    _create(short_tmp)
    path = _key_file(short_tmp)
    path.write_bytes(damage(json.loads(path.read_bytes())))
    tty = CountingTty(PASSPHRASE)
    with pytest.raises(KeyStoreError) as caught:
        LinuxFileKeyStore(short_tmp, tty).sign(PAYLOAD)
    assert tty.prompts == []
    assert cli_exit(caught.value) == 1


# Passphrase rules


@USES
def test_a_wrong_passphrase_exits_1_and_changes_nothing(short_tmp, use, cli_exit):
    _create(short_tmp)
    before = _state(short_tmp)
    tty = CountingTty(WRONG, PASSPHRASE)
    with pytest.raises(KeyStoreError) as caught:
        use(LinuxFileKeyStore(short_tmp, tty))
    assert len(tty.prompts) == 1
    assert _state(short_tmp) == before
    assert cli_exit(caught.value) == 1


@pytest.mark.parametrize(
    ("answers", "problem"),
    [
        ([WRONG, PASSPHRASE], "match"),
        ([PASSPHRASE, ""], "match"),
        ([""], "empty"),
        (["", WRONG, PASSPHRASE], "match"),
    ],
    ids=["mismatch", "empty repeat", "empty", "empty then mismatch"],
)
def test_create_asks_again_and_says_why(short_tmp, answers, problem):
    tty = CountingTty(*answers, PASSPHRASE, PASSPHRASE)
    created = LinuxFileKeyStore(short_tmp, tty).create()
    assert len(tty.prompts) == len(answers) + 2
    assert problem in tty.prompts[-2]
    # The passphrase it accepted is the one that opens the key.
    assert LinuxFileKeyStore(short_tmp, FakeTty([PASSPHRASE])).public_key() == created


@pytest.mark.parametrize(
    "answers",
    [[PASSPHRASE, WRONG] * 3, [""] * 3, ["", PASSPHRASE, WRONG, ""]],
    ids=["mismatched", "empty", "mixed"],
)
def test_three_failed_attempts_exit_1_and_make_no_key(short_tmp, answers, cli_exit):
    tty = CountingTty(*answers, PASSPHRASE, PASSPHRASE)
    store = LinuxFileKeyStore(short_tmp, tty)
    with pytest.raises(KeyStoreError) as caught:
        store.create()
    assert len(tty.prompts) == len(answers)
    assert store.exists() is False
    assert cli_exit(caught.value) == 1


@pytest.mark.parametrize("use", [LinuxFileKeyStore.create, _sign, LinuxFileKeyStore.public_key])
def test_end_of_input_at_the_prompt_exits_1(short_tmp, use, cli_exit):
    if use is not LinuxFileKeyStore.create:
        _create(short_tmp)
    with pytest.raises(KeyStoreError, match="no passphrase was given") as caught:
        use(LinuxFileKeyStore(short_tmp, FakeTty()))
    assert cli_exit(caught.value) == 1


# No terminal


def test_create_without_a_terminal_exits_5_and_writes_nothing(short_tmp, cli_exit):
    tty = CountingTty(PASSPHRASE, PASSPHRASE, interactive=False)
    with pytest.raises(NoTerminalError) as caught:
        LinuxFileKeyStore(short_tmp, tty).create()
    assert tty.prompts == []
    assert list(short_tmp.iterdir()) == []
    assert cli_exit(caught.value) == 5


@USES
def test_using_the_key_without_a_terminal_exits_5(short_tmp, use, cli_exit):
    _create(short_tmp)
    tty = CountingTty(PASSPHRASE, interactive=False)
    with pytest.raises(NoTerminalError) as caught:
        use(LinuxFileKeyStore(short_tmp, tty))
    assert tty.prompts == []
    assert cli_exit(caught.value) == 5


def test_a_terminal_that_does_not_open_exits_5(short_tmp, monkeypatch, cli_exit):
    # Gone between the check and the read.
    monkeypatch.setattr(RealTty, "is_interactive", lambda self: True)
    store = LinuxFileKeyStore(short_tmp, RealTty(str(short_tmp / "missing")))
    with pytest.raises(NoTerminalError) as caught:
        store.create()
    assert list(short_tmp.iterdir()) == []
    assert cli_exit(caught.value) == 5
    _create(short_tmp)
    with pytest.raises(NoTerminalError):
        store.sign(PAYLOAD)


# No secret gets out


def test_no_secret_reaches_the_file_the_output_the_logs_or_an_error(short_tmp, capfd, caplog):
    caplog.set_level(logging.DEBUG)
    drawn = []

    def rand(size: int) -> bytes:
        drawn.append(os.urandom(size))
        return drawn[-1]

    store = LinuxFileKeyStore(short_tmp, FakeTty([PASSPHRASE] * 3 + [WRONG]), rand=rand)
    public_key = store.create()
    store.sign(PAYLOAD)
    with pytest.raises(KeyStoreError) as caught:
        store.sign(PAYLOAD)

    [private] = [raw for raw in drawn if len(raw) == 32]
    assert _public_raw(private) == _raw(public_key)
    out, err = capfd.readouterr()
    logged = [f"{record.getMessage()} {vars(record)!r}" for record in caplog.records]
    texts = [out, err, caplog.text, *logged, str(caught.value), repr(caught.value)]
    seen = [_state(short_tmp)[0], *(text.encode() for text in texts)]
    encoded = base64.b64encode(private).rstrip(b"=")
    for secret in (
        PASSPHRASE.encode(),
        json.dumps(PASSPHRASE).strip('"').encode(),
        WRONG.encode(),
        private,
        repr(private).encode(),
        private.hex().encode(),
        encoded,
        encoded.translate(bytes.maketrans(b"+/", b"-_")),
    ):
        assert not any(secret in text for text in seen)


def test_the_store_keeps_no_secret_after_a_call(short_tmp):
    tty = FakeTty([PASSPHRASE] * 3)
    store = LinuxFileKeyStore(short_tmp, tty, rand=os.urandom)
    public_key = store.create()
    store.sign(PAYLOAD)
    assert set(vars(store).values()) == {_key_file(short_tmp), tty, os.urandom, public_key}
