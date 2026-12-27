"""The fake key store's own behavior, beyond the contract."""

import pytest

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.security.keystore import FakeKeyStore


def test_a_second_create_is_an_invalid_state():
    store = FakeKeyStore(b"seed")
    store.create()
    with pytest.raises(EvalwrightError) as caught:
        store.create()
    assert caught.value.code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize(
    "use",
    [FakeKeyStore.public_key, lambda store: store.sign(b"payload")],
    ids=["public_key", "sign"],
)
def test_using_the_key_before_create_is_not_found(use):
    store = FakeKeyStore(b"seed")
    with pytest.raises(EvalwrightError) as caught:
        use(store)
    assert caught.value.code is ErrorCode.NOT_FOUND
    assert store.exists() is False


def test_the_seed_decides_the_public_key():
    created = FakeKeyStore(b"seed").create()
    assert FakeKeyStore(b"seed").create() == created
    assert FakeKeyStore(b"other seed").create() != created


def test_signing_again_gives_the_same_bytes():
    store = FakeKeyStore(b"seed")
    store.create()
    first = store.sign(b"payload")
    store.sign(b"other payload")
    assert store.sign(b"payload") == first


def test_fake_key_stores_do_not_share_state():
    created, other = FakeKeyStore(b"seed"), FakeKeyStore(b"seed")
    created.create()
    assert other.exists() is False
