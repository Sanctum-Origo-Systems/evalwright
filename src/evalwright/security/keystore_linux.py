"""The Linux key store: the private key in a file, encrypted under a passphrase.

SPEC.md#signed-actions sets the cipher, the key derivation and the file mode.
"""

import base64
import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.security import signing
from evalwright.security.keystore import KeyStoreError
from evalwright.security.tty import NoTerminalError, Tty

KEY_FILE = "keys/user.key"  # in the home folder

_VERSION = 1
_ATTEMPTS = 3
_SEED_BYTES = 32
_SALT_BYTES = 16
_NONCE_BYTES = 12


class LinuxFileKeyStore:
    """An Ed25519 key in ``<home>/keys/user.key``. The home must exist.

    The file doesn't hold the public key, so ``public_key`` asks for the passphrase unless this
    instance has made or already derived it. ``rand(n)`` returns n random bytes.

    Python can't wipe memory: the private key is dropped, in that no reference to it outlives
    the call that used it.
    """

    def __init__(self, home: Path, tty: Tty, *, rand: Callable[[int], bytes] = os.urandom) -> None:
        self._path = home / KEY_FILE
        self._tty = tty
        self._rand = rand
        self._public_key: str | None = None

    def exists(self) -> bool:
        return self._path.exists()

    def create(self) -> str:
        self._require_terminal()
        if self.exists():
            raise self._already_exists()
        passphrase = self._new_passphrase()
        private = Ed25519PrivateKey.from_private_bytes(self._rand(_SEED_BYTES))
        public_raw = private.public_key().public_bytes_raw()
        salt, nonce = self._rand(_SALT_BYTES), self._rand(_NONCE_BYTES)
        cipher = AESGCM(_derive(passphrase, salt))
        self._write(
            {
                "v": _VERSION,
                "salt": _encode(salt),
                "nonce": _encode(nonce),
                "ct": _encode(cipher.encrypt(nonce, private.private_bytes_raw(), None)),
                "key_id": signing.key_id(public_raw),
            }
        )
        self._public_key = _config_form(public_raw)
        return self._public_key

    def public_key(self) -> str:
        if self._public_key is None:
            self._public_key = _config_form(self._unlock().public_key().public_bytes_raw())
        return self._public_key

    def sign(self, payload: bytes) -> bytes:
        return self._unlock().sign(payload)

    def _unlock(self) -> Ed25519PrivateKey:
        self._require_terminal()
        salt, nonce, ct = self._read()  # first, so a missing or broken file asks for nothing
        cipher = AESGCM(_derive(self._ask("Passphrase: "), salt))
        try:
            return Ed25519PrivateKey.from_private_bytes(cipher.decrypt(nonce, ct, None))
        except InvalidTag:
            raise KeyStoreError(
                "wrong passphrase, or the key file is damaged: try the passphrase again"
            ) from None

    def _new_passphrase(self) -> str:
        problem = ""  # the prompt is the only way to tell the user why it asks again
        for _ in range(_ATTEMPTS):
            passphrase = self._ask(f"{problem}New passphrase: ")
            if not passphrase:
                problem = "The passphrase can't be empty. "
            elif self._ask("Repeat the passphrase: ") != passphrase:
                problem = "The passphrases don't match. "
            else:
                return passphrase
        raise KeyStoreError(f"no key made, {_ATTEMPTS} passphrase attempts failed: try again")

    def _require_terminal(self) -> None:
        if not self._tty.is_interactive():
            raise NoTerminalError

    def _ask(self, prompt: str) -> str:
        try:
            return self._tty.read_secret(prompt)
        except OSError as error:
            raise NoTerminalError from error
        except EOFError:
            raise KeyStoreError(
                "no passphrase was given: run the command again and type one"
            ) from None

    def _read(self) -> tuple[bytes, bytes, bytes]:
        """The salt, the nonce and the encrypted key."""
        try:
            text = self._path.read_bytes()
        except FileNotFoundError:
            raise EvalwrightError(
                ErrorCode.NOT_FOUND, f"no signing key at {self._path}: make one first"
            ) from None
        try:
            document = json.loads(text)
            if document["v"] != _VERSION:
                raise ValueError("unknown version")
            salt, nonce, ct = (_decode(document[name]) for name in ("salt", "nonce", "ct"))
            if len(salt) != _SALT_BYTES or len(nonce) != _NONCE_BYTES:
                raise ValueError("wrong length")
            return salt, nonce, ct
        except (ValueError, KeyError, TypeError):
            raise KeyStoreError(
                f"{self._path} is not a version {_VERSION} key file: restore it from a backup"
            ) from None

    def _write(self, document: dict[str, object]) -> None:
        self._path.parent.mkdir(mode=0o700, exist_ok=True)
        try:
            # O_EXCL never overwrites, even a key made since the check in ``create``.
            fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise self._already_exists() from None
        try:
            with open(fd, "w", encoding="utf-8") as file:
                file.write(json.dumps(document) + "\n")
                file.flush()
                os.fsync(file.fileno())
        except BaseException:
            self._path.unlink()  # half a key file would block the next ``create``
            raise

    def _already_exists(self) -> EvalwrightError:
        return EvalwrightError(
            ErrorCode.INVALID_STATE, f"{self._path} already exists: move it away to make a new key"
        )


def _derive(passphrase: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=2**15,
        r=8,
        p=1,
        dklen=32,
        maxmem=2**26,  # these parameters need just over OpenSSL's default limit of 32 MiB
    )


def _config_form(public_raw: bytes) -> str:
    return "ed25519:" + _encode(public_raw)


def _encode(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _decode(text: str) -> bytes:
    return base64.b64decode(text, validate=True)
