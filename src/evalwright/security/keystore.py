"""The key store protocol of SPEC.md#core-types-and-protocols and its fake."""

import base64
import hashlib
from typing import Protocol

from evalwright.core.errors import ErrorCode, EvalwrightError


class KeyStoreError(Exception):
    """The key can't be made or used, for a reason that has no error code. The CLI exits 1.

    The message says what failed, then how to fix it, and never holds a secret.
    """


class KeyStore(Protocol):
    """Holds the user's one signing key pair. The private key never leaves the store."""

    def exists(self) -> bool:
        """Whether the key pair has been made."""
        ...

    def create(self) -> str:
        """Make the key pair and return its public key. Raises if there already is one."""
        ...

    def public_key(self) -> str:
        """``ed25519:`` and the base64 of the raw 32-byte public key."""
        ...

    def sign(self, payload: bytes) -> bytes:
        """The 64-byte signature of ``payload``."""
        ...


class FakeKeyStore:
    """A key store for tests, in memory only. The seed decides the key and every signature.

    The key and signatures have Ed25519's sizes but are plain hashes: they protect nothing, and no
    Ed25519 verifier accepts them.
    """

    def __init__(self, seed: bytes) -> None:
        self._seed = seed
        self._private: bytes | None = None

    def exists(self) -> bool:
        return self._private is not None

    def create(self) -> str:
        if self._private is not None:
            raise EvalwrightError(ErrorCode.INVALID_STATE, "the key already exists")
        # Hashed to a fixed length, so a seed and payload can't run together in ``sign``.
        self._private = hashlib.sha256(self._seed).digest()
        return self.public_key()

    def public_key(self) -> str:
        raw = hashlib.sha256(b"public" + self._key()).digest()
        return "ed25519:" + base64.b64encode(raw).decode("ascii")

    def sign(self, payload: bytes) -> bytes:
        return hashlib.sha512(self._key() + payload).digest()

    def _key(self) -> bytes:
        if self._private is None:
            raise EvalwrightError(ErrorCode.NOT_FOUND, "no key yet: call create first")
        return self._private
