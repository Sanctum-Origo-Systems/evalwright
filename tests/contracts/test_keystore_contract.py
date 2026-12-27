"""The contract every ``KeyStore`` keeps. A new implementation joins by adding a line to FACTORIES.

A factory gets an empty home folder and returns a store that has no key yet.
"""

import base64
from pathlib import Path

import pytest
from security.conftest import FakeSecurity

from evalwright.core.errors import EvalwrightError
from evalwright.security.keystore import FakeKeyStore, KeyStore
from evalwright.security.keystore_linux import LinuxFileKeyStore
from evalwright.security.keystore_macos import MacKeychainKeyStore
from evalwright.security.tty import FakeTty

FACTORIES = [
    pytest.param(lambda home: FakeKeyStore(b"seed"), id="FakeKeyStore"),
    pytest.param(
        # Twice to create, once to sign.
        lambda home: LinuxFileKeyStore(home, FakeTty(["fictitious passphrase"] * 3)),
        id="LinuxFileKeyStore",
    ),
    pytest.param(
        lambda home: MacKeychainKeyStore("", FakeTty(), run=FakeSecurity()),
        id="MacKeychainKeyStore",
    ),
]

PREFIX = "ed25519:"


@pytest.fixture(params=FACTORIES)
def keystore(request: pytest.FixtureRequest, short_tmp: Path) -> KeyStore:
    return request.param(short_tmp)


def test_the_key_exists_only_after_create(keystore):
    assert keystore.exists() is False
    keystore.create()
    assert keystore.exists() is True


def test_create_returns_the_public_key_as_prefixed_base64_of_32_bytes(keystore):
    created = keystore.create()
    assert created.startswith(PREFIX)
    assert len(base64.b64decode(created.removeprefix(PREFIX), validate=True)) == 32
    assert keystore.public_key() == created


def test_a_second_create_raises_and_keeps_the_key(keystore):
    created = keystore.create()
    with pytest.raises(EvalwrightError):
        keystore.create()
    assert keystore.exists() is True
    assert keystore.public_key() == created


def test_a_signature_is_64_bytes(keystore):
    keystore.create()
    signature = keystore.sign(b"payload")
    assert type(signature) is bytes
    assert len(signature) == 64


def _fake_signature(seed: bytes, payload: bytes) -> bytes:
    store = FakeKeyStore(seed)
    store.create()
    return store.sign(payload)


def test_a_fake_signature_depends_only_on_the_seed_and_the_payload():
    signature = _fake_signature(b"seed", b"payload")
    assert _fake_signature(b"seed", b"payload") == signature
    assert _fake_signature(b"other seed", b"payload") != signature
    assert _fake_signature(b"seed", b"other payload") != signature
    # The same bytes split elsewhere are a different seed and payload.
    assert _fake_signature(b"seedpay", b"load") != signature
