"""Key IDs, the canonical payload and Ed25519 verification."""

import base64
from types import MappingProxyType

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from evalwright.security import signing

PAYLOAD = b'{"kind":"gate_decision","v":1}'


def _config_form(raw: bytes) -> str:
    return "ed25519:" + base64.b64encode(raw).decode("ascii")


@pytest.fixture
def private_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture
def public_key(private_key: Ed25519PrivateKey) -> str:
    return _config_form(private_key.public_key().public_bytes_raw())


@pytest.fixture
def signature(private_key: Ed25519PrivateKey) -> bytes:
    return private_key.sign(PAYLOAD)


def test_key_id_is_the_first_16_hex_characters_of_the_sha256():
    assert signing.key_id(bytes(range(32))) == "630dcd2966c43366"


def test_canonical_ignores_insertion_order_at_every_level():
    one = {"a": 1, "b": {"c": [{"e": 2, "f": 3}], "d": 4}}
    other = {"b": {"d": 4, "c": [{"f": 3, "e": 2}]}, "a": 1}
    assert signing.canonical(one) == signing.canonical(other)


def test_canonical_is_one_line_of_sorted_utf8_json_without_spaces():
    payload = {"note": "caf\u00e9\nbar", "kind": "test", "ids": [1, 2], "a": {"z": None, "b": True}}
    assert signing.canonical(payload) == (
        b'{"a":{"b":true,"z":null},"ids":[1,2],"kind":"test","note":"caf\xc3\xa9\\nbar"}'
    )


def test_canonical_takes_any_mapping():
    assert signing.canonical(MappingProxyType({"b": 1, "a": 2})) == b'{"a":2,"b":1}'


def test_canonical_refuses_nan():
    with pytest.raises(ValueError):
        signing.canonical({"ts": float("nan")})


def test_verify_accepts_the_matching_key_payload_and_signature(public_key, signature):
    assert signing.verify(public_key, PAYLOAD, signature) is True


@pytest.mark.parametrize("payload", [PAYLOAD + b" ", PAYLOAD[:-1], b""])
def test_verify_refuses_an_altered_payload(public_key, signature, payload):
    assert signing.verify(public_key, payload, signature) is False


@pytest.mark.parametrize("position", [0, 63])
def test_verify_refuses_an_altered_signature(public_key, signature, position):
    altered = bytearray(signature)
    altered[position] ^= 1
    assert signing.verify(public_key, PAYLOAD, bytes(altered)) is False


def test_verify_refuses_a_signature_of_the_wrong_length(public_key, signature):
    for wrong in (b"", signature[:-1], signature + b"\0"):
        assert signing.verify(public_key, PAYLOAD, wrong) is False


def test_verify_refuses_another_key(signature):
    other = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    assert signing.verify(_config_form(other), PAYLOAD, signature) is False


@pytest.mark.parametrize(
    "malform",
    [
        lambda key: key.removeprefix("ed25519:"),
        lambda key: key.replace("ed25519:", "ED25519:"),
        lambda key: "",
        lambda key: "ed25519:",
        lambda key: key + "!",
        lambda key: key.replace("ed25519:", "ed25519: "),
        lambda key: key.rstrip("="),
        lambda key: key + "\u00e9",
        lambda key: _config_form(base64.b64decode(key.removeprefix("ed25519:"))[:-1]),
        lambda key: _config_form(base64.b64decode(key.removeprefix("ed25519:")) + b"\0"),
    ],
    ids=[
        "no prefix",
        "wrong prefix",
        "empty",
        "prefix only",
        "invalid base64 character",
        "space in the base64",
        "no padding",
        "non-ASCII",
        "31 bytes",
        "33 bytes",
    ],
)
def test_verify_refuses_a_malformed_public_key(public_key, signature, malform):
    assert signing.verify(malform(public_key), PAYLOAD, signature) is False
