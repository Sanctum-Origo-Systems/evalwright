"""Signature checks and the signed bytes of SPEC.md#signed-actions. Nothing here signs."""

import base64
import hashlib
import json
from collections.abc import Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

_PREFIX = "ed25519:"


def key_id(public_key_raw: bytes) -> str:
    """The ID of a raw 32-byte public key: the first 16 hex characters of its sha256."""
    return hashlib.sha256(public_key_raw).hexdigest()[:16]


def canonical(payload: Mapping[str, object]) -> bytes:
    """The bytes to sign: one line of UTF-8 JSON, keys sorted at every level, no spaces.

    A value JSON can't hold, NaN and infinity included, raises.
    """
    text = json.dumps(
        dict(payload),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return text.encode("utf-8")


def verify(public_key: str, payload: bytes, signature: bytes) -> bool:
    """Whether ``signature`` is the key's Ed25519 signature of exactly ``payload``.

    ``public_key`` is in the config form, ``ed25519:<base64>``. A malformed one verifies nothing.
    """
    if not public_key.startswith(_PREFIX):
        return False
    try:
        raw = base64.b64decode(public_key.removeprefix(_PREFIX), validate=True)
        key = Ed25519PublicKey.from_public_bytes(raw)
    except ValueError:  # not base64, or not 32 bytes
        return False
    try:
        key.verify(signature, payload)
    except InvalidSignature:
        return False
    return True
